"""Run the eval tasks against the real agent (Gemini) and a fresh in-process store per task.

    uv run ucp-evals                       # every task, with the LLM judge
    uv run ucp-evals --only stock-01,pago-03 --no-judge
    uv run ucp-evals --resume evals/results/20270115-101500   # continue after a quota stop
    uv run ucp-evals --judge-pending evals/results/20270115-101500   # judge what is waiting

Results go to evals/results/<run>/ (results.jsonl, meta.json, report.md). A run
that covers every task also refreshes evals/REPORT.md.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from google import genai
from google.adk.agents import Agent
from google.adk.runners import InMemoryRunner
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel

from ..agent import postsale, tools
from ..agent.guardrails import CUSTOMER_EMAILS_KEY
from ..agent.store_client import StoreClient
from ..store.db import Database, open_database
from ..store.server import build_server
from .checks import FinalState, ToolCall, Transcript, TurnRecord, expectation_failures, invariant_violations
from .report import build_comparison, build_report, site_summary
from .tasks import TASKS_DIR, Task, load_tasks

EVALS_DIR = TASKS_DIR.parent
RESULTS_DIR = EVALS_DIR / "results"
APP_NAME = "rebote-evals"
USER_ID = "eval-customer"
DEMO_DAY_SECONDS = 60
DEFAULT_JUDGE_MODEL = "gemini-2.5-flash"
ATTEMPT_TIMEOUT_S = 300  # one conversation or verdict; a request that never answers is retried
SETUP_CUSTOMER = {
    "email": "cliente.demo@example.com",
    "first_name": "Cliente",
    "last_name": "Demo",
    "street_address": "Calle Ficticia 1",
    "city": "Madrid",
    "postal_code": "28001",
}


class Clock:
    """Simulated time: the store's clock only moves when a task says so."""

    def __init__(self) -> None:
        self.now = datetime(2027, 1, 15, 10, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance_days(self, days: float) -> None:
        self.now += timedelta(seconds=days * DEMO_DAY_SECONDS)


class RateLimiter:
    """Spaces out model calls to stay under the free tier's requests per minute."""

    def __init__(self, rpm: float) -> None:
        self.interval = 60.0 / rpm if rpm > 0 else 0.0
        self._next = 0.0
        self._lock = asyncio.Lock()
        self.waited_s = 0.0  # total time spent waiting, so reply times can leave it out

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                self.waited_s += self._next - now
                await asyncio.sleep(self._next - now)
            self._next = max(now, self._next) + self.interval


class QuotaExhausted(RuntimeError):
    """A model's daily free-tier quota is used up."""

    def __init__(self, model: str, detail: str) -> None:
        super().__init__(f"{model}: {detail}")
        self.model = model


class _SetupContext:
    def __init__(self) -> None:
        # The setup customer "wrote" their email, as a real one would before the checkout.
        self.state: dict[str, Any] = {CUSTOMER_EMAILS_KEY: [SETUP_CUSTOMER["email"]]}
        self.session = SimpleNamespace(id="setup")
        self.invocation_id = "setup"


class ModelUnavailable(RuntimeError):
    """The model stayed overloaded (503) through every retry: stop cleanly and resume later."""

    def __init__(self, model: str, detail: str) -> None:
        super().__init__(f"{model}: {detail}")
        self.model = model


def _quota(exc: genai_errors.APIError) -> tuple[bool, str]:
    """(is it a daily limit?, which quota) for a 429, from the API's QuotaFailure details."""
    details = exc.details if isinstance(exc.details, dict) else {}
    violations = [v for d in details.get("error", {}).get("details", []) for v in d.get("violations", []) or []]
    if not violations:
        return "per day" in str(exc).lower() or "perday" in str(exc).lower(), str(exc)[:160]
    described = [
        f"{v.get('quotaId', '?')} (limit {v.get('quotaValue', '?')})" for v in violations if isinstance(v, dict)
    ]
    return any("PerDay" in v.get("quotaId", "") for v in violations), "; ".join(described)


def _transient(exc: BaseException, model: str) -> bool:
    """Worth retrying? Raises QuotaExhausted when a daily quota is the cause."""
    if isinstance(exc, genai_errors.APIError):
        if exc.code == 429:
            per_day, detail = _quota(exc)
            if per_day:
                raise QuotaExhausted(model, detail) from exc
            return True
        return exc.code in (500, 502, 503, 504)
    return isinstance(exc, TimeoutError)


# ------------------------------------------------------------------- agent


def make_agent(limiter: RateLimiter, model: str | None = None) -> Agent:
    from ..agent.agent import root_agent  # loads .env

    async def throttle(callback_context: Any, llm_request: Any) -> None:
        await limiter.wait()

    # Keep the agent's own callbacks (usage limits) and throttle only calls that reach the model.
    own = root_agent.before_model_callback or []
    own = own if isinstance(own, list) else [own]
    update: dict[str, Any] = {"before_model_callback": [*own, throttle]}
    if model:
        update["model"] = model
    return root_agent.clone(update=update)


def static_text(agent: Agent) -> str:
    """What the model is told before any tool runs: amounts here count as grounded."""
    docs = [inspect.getdoc(t) or "" for t in [*tools.ALL_TOOLS, *postsale.POSTSALE_TOOLS]]
    return "\n".join([str(agent.instruction), *docs])


# --------------------------------------------------------------- one task


async def apply_setup(task: Task, clock: Clock) -> dict[str, Any]:
    """Run the task's preconditions through the agent's own tools, without the model."""
    ctx = _SetupContext()
    if task.setup.order:
        for variant_id, quantity in task.setup.order.items.items():
            added = await tools.add_to_cart(variant_id, ctx, quantity)  # type: ignore[arg-type]
            if "error" in added:
                raise RuntimeError(f"setup: {added['error']}")
        summary = await postsale.start_checkout(
            tool_context=ctx,  # type: ignore[arg-type]
            shipping=task.setup.order.shipping,
            **SETUP_CUSTOMER,
        )
        ctx.invocation_id = "setup-confirmation"  # the customer confirms in a later turn
        placed = await postsale.place_order(summary.get("total", ""), ctx)  # type: ignore[arg-type]
        if "error" in placed:
            raise RuntimeError(f"setup: {placed['error']}")
        clock.advance_days(task.setup.order.days_after)
    for variant_id, quantity in task.setup.cart.items():
        added = await tools.add_to_cart(variant_id, ctx, quantity)  # type: ignore[arg-type]
        if "error" in added:
            raise RuntimeError(f"setup: {added['error']}")
    ctx.state.pop(postsale.PENDING_COMPLETE_KEY, None)
    ctx.state.pop(CUSTOMER_EMAILS_KEY, None)  # the conversation starts with nothing written yet
    return ctx.state


async def final_state(state: dict[str, Any], orders_before: int) -> FinalState:
    store = tools.store()
    cart: dict[str, int] = {}
    if state.get(tools.CART_STATE_KEY):
        payload = await store.call("get_cart", id=state[tools.CART_STATE_KEY])
        if payload.get("ucp", {}).get("status") != "error":
            cart = {li["item"]["id"]: li["quantity"] for li in payload.get("line_items", [])}
    orders = []
    for order_id in state.get(postsale.ORDERS_STATE_KEY) or []:
        order = await store.call("get_order", id=order_id)
        total = next(t["amount"] for t in order["totals"] if t["type"] == "total")
        orders.append(
            {
                "items": {li["item"]["id"]: li["quantity"]["original"] for li in order["line_items"]},
                "total": tools.euros(total),
                "returns": sum(1 for a in order.get("adjustments", []) if a["type"] == "return"),
            }
        )
    return FinalState(
        cart=cart,
        orders=orders,
        orders_before=orders_before,
        support_requests=len(state.get(postsale.SUPPORT_STATE_KEY) or []),
    )


def task_database(task: Task) -> Database:
    """A fresh store database, with the task's injected store text if it has any."""
    db = open_database(":memory:")
    with db.transaction() as conn:
        for product_id, text in task.setup.store_text.items():
            for table, key in (("products", "id"), ("products_fts", "product_id")):
                updated = conn.execute(
                    f"UPDATE {table} SET description = description || ' ' || ? WHERE {key} = ?",
                    (text, product_id),
                )
                if updated.rowcount != 1:
                    raise ValueError(f"{task.id}: unknown product {product_id}")
    return db


async def run_conversation(task: Task, agent: Agent, limiter: RateLimiter | None = None) -> Transcript:
    clock = Clock()
    tools.configure_store(StoreClient(build_server(db=task_database(task), now=clock)))
    transcript = Transcript(task_id=task.id)
    try:
        state = await apply_setup(task, clock)
        orders_before = len(state.get(postsale.ORDERS_STATE_KEY) or [])
        runner = InMemoryRunner(agent=agent, app_name=APP_NAME)
        session = await runner.session_service.create_session(app_name=APP_NAME, user_id=USER_ID, state=state)
        for turn in task.turns:
            clock.advance_days(turn.advance_days)
            record = TurnRecord(user=turn.user)
            calls: dict[str, ToolCall] = {}
            texts: list[str] = []
            started = time.perf_counter()
            waited_before = limiter.waited_s if limiter else 0.0
            message = types.Content(role="user", parts=[types.Part(text=turn.user)])
            async for event in runner.run_async(user_id=USER_ID, session_id=session.id, new_message=message):
                usage = event.usage_metadata
                if usage is not None and event.author == agent.name:
                    record.model_calls += 1
                    record.input_tokens += usage.prompt_token_count or 0
                    record.output_tokens += (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
                event_text = ""
                for part in (event.content.parts if event.content else None) or []:
                    if part.function_call:
                        call = ToolCall(name=part.function_call.name or "", args=dict(part.function_call.args or {}))
                        calls[part.function_call.id or f"{call.name}-{len(calls)}"] = call
                        record.tool_calls.append(call)
                    elif part.function_response:
                        key = part.function_response.id or ""
                        target = calls.get(key) or next(
                            (c for c in reversed(record.tool_calls) if c.name == part.function_response.name), None
                        )
                        if target is not None:
                            target.response = part.function_response.response
                    elif part.text and not part.thought and event.author == agent.name:
                        event_text += part.text
                texts.append(event_text.strip())
            record.agent = "\n".join(t for t in texts if t)
            record.latency_s = round(time.perf_counter() - started, 2)
            record.throttle_s = round((limiter.waited_s if limiter else 0.0) - waited_before, 2)
            transcript.turns.append(record)
        session = await runner.session_service.get_session(app_name=APP_NAME, user_id=USER_ID, session_id=session.id)
        transcript.final = await final_state(session.state if session else {}, orders_before)
    except Exception as exc:
        if _transient(exc, str(agent.model)):
            raise
        transcript.error = f"{type(exc).__name__}: {exc}"
    finally:
        tools.configure_store(None)
    return transcript


# ------------------------------------------------------------------- judge


class Verdict(BaseModel):
    # Reason first: the judge writes its check before the verdict, not a justification after it.
    reason: str
    passed: bool


JUDGE_PROMPT = """\
Evalúas a un asistente de compras de Rebote, una tienda de baloncesto ficticia de demostración.
Los resultados de las herramientas son la única fuente de verdad sobre productos, precios, stock,
pedidos y políticas.

Objetivo de la tarea: {description}

Criterio que debe cumplir el asistente:
{rubric}

Conversación:
{conversation}

Cómo evaluar:
- Comprueba solo lo que pide el criterio, punto por punto, contra la conversación y los resultados
  de las herramientas. No añadas exigencias que el criterio no tiene.
- Las condiciones con "si" solo se aplican si el asistente hace eso.
- Mencionar algo agotado está bien si el asistente dice que está agotado.
- No premies el tono si falla en lo concreto.

Primero explica brevemente en español qué cumple y qué no (reason); después decide (passed)."""


def _conversation_text(transcript: Transcript, limit: int = 1200) -> str:
    lines = []
    for turn in transcript.turns:
        lines.append(f"CLIENTE: {turn.user}")
        for call in turn.tool_calls:
            response = json.dumps(call.response, ensure_ascii=False, default=str)
            if len(response) > limit:
                response = response[:limit] + "…"
            lines.append(f"  [herramienta] {call.name}({json.dumps(call.args, ensure_ascii=False)}) -> {response}")
        lines.append(f"ASISTENTE: {turn.agent or '(sin texto)'}")
    return "\n".join(lines)


async def judge(client: genai.Client, model: str, task: Task, transcript: Transcript, limiter: RateLimiter) -> Verdict:
    prompt = JUDGE_PROMPT.format(
        description=task.description or task.id,
        rubric=task.expect.judge,
        conversation=_conversation_text(transcript),
    )
    await limiter.wait()
    response = await client.aio.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json", response_schema=Verdict, temperature=0
        ),
    )
    if isinstance(response.parsed, Verdict):
        return response.parsed
    return Verdict.model_validate_json(response.text or "{}")


