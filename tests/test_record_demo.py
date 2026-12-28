"""The demo recorder keeps what it has when the model's daily quota runs out."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from ucp_shopping_agent.evals.checks import Transcript, TurnRecord
from ucp_shopping_agent.evals.runner import QuotaExhausted

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "record_demo.py"


def test_an_interrupted_recording_resumes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("record_demo", SCRIPT)
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    monkeypatch.setattr(demo, "OUT", tmp_path / "conversations.json")
    monkeypatch.setattr(demo, "PARTIAL", tmp_path / "partial.json")
    monkeypatch.setattr(demo, "_git_commit", lambda: "abc1234")
    ids = [s["id"] for s in demo.SCENARIOS]
    played: list[str] = []
    quota = 3

    async def fake_conversation(task, agent, limiter) -> Transcript:
        if len(played) == quota:
            raise QuotaExhausted("model", "limit 500")
        played.append(task.id)
        return Transcript(task_id=task.id, turns=[TurnRecord(user="hola", agent="hola")])

    monkeypatch.setattr(demo, "run_conversation", fake_conversation)
    with pytest.raises(SystemExit, match="3 of 4 recorded"):
        demo.main()
    assert not demo.OUT.exists()  # the site never gets a half-recorded demo

    quota = 4
    demo.main()
    assert played == ids  # nothing recorded twice
    assert [c["id"] for c in json.loads(demo.OUT.read_text(encoding="utf-8"))["conversations"]] == ids
    assert not demo.PARTIAL.exists()
