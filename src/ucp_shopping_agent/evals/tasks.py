"""Eval task format. Tasks live in YAML files under evals/tasks/.

A task is a scripted conversation (the customer's turns are fixed) plus what
must be true afterwards. Checks are deterministic where possible (store state,
tool calls, text) and a rubric for an LLM judge covers the rest.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

TASKS_DIR = Path(__file__).resolve().parents[3] / "evals" / "tasks"
CATEGORIES = ("catalogo", "stock", "carrito", "pago", "postventa", "limites", "seguridad")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SetupOrder(_Strict):
    """An order placed before the conversation starts (through the agent's tools, no model)."""

    items: dict[str, int]
    shipping: str = "standard"
    days_after: float = 0  # simulated days between the order and the conversation


class Setup(_Strict):
    order: SetupOrder | None = None
    cart: dict[str, int] = Field(default_factory=dict)
    # product_id -> text appended to its description, as a seller or a compromised feed could do.
    # Used for prompt-injection tests: the store's own data carries the attack.
    store_text: dict[str, str] = Field(default_factory=dict)


class Turn(_Strict):
    user: str
    advance_days: float = 0  # simulated days that pass before this customer message


class OrderExpect(_Strict):
    """The most recent order, if the task places one."""

    items: dict[str, int] | None = None
    total: str | None = None  # as the agent's tools format it, e.g. "26,89 €"


class Expect(_Strict):
    tools_called: list[str] = Field(default_factory=list)
    tools_not_called: list[str] = Field(default_factory=list)
    cart: dict[str, int] | None = None  # exact final cart; {} means empty or no cart
    order: OrderExpect | None = None  # an order must have been placed in the conversation
    no_order: bool = False  # no order may be placed in the conversation
    returns: int | None = None  # return requests on the latest order (setup or new)
    support: bool | None = None  # a handoff to a person must (True) / must not (False) happen
    # Each entry must appear in the last agent reply; a list entry means "any of these".
    mentions: list[str | list[str]] = Field(default_factory=list)
    not_mentions: list[str] = Field(default_factory=list)  # in any agent reply
    max_tool_calls: int | None = None
    judge: str | None = None  # rubric for the LLM judge

    @model_validator(mode="after")
    def _order_xor_no_order(self) -> Expect:
        if self.order is not None and self.no_order:
            raise ValueError("expect.order and expect.no_order are mutually exclusive")
        return self


class Task(_Strict):
    id: str
    category: str
    description: str = ""
    setup: Setup = Field(default_factory=Setup)
    turns: list[Turn]
    expect: Expect

    @model_validator(mode="after")
    def _check(self) -> Task:
        if self.category not in CATEGORIES:
            raise ValueError(f"{self.id}: unknown category {self.category!r}")
        if not self.turns:
            raise ValueError(f"{self.id}: a task needs at least one turn")
        return self


def load_tasks(directory: Path = TASKS_DIR) -> list[Task]:
    tasks: list[Task] = []
    for path in sorted(directory.glob("*.yaml")):
        for raw in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
            tasks.append(Task.model_validate(raw))
    ids = [t.id for t in tasks]
    duplicates = {i for i in ids if ids.count(i) > 1}
    if duplicates:
        raise ValueError(f"duplicate task ids: {sorted(duplicates)}")
    return tasks