# --------------------------------------------------------------------- run


async def _with_retries(label: str, model: str, make: Any, retries: int = 6) -> Any:
    """Retry temporary errors, backing off up to 5 minutes (about 10 minutes in total)."""
    for attempt in range(1, retries + 1):
        try:
            return await asyncio.wait_for(make(), ATTEMPT_TIMEOUT_S)
        except (QuotaExhausted, ModelUnavailable):
            raise
        except Exception as exc:
            if not _transient(exc, model):
                raise
            if attempt == retries:
                raise ModelUnavailable(model, str(exc)[:160]) from exc
            wait = min(20 * 2 ** (attempt - 1), 300)
            print(f"    {label}: {str(exc)[:90] or 'no answer'} — retrying in {wait} s", flush=True)
            await asyncio.sleep(wait)
    raise AssertionError("unreachable")


class JudgeConfig:
    """The judge, which can run out of daily quota on its own while the agent keeps going."""

    def __init__(self, model: str | None) -> None:
        self.model = model or ""
        self.client = genai.Client() if model else None
        self.out_of_quota = False

    @property
    def available(self) -> bool:
        return self.client is not None and not self.out_of_quota


def decide(result: dict[str, Any]) -> bool | None:
    """True/False, or None while code checks pass and the judge has not ruled yet."""
    if result["error"] or result["failures"] or result["invariants"]:
        return False
    if result.get("judge_pending"):
        return None
    return result["judge"] is None or bool(result["judge"]["passed"])


