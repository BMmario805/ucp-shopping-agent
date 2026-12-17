"""The public chat page: sessions, limits and errors, with a stub agent (no model)."""

from __future__ import annotations

from types import SimpleNamespace

from google.adk.sessions import InMemorySessionService
from google.genai import types
from starlette.testclient import TestClient

from ucp_shopping_agent.web.app import Limits, create_app


class StubRunner:
    """Echoes the message back as the agent; enough to test the web layer."""

    def __init__(self, fail: bool = False) -> None:
        self.session_service = InMemorySessionService()
        self.fail = fail
        self.seen: list[tuple[str, str]] = []

    async def run_async(self, user_id: str, session_id: str, new_message: types.Content):
        if self.fail:
            raise RuntimeError("model down")
        self.seen.append((session_id, new_message.parts[0].text))
        yield SimpleNamespace(
            author="rebote_shopping_assistant",
            content=types.Content(role="model", parts=[types.Part(text=f"eco: {new_message.parts[0].text}")]),
        )


def client(runner: StubRunner, limits: Limits | None = None) -> TestClient:
    return TestClient(create_app(runner=runner, limits=limits or Limits(100, 1000)))


def test_page_and_health() -> None:
    web = client(StubRunner())
    assert "Rebote" in web.get("/").text
    assert web.get("/healthz").json() == {"status": "ok"}


def test_a_conversation_keeps_its_own_session() -> None:
    runner = StubRunner()
    web = client(runner)
    first = web.post("/api/chat", json={"message": "hola"}).json()
    second = web.post("/api/chat", json={"message": "otra", "session_id": first["session_id"]}).json()
    other = web.post("/api/chat", json={"message": "yo"}).json()
    assert first["reply"] == "eco: hola"
    assert second["session_id"] == first["session_id"]
    assert other["session_id"] != first["session_id"]
    assert len(first["session_id"]) == 32  # unguessable, not a counter


def test_an_unknown_session_id_gets_a_new_session() -> None:
    reply = client(StubRunner()).post("/api/chat", json={"message": "hola", "session_id": "../../admin"}).json()
    assert reply["session_id"] != "../../admin"


def test_limits_per_visitor_and_per_day() -> None:
    web = client(StubRunner(), Limits(per_minute=2, per_day=3))
    headers = {"x-forwarded-for": "203.0.113.7, 10.0.0.1"}
    codes = [web.post("/api/chat", json={"message": "x"}, headers=headers).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    assert web.post("/api/chat", json={"message": "x"}, headers={"x-forwarded-for": "198.51.100.2"}).status_code == 200
    capped = web.post("/api/chat", json={"message": "x"}, headers={"x-forwarded-for": "198.51.100.3"})
    assert capped.status_code == 429
    assert "límite de mensajes por hoy" in capped.json()["error"]


def test_bad_requests_and_model_errors() -> None:
    web = client(StubRunner(fail=True))
    assert web.post("/api/chat", json={"message": "  "}).status_code == 400
    assert web.post("/api/chat", content=b"not json").status_code == 400
    down = web.post("/api/chat", json={"message": "hola"})
    assert down.status_code == 503
    assert "Traceback" not in down.text and "model down" not in down.text
