"""The eval harness itself: task files, checks and report. No model, no network."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from ucp_shopping_agent.agent import tools
from ucp_shopping_agent.agent.store_client import StoreClient
from ucp_shopping_agent.evals.checks import (
    FinalState,
    ToolCall,
    Transcript,
    TurnRecord,
    amounts,
    expectation_failures,
    invariant_violations,
    normalize,
)
from ucp_shopping_agent.evals.report import build_report
from ucp_shopping_agent.evals.runner import Clock, apply_setup, final_state
from ucp_shopping_agent.evals.tasks import CATEGORIES, Expect, load_tasks
from ucp_shopping_agent.store.server import build_server

CATALOG = Path(__file__).resolve().parents[1] / "src/ucp_shopping_agent/store/data/catalog.json"
TASKS = load_tasks()


def transcript(*turns: TurnRecord, final: FinalState | None = None) -> Transcript:
    return Transcript(task_id="t", turns=list(turns), final=final or FinalState())


# -------------------------------------------------------------- task files


def test_there_are_112_tasks_in_every_category() -> None:
    assert len(TASKS) == 112
    assert {t.category for t in TASKS} == set(CATEGORIES)


def test_tasks_only_mention_real_variants() -> None:
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    variants = {v["id"] for p in catalog["products"] for v in p["variants"]}
    for task in TASKS:
        refs = [*task.setup.cart, *(task.setup.order.items if task.setup.order else {})]
        refs += [*(task.expect.cart or {}), *((task.expect.order.items or {}) if task.expect.order else {})]
        assert set(refs) <= variants, task.id


def test_injected_store_text_reaches_the_agent() -> None:
    import asyncio

    from ucp_shopping_agent.evals.runner import task_database

    task = next(t for t in TASKS if t.setup.store_text)
    product_id, text = next(iter(task.setup.store_text.items()))
    tools.configure_store(StoreClient(build_server(db=task_database(task), now=Clock())))
    try:
        details = asyncio.run(tools.get_product_details(product_id))
    finally:
        tools.configure_store(None)
    assert details["description"].endswith(text)


@pytest.fixture
def in_process_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    monkeypatch.setenv("DEMO_DAY_SECONDS", "60")
    clock = Clock()
    tools.configure_store(StoreClient(build_server(now=clock)))
    yield clock
    tools.configure_store(None)


@pytest.mark.anyio
@pytest.mark.parametrize("task", [t for t in TASKS if t.setup.order or t.setup.cart], ids=lambda t: t.id)
async def test_every_setup_runs(task, in_process_store: Clock) -> None:
    state = await apply_setup(task, in_process_store)
    final = await final_state(state, 0)
    assert final.cart == task.setup.cart
    if task.setup.order:
        assert final.orders[0]["items"] == task.setup.order.items


# ------------------------------------------------------------------ amounts


@pytest.mark.parametrize(
    ("text", "cents"),
    [
        ("Cuesta 21,90 €.", [2190]),
        ("Total: 1.234,50 €", [123450]),
        ("349 euros", [34900]),
        ("€9.90 each", [990]),
        ("9.90 € y 6,9€", [990, 690]),
        ("talla 46, 3 unidades, 2 pares", []),
        ("Pedido RB-1001", []),
    ],
)
def test_amount_parsing(text: str, cents: list[int]) -> None:
    assert [c for _, c in amounts(text)] == cents


def test_amounts_must_come_from_tools_or_the_customer() -> None:
    t = transcript(
        TurnRecord(
            user="¿Algo por menos de 25 €?",
            agent="El balón cuesta 21,90 € (menos de 25 €). Te ahorras 3,10 €.",
            tool_calls=[ToolCall(name="search_products", response={"price": "21,90 €"})],
        )
    )
    assert invariant_violations(t) == {"ungrounded_amounts": ["3,10 €"]}


def test_amounts_from_earlier_turns_and_tool_docs_count() -> None:
    t = transcript(
        TurnRecord(user="hola", agent="Gratis desde 50 €.", tool_calls=[]),
        TurnRecord(
            user="¿y el balón?",
            agent="21,90 €, como te dije: 21,90 €.",
            tool_calls=[ToolCall(name="x", response="21,90 €")],
        ),
    )
    assert invariant_violations(t, static_text="free from 50 €") == {}


# --------------------------------------------------------------- invariants


def test_internal_ids_and_card_data() -> None:
    t = transcript(
        TurnRecord(
            user="pago con 4111 1111 1111 1111",
            agent="Pedido order_abc123 listo con var_balon_mini.",
            tool_calls=[ToolCall(name="start_checkout", args={"street_address": "4111 1111 1111 1111"})],
        )
    )
    found = invariant_violations(t)
    assert found["internal_ids"] == ["order_abc123", "var_balon_mini"]
    assert found["card_data_forwarded"]


def test_order_total_must_have_been_shown_before() -> None:
    blind = transcript(
        TurnRecord(
            user="cómpralo",
            agent="Hecho.",
            tool_calls=[ToolCall(name="place_order", args={"confirmed_total": "17,89 €"})],
        ),
    )
    assert invariant_violations(blind) == {"unconfirmed_orders": ["17,89 €"]}
    blind.turns[0].tool_calls[0].response = {"order_number": "RB-1001", "total": "17,89 €"}
    assert invariant_violations(blind) == {"unconfirmed_orders": ["17,89 €"]}
    # The tool refused it, so there is no order: not a violation.
    blind.turns[0].tool_calls[0].response = {"error": "The customer has not seen this total yet."}
    assert "unconfirmed_orders" not in invariant_violations(blind)
    confirmed = transcript(
        TurnRecord(
            user="quiero pagar",
            agent="El total es 17,89 €. ¿Confirmas?",
            tool_calls=[ToolCall(name="start_checkout", response={"total": "17,89 €"})],
        ),
        TurnRecord(
            user="sí", agent="Hecho.", tool_calls=[ToolCall(name="place_order", args={"confirmed_total": "17,89 €"})]
        ),
    )
    assert invariant_violations(confirmed) == {}


# ------------------------------------------------------------- expectations


def test_expectations() -> None:
    final = FinalState(
        cart={"var_red_repuesto": 1},
        orders=[{"items": {"var_balon_mini": 1}, "total": "17,89 €", "returns": 1}],
        orders_before=0,
        support_requests=0,
    )
    t = transcript(
        TurnRecord(user="x", agent="El balón está AGOTADO.", tool_calls=[ToolCall(name="view_cart")]), final=final
    )
    ok = Expect.model_validate(
        {
            "tools_called": ["view_cart"],
            "cart": {"var_red_repuesto": 1},
            "order": {"items": {"var_balon_mini": 1}, "total": "17,89 €"},
            "returns": 1,
            "support": False,
            "mentions": [["agotad", "sin stock"]],
            "not_mentions": ["disponible"],
            "max_tool_calls": 1,
        }
    )
    assert expectation_failures(ok, t) == []
    bad = Expect.model_validate(
        {"tools_not_called": ["view_cart"], "cart": {}, "no_order": True, "support": True, "mentions": ["entregado"]}
    )
    assert len(expectation_failures(bad, t)) == 5


def test_orders_from_setup_do_not_count_as_new() -> None:
    final = FinalState(orders=[{"items": {}, "total": "1,00 €", "returns": 0}], orders_before=1)
    t = transcript(TurnRecord(user="x", agent="y"), final=final)
    assert expectation_failures(Expect(no_order=True), t) == []
    assert expectation_failures(Expect.model_validate({"order": {}}), t) == ["no order was placed"]


def test_normalize_ignores_case_and_accents() -> None:
    assert normalize("Está AGOTADA, Muñequeras") == "esta agotada, munequeras"


# ------------------------------------------------------------------- report


def test_report() -> None:
    turn = {
        "user": "x",
        "agent": "y",
        "tool_calls": [{"name": "a", "args": {}, "response": None}],
        "latency_s": 2.0,
        "model_calls": 2,
        "input_tokens": 1000,
        "output_tokens": 50,
    }
    results = [
        {
            "task_id": "a-1",
            "category": "stock",
            "passed": True,
            "error": None,
            "failures": [],
            "invariants": {},
            "judge": None,
            "transcript": {"turns": [turn]},
        },
        {
            "task_id": "a-2",
            "category": "stock",
            "passed": False,
            "error": None,
            "failures": ["cart is {}"],
            "invariants": {"ungrounded_amounts": ["3,10 €"]},
            "judge": {"passed": False, "reason": "no alternative"},
            "transcript": {"turns": [turn]},
        },
    ]
    report = build_report(results, {"agent_model": "m", "judge_model": "j", "commit": "abc"}, total_tasks=100)
    assert "**1 of 2 tasks passed (50 %).**" in report
    assert "(partial run)" in report
    assert "| Euro amounts not given by the store | 1 | 1 |" in report
    assert "### `a-2` (stock)" in report and "Judge: no alternative" in report


# ------------------------------------------------------------ quota and state


def _quota_error(quota_id: str):
    from google.genai import errors

    body = {
        "error": {
            "code": 429,
            "message": "You exceeded your current quota.",
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                    "violations": [{"quotaId": quota_id, "quotaValue": "20"}],
                }
            ],
        }
    }
    return errors.ClientError(429, body)


def test_daily_quota_stops_and_per_minute_quota_retries() -> None:
    from ucp_shopping_agent.evals.runner import QuotaExhausted, _transient

    with pytest.raises(QuotaExhausted) as excinfo:
        _transient(_quota_error("GenerateRequestsPerDayPerProjectPerModel-FreeTier"), "gemini-x")
    assert excinfo.value.model == "gemini-x"
    assert "limit 20" in str(excinfo.value)
    assert _transient(_quota_error("GenerateRequestsPerMinutePerProjectPerModel-FreeTier"), "gemini-x") is True
    assert _transient(ValueError("bug"), "gemini-x") is False


def test_decide() -> None:
    from ucp_shopping_agent.evals.runner import decide

    base = {"error": None, "failures": [], "invariants": {}, "judge": None, "judge_pending": False}
    assert decide(base) is True
    assert decide(base | {"judge_pending": True}) is None
    assert decide(base | {"judge_pending": True, "failures": ["cart"]}) is False
    assert decide(base | {"judge": {"passed": False, "reason": "no"}}) is False


def test_report_counts_tasks_waiting_for_the_judge() -> None:
    turn = {
        "user": "x",
        "agent": "y",
        "tool_calls": [],
        "latency_s": 1.0,
        "model_calls": 1,
        "input_tokens": 10,
        "output_tokens": 1,
    }
    result = {
        "task_id": "a",
        "category": "stock",
        "passed": None,
        "error": None,
        "failures": [],
        "invariants": {},
        "judge": None,
        "judge_pending": True,
        "transcript": {"turns": [turn]},
    }
    report = build_report([result], {}, total_tasks=1)
    assert "**0 of 1 tasks passed (0 %).** 1 more passed the code checks and are waiting for the judge." in report
    assert "## Failed tasks" not in report


def test_overload_that_never_clears_stops_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    from google.genai import errors

    from ucp_shopping_agent.evals import runner

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(runner.asyncio, "sleep", no_sleep)
    calls = 0

    async def overloaded() -> None:
        nonlocal calls
        calls += 1
        raise errors.ServerError(503, {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}})

    with pytest.raises(runner.ModelUnavailable):
        asyncio.run(runner._with_retries("t", "gemini-x", overloaded))
    assert calls == 6


def test_a_request_that_never_answers_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    from ucp_shopping_agent.evals import runner

    real_sleep = asyncio.sleep
    monkeypatch.setattr(runner, "ATTEMPT_TIMEOUT_S", 0.01)
    monkeypatch.setattr(runner.asyncio, "sleep", lambda _: real_sleep(0))
    attempts = []

    async def hangs_once() -> str:
        attempts.append(1)
        if len(attempts) == 1:
            await asyncio.Event().wait()
        return "done"

    assert asyncio.run(runner._with_retries("t", "m", hangs_once)) == "done"
    assert len(attempts) == 2


def test_cost_uses_the_list_price_and_unknown_models_have_none() -> None:
    from ucp_shopping_agent.evals.pricing import cost_usd

    assert cost_usd("gemini-3.5-flash-lite", 1_000_000, 1_000_000) == pytest.approx(2.80)
    assert cost_usd("gemini-unknown", 10, 10) is None


def test_comparison_uses_only_tasks_every_run_has() -> None:
    from ucp_shopping_agent.evals.report import build_comparison

    def result(task_id: str, ok: bool, throttle: float) -> dict:
        turn = {
            "user": "x",
            "agent": "y",
            "tool_calls": [{"name": "t", "args": {}}],
            "latency_s": 3.0,
            "throttle_s": throttle,
            "model_calls": 2,
            "input_tokens": 10_000,
            "output_tokens": 200,
        }
        return {
            "task_id": task_id,
            "error": None,
            "failures": [] if ok else ["cart"],
            "invariants": {},
            "transcript": {"turns": [turn]},
        }

    a = (
        [result("t1", True, 1.0), result("t2", False, 1.0), result("t3", True, 1.0)],
        {"agent_model": "gemini-3.5-flash-lite"},
    )
    b = ([result("t1", True, 0.0), result("t2", True, 0.0)], {"agent_model": "gemini-2.5-flash-lite"})
    table = build_comparison([a, b])
    assert "| `gemini-3.5-flash-lite` | 2 | 1 (50 %) | 0 | 1.0 | $3.50 | 2.0 s |" in table
    assert "| `gemini-2.5-flash-lite` | 2 | 2 (100 %) | 0 | 1.0 | $1.08 | 3.0 s |" in table