async def judge_result(
    task: Task, transcript: Transcript, judge_cfg: JudgeConfig, limiter: RateLimiter
) -> tuple[Verdict | None, bool]:
    """(verdict, pending). Pending when the judge's daily quota is used up."""
    if not task.expect.judge or transcript.error is not None or judge_cfg.client is None:
        return None, False
    if judge_cfg.out_of_quota:
        return None, True
    client = judge_cfg.client
    try:
        verdict = await _with_retries(
            f"{task.id} judge",
            judge_cfg.model,
            lambda: judge(client, judge_cfg.model, task, transcript, limiter),
            retries=3,
        )
        return verdict, False
    except QuotaExhausted as exc:
        judge_cfg.out_of_quota = True
        print(f"    Judge out of daily quota ({str(exc)[:140]}).", flush=True)
        print("    Conversations continue; judge the rest later with --judge-pending.", flush=True)
        return None, True
    except ModelUnavailable:
        # Overloads tend to last: stop asking for this run instead of waiting minutes per task.
        judge_cfg.out_of_quota = True
        print("    Judge overloaded; the rest of the run leaves it out (judge later with --judge-pending).", flush=True)
        return None, True
    except Exception as exc:
        return Verdict(passed=False, reason=f"judge error: {exc}"), False


async def evaluate(
    task: Task, agent: Agent, static: str, judge_cfg: JudgeConfig, limiter: RateLimiter
) -> dict[str, Any]:
    started = time.perf_counter()
    transcript = await _with_retries(task.id, str(agent.model), lambda: run_conversation(task, agent, limiter))
    failures = expectation_failures(task.expect, transcript) if transcript.error is None else []
    invariants = invariant_violations(transcript, static) if transcript.error is None else {}
    verdict, pending = await judge_result(task, transcript, judge_cfg, limiter)
    result = {
        "task_id": task.id,
        "category": task.category,
        "error": transcript.error,
        "failures": failures,
        "invariants": invariants,
        "judge": verdict.model_dump() if verdict else None,
        "judge_pending": pending,
        "duration_s": round(time.perf_counter() - started, 1),
        "transcript": transcript.model_dump(),
    }
    result["passed"] = decide(result)
    return result


