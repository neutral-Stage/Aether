"""POST /guide and what the agent calls share one function, and the endpoint answers as it did
when it was all one body."""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from aether.core.config import Config
from aether.guide.plan import GuideStep
from aether.guide.session import GuideSession
from sidecar import guide_api

STEP = GuideStep("Click Add", target="Add")
NO_KEY = "Guide mode needs a cloud model key (see configs/router.yaml)."
NO_STEPS = "Couldn't work out the steps for that. Try asking Aether to do it."


@pytest.fixture(autouse=True)
def guides(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """A planner, a click watcher and an audit log that are not real. ``run`` lasts until the
    guide is told to stop."""
    made = SimpleNamespace(steps=[STEP], planned=[], audited=[])

    def plan_steps(goal: str, client: object, **kw: str) -> list[GuideStep]:
        made.planned.append((goal, client, kw))
        if isinstance(made.steps, Exception):
            raise made.steps
        return made.steps

    async def run(self: GuideSession) -> str:
        self.status = "running"
        while await self._commands.get() != "stop":
            pass
        self.status = "stopped"
        return self.status

    monkeypatch.setattr(Config, "has_cloud_llm", lambda self: True)
    monkeypatch.setattr(guide_api.talk_api, "_client", lambda cfg: "client")
    monkeypatch.setattr(guide_api, "_screen_summary", lambda redact: ("screen", "notes"))
    monkeypatch.setattr(guide_api.plan, "plan_steps", plan_steps)
    monkeypatch.setattr(guide_api.ClickWatcher, "start", lambda self: False)
    monkeypatch.setattr(GuideSession, "run", run)
    monkeypatch.setattr(guide_api.AuditLog, "get", classmethod(lambda cls, **kw: SimpleNamespace(
        record=lambda event, **kw: made.audited.append((event, kw)))))
    guide_api._GUIDES.clear()
    guide_api._TASKS.clear()
    yield made
    guide_api._GUIDES.clear()
    guide_api._TASKS.clear()


# (goal, what the planner gives, whether there is a key) -> (status, detail)
FAILURES = [
    ("  ", [STEP], True, 400, "goal is required"),
    ("fold a crane", [STEP], False, 400, NO_KEY),
    ("fold a crane", [], True, 422, NO_STEPS),
    ("fold a crane", RuntimeError("no such model"), True, 502,
     "Could not plan the guide: no such model"),
]


def test_endpoint_behaves_as_before(sidecar_client, guides, monkeypatch) -> None:  # noqa: ANN001
    resp = sidecar_client.post("/guide", json={"goal": "show me how  to rename a playlist"})
    body = resp.json()
    first = body.pop("guide_id")
    assert resp.status_code == 200
    assert body.pop("status") in ("ready", "running")     # its task may have begun
    assert body == {"goal": "rename a playlist", "index": 0, "total": 1,
                    "steps": [STEP.as_dict()], "click_detection": False, "source": "model"}
    assert guides.planned == [
        ("rename a playlist", "client", {"screen_summary": "screen", "pack_hint": "notes"})]
    assert guides.audited == [
        ("guide_start", {"summary": "rename a playlist", "extra": {"steps": 1}})]

    # A written guide needs no model. The guide before it ends.
    monkeypatch.setattr(Config, "has_cloud_llm", lambda self: False)
    body = sidecar_client.post("/guide", json={"goal": "how do I add a printer"}).json()
    assert (body["source"], body["total"], len(guides.planned)) == ("recipe", 4, 1)
    assert sidecar_client.get(f"/guide/{first}").json()["status"] == "stopped"

    for goal, steps, key, status, detail in FAILURES:
        guides.steps = steps
        monkeypatch.setattr(Config, "has_cloud_llm", lambda self, key=key: key)
        resp = sidecar_client.post("/guide", json={"goal": goal})
        assert (resp.status_code, resp.json()) == (status, {
            "ok": False, "status_code": status,
            "error": {"code": f"http_{status}", "message": detail}})
    assert len(guides.audited) == 2 and len(guide_api._GUIDES) == 2


@pytest.mark.parametrize("goal, steps, key, status, detail", FAILURES)
def test_begin_guide_says_why_it_failed(
        guides, monkeypatch, goal, steps, key, status, detail) -> None:  # noqa: ANN001
    guides.steps = steps
    monkeypatch.setattr(Config, "has_cloud_llm", lambda self: key)
    with pytest.raises(guide_api.GuideError) as failed:
        asyncio.run(guide_api.begin_guide(goal))
    assert (failed.value.status, failed.value.detail, str(failed.value)) == (
        status, detail, detail)
    assert guide_api._GUIDES == {} and guides.audited == []
