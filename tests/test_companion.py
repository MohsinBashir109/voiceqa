"""The companion's controller with a fake CDP session (no browser). The panel itself: live tests."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError

from voiceqa import companion as companion_module
from voiceqa.companion import BINDING, WORLD, Companion


@dataclass
class FakeSession:
    owner: "FakeContext"
    sent: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    handlers: dict[str, Callable[[dict[str, Any]], None]] = field(default_factory=dict)
    boots: bool = True
    styled: bool = True
    mounted: bool = True
    fails: bool = False

    def on(self, event: str, handler: Callable[[dict[str, Any]], None]) -> None:
        self.handlers[event] = handler

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        self.sent.append((method, params))
        if self.fails:
            raise PlaywrightError("Target page, context or browser has been closed")
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "F1"}}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 7}
        expression = params.get("expression", "")
        if method == "Runtime.evaluate" and "((config) =>" in expression:
            if self.boots:
                self.emit({"type": "ready", "styled": self.styled}, context=params["contextId"])
            return {}
        if "__voiceqa.render" in expression:
            return {"result": {"value": self.mounted}}
        if "__voiceqa.hide" in expression:
            return {"result": {"value": True}}
        return {"result": {"value": "x"}}

    def emit(self, message: dict[str, Any], *, context: int = 5, token: str | None = None) -> None:
        payload = {**message, "token": self.owner.companion_token if token is None else token}
        self.handlers["Runtime.bindingCalled"](
            {"name": BINDING, "payload": json.dumps(payload), "executionContextId": context}
        )

    def views(self) -> list[dict[str, Any]]:
        found = []
        for method, params in self.sent:
            expression = params.get("expression", "")
            if method == "Runtime.evaluate" and "__voiceqa.render(" in expression:
                found.append(json.loads(expression.split("render(", 1)[1][:-1]))
        return found


@dataclass(eq=False)
class FakePage:
    name: str = "tab"


@dataclass
class FakeContext:
    pages: list[FakePage] = field(default_factory=lambda: [FakePage()])
    sessions: dict[int, FakeSession] = field(default_factory=dict)
    listeners: list[Callable[[Any], None]] = field(default_factory=list)
    companion_token: str = ""
    cdp_fails: bool = False

    def on(self, event: str, handler: Callable[[Any], None]) -> None:
        self.listeners.append(handler)

    async def new_cdp_session(self, page: FakePage) -> FakeSession:
        if self.cdp_fails:
            raise PlaywrightError("Target closed")
        return self.sessions.setdefault(id(page), FakeSession(self))

    def session(self, page: FakePage | None = None) -> FakeSession:
        return self.sessions[id(page or self.pages[0])]


async def attached(**options: Any) -> tuple[Companion, FakeContext, Page]:
    comp = Companion(**options)
    context = FakeContext(companion_token=comp.token)
    await comp.attach(cast(BrowserContext, context))
    return comp, context, cast(Page, context.pages[0])


async def shown(**options: Any) -> tuple[Companion, FakeSession, Page]:
    comp, context, page = await attached(**options)
    assert await comp.show(page)
    return comp, context.session(), page


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_attach_installs_a_private_world_in_every_tab() -> None:
    comp, context, _ = await attached()
    session = context.session()
    methods = [m for m, _ in session.sent]
    assert methods == [
        "Page.enable",
        "Runtime.enable",
        "Runtime.addBinding",
        "Page.addScriptToEvaluateOnNewDocument",
    ]
    binding, script = session.sent[2][1], session.sent[3][1]
    assert binding == {"name": BINDING, "executionContextName": WORLD}
    assert script["worldName"] == WORLD
    assert comp.token in script["source"]
    assert "((config) =>" in script["source"]
    assert "border: 0.5px solid" in script["source"]  # the stylesheet travels with the script

    await comp.attach(cast(BrowserContext, context))  # the same browser: nothing twice
    assert len(session.sent) == 4
    popup = FakePage("popup")
    context.listeners[0](popup)
    await settle()
    installed = [m for m, _ in context.session(popup).sent]
    assert installed[-1] == "Page.addScriptToEvaluateOnNewDocument"


async def test_a_page_that_loaded_first_gets_the_panel_on_show() -> None:
    comp, session, page = await shown()
    methods = [m for m, _ in session.sent[4:]]
    assert methods[:3] == ["Page.getFrameTree", "Page.createIsolatedWorld", "Runtime.evaluate"]
    assert session.sent[5][1] == {"frameId": "F1", "worldName": WORLD}
    view = session.views()[-1]
    assert view == {
        "state": "driving",
        "plan": [],
        "step": 0,
        "window": False,
        "cursor": None,
        "ask": None,
    }

    sent = len(session.sent)
    assert await comp.show(page)  # already there: only drawn again
    assert [m for m, _ in session.sent[sent:]] == ["Runtime.evaluate"]


async def test_a_panel_removed_by_the_page_is_added_again() -> None:
    comp, session, page = await shown()
    session.mounted = False
    assert not await comp.show(page)


@pytest.mark.parametrize(
    "broken",
    [
        {"boots": False},  # the script never said ready
        {"styled": False},  # the stylesheet did not apply
        {"fails": True},
    ],
)
async def test_show_says_plainly_when_the_panel_cannot_appear(
    broken: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(companion_module, "READY_SECONDS", 0.05)
    comp, context, page = await attached()
    for key, value in broken.items():
        setattr(context.session(), key, value)
    assert not await comp.show(page)


async def test_no_cdp_means_no_companion() -> None:
    comp = Companion()
    context = FakeContext(cdp_fails=True)
    await comp.attach(cast(BrowserContext, context))
    assert not await comp.show(cast(Page, context.pages[0]))
    async with comp.hidden(cast(Page, context.pages[0])):
        pass
    with pytest.raises(RuntimeError, match="not on this page"):
        await comp.evaluate(cast(Page, context.pages[0]), "1")


async def test_messages_without_the_token_are_ignored() -> None:
    comp, session, _ = await shown()
    session.emit({"type": "stop", "how": "button"}, token="guessed")
    session.emit({"type": "takeover", "how": "click"}, token="")
    session.handlers["Runtime.bindingCalled"]({"name": "other", "payload": "{}"})
    session.handlers["Runtime.bindingCalled"]({"name": BINDING, "payload": "not json"})
    session.handlers["Runtime.bindingCalled"]({"name": BINDING, "payload": "[1]"})
    assert comp.state == "driving"


async def test_a_takeover_pauses_until_resumed() -> None:
    comp, session, _ = await shown()
    session.emit({"type": "takeover", "how": "scroll"})
    assert comp.status() == {
        "paused": True,
        "user_took_over": True,
        "reason": "you scrolled in the test browser",
    }
    refusal = comp.refusal()
    assert refusal is not None
    assert refusal.startswith("paused: you scrolled in the test browser.")
    session.emit({"type": "takeover", "how": "key"})  # already paused: the first reason stays
    assert comp.reason == "you scrolled in the test browser"
    await settle()
    assert session.views()[-1]["state"] == "paused"

    await comp.resume()
    assert (comp.state, comp.status(), comp.refusal()) == ("driving", {}, None)
    assert session.views()[-1]["state"] == "driving"


@pytest.mark.parametrize(
    ("how", "reason"),
    [
        ("button", "you pressed Stop in the test browser"),
        ("escape", "you pressed Escape twice in the test browser"),
        ("end", "you ended the run in the test browser"),
    ],
)
async def test_stop_ends_the_run_until_a_new_plan(how: str, reason: str) -> None:
    comp, session, _ = await shown()
    session.emit({"type": "takeover", "how": "click"})
    session.emit({"type": "stop", "how": how})
    assert comp.status() == {"stopped": True, "reason": reason}
    assert "Start a new one with run_plan" in (comp.refusal() or "")
    await comp.resume()
    assert comp.state == "stopped"
    await comp.set_plan(["Open the shop", "Buy a pen"])
    assert (comp.state, comp.status()) == ("driving", {})


async def test_the_plan_and_the_current_step() -> None:
    comp, session, _ = await shown()
    await comp.set_plan(["  Open   the shop ", "x" * 300, *[f"s{i}" for i in range(30)]])
    assert comp.plan[0] == "Open the shop"
    assert len(comp.plan[1]) == companion_module.MAX_STEP_CHARS
    assert len(comp.plan) == companion_module.MAX_STEPS
    await comp.set_step(3)
    assert session.views()[-1]["step"] == 2
    for bad in (0, 21):
        with pytest.raises(ValueError, match="step must be from 1 to 20"):
            await comp.set_step(bad)


async def answering(comp: Companion, session: FakeSession, reply: Callable[[str], None]) -> str:
    asking = asyncio.ensure_future(comp.confirm('Click "Delete"?'))
    await settle()
    view = session.views()[-1]
    assert (view["state"], view["ask"]["words"]) == ("waiting", 'Click "Delete"?')
    reply(view["ask"]["id"])
    answer = await asking
    assert comp.state != "waiting"
    return answer


async def test_only_the_right_answer_to_the_right_question_allows() -> None:
    comp, session, _ = await shown(confirm_seconds=5)

    def allow_wrong_then_right(ask_id: str) -> None:
        session.emit({"type": "answer", "id": "0000", "allow": True})
        session.emit({"type": "answer", "id": ask_id, "allow": True}, token="forged")
        assert comp.state == "waiting"
        session.emit({"type": "answer", "id": ask_id, "allow": True})

    assert await answering(comp, session, allow_wrong_then_right) == "allow"
    assert session.views()[-1] == {
        "state": "driving",
        "plan": [],
        "step": 0,
        "window": False,
        "cursor": None,
        "ask": None,
    }


@pytest.mark.parametrize(
    ("message", "answer", "state"),
    [
        ({"type": "answer", "allow": False, "how": "dont"}, "dont", "driving"),
        ({"type": "answer", "allow": False, "how": "escape"}, "escape", "driving"),
        ({"type": "takeover", "how": "click"}, "takeover", "paused"),
        ({"type": "stop", "how": "button"}, "stop", "stopped"),
    ],
)
async def test_everything_but_allow_once_is_a_no(
    message: dict[str, Any], answer: str, state: str
) -> None:
    comp, session, _ = await shown(confirm_seconds=5)

    def reply(ask_id: str) -> None:
        session.emit({**message, "id": ask_id})

    assert await answering(comp, session, reply) == answer
    assert comp.state == state


async def test_no_answer_means_no() -> None:
    comp, session, _ = await shown(confirm_seconds=0.05)
    assert await comp.confirm("Click?") == "timeout"
    assert session.views()[-2]["ask"]["seconds"] == 1  # shown in whole seconds
    assert comp.state == "driving"


async def test_action_windows_and_hiding_reach_the_page() -> None:
    comp, session, page = await shown()
    async with comp.acting(page):
        assert session.views()[-1]["window"] is True
    assert session.views()[-1]["window"] is False

    async with comp.hidden(page):
        pass
    hides = [
        p["expression"] for m, p in session.sent if "__voiceqa.hide" in p.get("expression", "")
    ]
    assert hides == ["globalThis.__voiceqa.hide(true)", "globalThis.__voiceqa.hide(false)"]
    assert await comp.evaluate(page, "document.title") == "x"


async def test_a_gone_document_is_forgotten_and_found_again() -> None:
    comp, session, page = await shown()
    session.fails = True
    assert not await comp.show(page)
    session.fails = False
    assert await comp.show(page)  # injected afresh


async def test_detach_takes_the_panel_out_of_every_tab() -> None:
    comp, session, page = await shown()
    await comp.detach()
    assert session.sent[-1][1]["expression"] == "globalThis.__voiceqa.hide(true)"
    assert not await comp.show(page)  # detached: nothing is installed any more


async def test_a_new_document_reports_ready_and_is_drawn() -> None:
    _, session, _ = await shown()
    session.emit({"type": "ready", "styled": True}, context=11)
    await settle()
    assert session.sent[-1][1]["contextId"] == 11