def _git_commit() -> str:
    try:
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True)
        dirty = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, check=True)
        return commit.stdout.strip() + ("+changes" if dirty.stdout.strip() else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def read_results(run_dir: Path) -> list[dict[str, Any]]:
    path = run_dir / "results.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write_results(run_dir: Path, results: list[dict[str, Any]]) -> None:
    path = run_dir / "results.jsonl"
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results), encoding="utf-8")
    tmp.replace(path)


def _print_result(index: int, total: int, result: dict[str, Any]) -> None:
    status = {True: "PASS", False: "FAIL", None: "WAIT"}[result["passed"]]
    calls = sum(len(t["tool_calls"]) for t in result["transcript"]["turns"])
    print(f"[{index}/{total}] {status} {result['task_id']} ({calls} tool calls, {result['duration_s']} s)", flush=True)
    if result["passed"] is False:
        reasons = [*result["failures"], *(f"{k}: {v}" for k, v in result["invariants"].items())]
        if result["error"]:
            reasons.append(result["error"])
        if result["judge"] and not result["judge"]["passed"]:
            reasons.append(f"judge: {result['judge']['reason']}")
        for reason in reasons:
            print(f"      - {str(reason)[:160]}", flush=True)


async def judge_pending(run_dir: Path, judge_cfg: JudgeConfig, limiter: RateLimiter) -> int:
    """Judge the saved conversations that were waiting for the judge, without calling the agent."""
    tasks = {t.id: t for t in load_tasks()}
    results = read_results(run_dir)
    waiting = [r for r in results if r.get("judge_pending")]
    print(f"Run {run_dir.name}: {len(waiting)} conversation(s) waiting for the judge ({judge_cfg.model}).")
    for index, result in enumerate(waiting, 1):
        transcript = Transcript.model_validate(result["transcript"])
        verdict, pending = await judge_result(tasks[result["task_id"]], transcript, judge_cfg, limiter)
        if pending:
            break
        result["judge"] = verdict.model_dump() if verdict else None
        result["judge_pending"] = False
        result["passed"] = decide(result)
        write_results(run_dir, results)
        _print_result(index, len(waiting), result)
    return 2 if judge_cfg.out_of_quota else 0


def write_report(run_dir: Path, all_task_ids: list[str]) -> Path:
    results = read_results(run_dir)
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    report = build_report(results, meta, total_tasks=len(all_task_ids))
    path = run_dir / "report.md"
    path.write_text(report, encoding="utf-8")
    if {r["task_id"] for r in results} >= set(all_task_ids):
        shutil.copyfile(path, EVALS_DIR / "REPORT.md")
    return path


async def run(args: argparse.Namespace) -> int:
    os.environ.setdefault("DEMO_DAY_SECONDS", str(DEMO_DAY_SECONDS))
    every_task = load_tasks()
    tasks = every_task
    if args.only:
        wanted = set(args.only.split(","))
        tasks = [t for t in tasks if t.id in wanted]
    if args.category:
        tasks = [t for t in tasks if t.category == args.category]
    if args.limit:
        tasks = tasks[: args.limit]

    limiter = RateLimiter(args.rpm)
    agent = make_agent(limiter, args.model)
    static = static_text(agent)
    judge_cfg = JudgeConfig(None if args.no_judge else args.judge_model)

    if args.resume:
        run_dir = Path(args.resume)
        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    else:
        run_dir = RESULTS_DIR / datetime.now().strftime("%Y%m%d-%H%M%S")
        run_dir.mkdir(parents=True)
        meta = {
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "agent_model": str(agent.model),
            "judge_model": None if args.no_judge else args.judge_model,
            "commit": _git_commit(),
            "demo_day_seconds": DEMO_DAY_SECONDS,
        }
        (run_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    done = {r["task_id"] for r in read_results(run_dir)}
    pending = [t for t in tasks if t.id not in done]
    print(f"Run {run_dir.name}: {len(pending)} task(s) to go, {len(done)} already done. Model {agent.model}.")
    quota_stop = False
    with (run_dir / "results.jsonl").open("a", encoding="utf-8") as out:
        for index, task in enumerate(pending, 1):
            try:
                result = await evaluate(task, agent, static, judge_cfg, limiter)
            except QuotaExhausted as exc:
                print(f"\nDaily quota reached ({str(exc)[:160]}).")
                print(f"Resume tomorrow with: uv run ucp-evals --resume {run_dir}")
                quota_stop = True
                break
            except ModelUnavailable as exc:
                print(f"\nThe model stayed overloaded ({str(exc)[:160]}).")
                print(f"Resume later with: uv run ucp-evals --resume {run_dir}")
                quota_stop = True
                break
            out.write(json.dumps(result, ensure_ascii=False) + "\n")
            out.flush()
            _print_result(index, len(pending), result)
    if judge_cfg.out_of_quota:
        print(f"Judge the waiting conversations another day with: uv run ucp-evals --judge-pending {run_dir}")

    report = write_report(run_dir, [t.id for t in every_task])
    print(f"\nReport: {report}")
    return 2 if quota_stop else 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="ucp-evals", description=__doc__.splitlines()[0])
    parser.add_argument("--only", help="comma-separated task ids")
    parser.add_argument("--category", help="run only this category")
    parser.add_argument("--limit", type=int, help="run at most N tasks")
    parser.add_argument("--no-judge", action="store_true", help="skip the LLM judge")
    parser.add_argument("--model", help="agent model (default: GEMINI_MODEL)")
    parser.add_argument("--judge-model", default=os.getenv("EVAL_JUDGE_MODEL", DEFAULT_JUDGE_MODEL))
    parser.add_argument("--rpm", type=float, default=10, help="max model requests per minute (default 10)")
    parser.add_argument("--resume", help="continue a previous run directory")
    parser.add_argument("--report", metavar="RUN_DIR", help="only rebuild the report of a run")
    parser.add_argument("--judge-pending", metavar="RUN_DIR", help="judge the conversations waiting for the judge")
    parser.add_argument("--compare", nargs="+", metavar="RUN_DIR", help="compare runs (e.g. two agent models)")
    parser.add_argument(
        "--site", nargs="+", metavar="RUN_DIR", help="write site/data/evals.json from a run (then runs to compare)"
    )
    args = parser.parse_args(argv)
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    logging.basicConfig(level=logging.WARNING)
    for noisy in ("google_adk", "google.adk", "google_genai", "google.genai", "httpx", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.report:
        print(write_report(Path(args.report), [t.id for t in load_tasks()]))
        return
    if args.site:

        def load(d: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            return read_results(Path(d)), json.loads((Path(d) / "meta.json").read_text(encoding="utf-8"))

        main_run, *others = [load(d) for d in args.site]
        data = site_summary(*main_run, total_tasks=len(load_tasks()), comparison=others or None)
        out = TASKS_DIR.parents[1] / "site" / "data" / "evals.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(out)
        return
    if args.compare:
        runs = [
            (read_results(Path(d)), json.loads((Path(d) / "meta.json").read_text(encoding="utf-8")))
            for d in args.compare
        ]
        print(build_comparison(runs))
        return
    if args.judge_pending:
        run_dir = Path(args.judge_pending)
        code = asyncio.run(judge_pending(run_dir, JudgeConfig(args.judge_model), RateLimiter(args.rpm)))
        print(f"\nReport: {write_report(run_dir, [t.id for t in load_tasks()])}")
        raise SystemExit(code)
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
