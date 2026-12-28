"""PUBLIC_DEMO=true: separate data per visitor, recorded answers only, one heavy run at a time, and a cleanup
that never touches a visitor whose run is active or waiting. Tools and pytest runs are real; no network."""

import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from backend.api.replay import ReplayLLM
from backend.core.config import PROJECT_ROOT
from tests.api.conftest import Clock
from tests.stage2.conftest import make_settings
from tests.stage4 import fakes as bug
from tests.ui.scenarios import DEC_13
from ui.client_base import PLEASE_WAIT, REPLAY_ONLY_PUBLIC, ClientError, turn_problem
from ui.demo import DemoVisitors


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def start_server(tmp_path: Path, embedder, reranker, clock: Clock) -> Callable[..., DemoVisitors]:
    """start_server() -> the demo's shared object, with a (fake) Groq key in the server's settings.
    Call it again on the same folder to 'restart' the server."""
    def start(**options: float) -> DemoVisitors:
        settings = make_settings(tmp_path / "server", github_pr_enabled=True)
        assert settings.has_groq_key
        return DemoVisitors(settings, embedder, reranker, clock, tmp_path / "visitors",
                            **{"wait_step_s": 0.02, **options})
    return start


@pytest.fixture
def demo(start_server: Callable[..., DemoVisitors]) -> DemoVisitors:
    return start_server()


def hold_run(demo: DemoVisitors, visitor_id: str) -> tuple[threading.Thread, threading.Event]:
    """Another visitor's run, active in its own thread until the returned event is set."""
    started, finish = threading.Event(), threading.Event()

    def run() -> None:
        with demo.one_run(visitor_id):
            started.set()
            finish.wait(30)

    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(10)
    return thread, finish


# ------------------------------------------------------------------ separate data
def test_a_visitor_never_sees_another_visitors_sessions_in_any_role(demo):
    alice, bob = demo.open(), demo.open()
    ops = demo.client(alice, "ops_user")
    session_id = ops.create_session("alice's session", DEC_13)["id"]
    assert ops.send(session_id, bug.S1_REQUEST)["result"]["fsm_state"] == "AWAITING_APPROVAL"

    for username in ("ops_user", "pm_stakeholder", "engineer", "admin"):      # admin sees all sessions...
        other = demo.client(bob, username)
        assert other.list_sessions() == []                                    # ...but only of his own demo
        for read in (other.session, other.evidence, other.patches, other.prd):
            with pytest.raises(ClientError) as denied:
                read(session_id)
            assert denied.value.code == "not_found"
    assert not (demo.visitors_dir / bob.id / "workspaces").exists()           # no files of alice's run either

    bobs = demo.client(bob, "ops_user").create_session("bob's session", DEC_13)["id"]
    assert [s["title"] for s in demo.client(alice, "admin").list_sessions()] == ["alice's session"]
    assert [s["id"] for s in demo.client(bob, "admin").list_sessions()] == [bobs]


# ------------------------------------------------------------------ replay only
def test_the_public_demo_is_replay_only_even_if_the_server_has_a_groq_key(demo):
    visitor = demo.open()
    client = demo.client(visitor, "ops_user")
    assert client.info() == {"ui_mode": "direct", "llm_mode": "replay", "model": None, "public_demo": True}
    assert isinstance(client.services.llm, ReplayLLM)
    assert not client.services.settings.has_groq_key and not client.services.settings.github_pr_enabled
    assert visitor.backend.services(offline=False).llm is None      # live is impossible, not just hidden

    session_id = client.create_session("free text", DEC_13)["id"]
    turn = client.send(session_id, "Please make the dashboard background purple.")
    assert turn["llm_mode"] == "replay" and turn_problem(turn, public_demo=True) == REPLAY_ONLY_PUBLIC


# ------------------------------------------------------------------ one heavy run at a time
def test_a_second_visitor_waits_sees_please_wait_and_then_runs(demo):
    alice, bob = demo.open(), demo.open()
    client = demo.client(bob, "ops_user")
    session_id = client.create_session("bob", DEC_13)["id"]
    thread, finish = hold_run(demo, alice.id)
    seen: list[str] = []

    def progress(line: str) -> None:
        seen.append(line)
        if seen.count(PLEASE_WAIT) == 3:                       # still waiting after 3 looks: nothing sent yet
            assert client.session(session_id)["messages"] == []
            finish.set()

    turn = client.send(session_id, bug.S3_REQUEST, progress)
    thread.join(10)
    assert seen[:3] == [PLEASE_WAIT] * 3 and turn["status"] == "done"


def test_waiting_too_long_sends_nothing_and_says_please_wait(start_server):
    demo = start_server(max_wait_s=0.06)
    alice, bob = demo.open(), demo.open()
    client = demo.client(bob, "ops_user")
    session_id = client.create_session("bob", DEC_13)["id"]
    thread, finish = hold_run(demo, alice.id)
    with pytest.raises(ClientError) as busy:
        client.send(session_id, bug.S3_REQUEST)
    finish.set()
    thread.join(10)
    assert busy.value.code == "busy" and busy.value.message.startswith("Please wait")
    assert client.session(session_id)["messages"] == []
    assert client.send(session_id, bug.S3_REQUEST)["status"] == "done"        # the slot is free again


# ------------------------------------------------------------------ cleanup
def test_cleanup_deletes_only_visitors_idle_for_more_than_two_hours(demo, clock):
    idle, recent = demo.open(), demo.open()
    session_id = demo.client(idle, "ops_user").create_session("old", DEC_13)["id"]
    demo.client(idle, "ops_user").send(session_id, bug.S3_REQUEST)     # a workspace with read-only git files
    clock.advance(119)
    assert demo.touch(recent.id) and demo.cleanup() == []
    clock.advance(2)
    assert demo.cleanup() == [idle.id]
    assert not (demo.visitors_dir / idle.id).exists() and demo.touch(recent.id)

    assert not demo.touch(idle.id)                                     # the app then opens a fresh visitor
    with pytest.raises(ClientError) as expired:
        demo.client(idle, "ops_user").send(session_id, "hello")
    assert expired.value.code == "demo_expired" and not (demo.visitors_dir / idle.id).exists()


def test_cleanup_never_deletes_a_visitor_whose_run_is_active_or_waiting(demo, clock):
    active, waiting = demo.open(), demo.open()
    thread, finish = hold_run(demo, active.id)
    is_waiting = threading.Event()

    def wait_for_slot() -> None:
        with demo.one_run(waiting.id, progress=lambda _line: is_waiting.set()):
            pass

    second = threading.Thread(target=wait_for_slot)
    second.start()
    assert is_waiting.wait(10)

    clock.advance(24 * 60)                                             # far past the idle limit
    assert demo.cleanup() == []
    assert all((demo.visitors_dir / v.id / "demo.db").exists() for v in (active, waiting))

    finish.set()
    thread.join(10)
    second.join(10)
    assert demo.cleanup() == []                                        # finishing a run counts as activity
    clock.advance(121)
    assert sorted(demo.cleanup()) == sorted([active.id, waiting.id])   # idle again: now they may go


def test_a_restarted_server_cleans_up_old_folders_but_keeps_recent_ones(start_server, clock):
    old = start_server().open()
    clock.advance(121)
    recent = start_server().open()                                     # opening a visitor runs the cleanup
    folders = {p.name for p in start_server().visitors_dir.iterdir()}
    assert folders == {recent.id} and old.id not in folders


# ------------------------------------------------------------------ the real screens, two browser sessions
SCRIPT = """
import json, sys
from pathlib import Path
from streamlit.testing.v1 import AppTest
import backend.agents.workspace                      # keeps using the real sandbox_app/
import backend.core.config as config
config.PROJECT_ROOT = Path(sys.argv[1])              # the app's runtime/demo/ goes to a temporary folder

def look(app):
    return {"exceptions": [str(e.value) for e in app.exception], "errors": [e.value for e in app.error],
            "warnings": [w.value for w in app.warning], "toggles": [t.label for t in app.toggle],
            "selects": {s.label: s.options for s in app.selectbox}, "info": [i.value for i in app.info],
            "metrics": {m.label: m.value for m in app.metric}}

first, second = (AppTest.from_file("ui/app.py", default_timeout=120).run() for _ in range(2))
start = look(first)
next(b for b in first.button if b.label == "1 Dashboard total").click().run()
print(json.dumps({"start": start, "first": look(first), "second": look(second.run())}))
"""


def test_the_app_shows_the_banner_hides_live_and_separates_two_browser_sessions(tmp_path):
    env = {**os.environ, "PUBLIC_DEMO": "true", "GROQ_API_KEY": "fake-key-not-real", "PYTHONIOENCODING": "utf-8",
           "UI_MODE": "api"}                          # PUBLIC_DEMO wins over UI_MODE
    run = subprocess.run([sys.executable, "-c", SCRIPT, str(tmp_path)], cwd=PROJECT_ROOT, env=env,
                         capture_output=True, text=True, encoding="utf-8", timeout=240)
    assert run.returncode == 0, run.stderr[-2000:]
    report = json.loads(run.stdout.strip().splitlines()[-1])

    for page in report.values():
        assert page["exceptions"] == [] and page["errors"] == []
        assert page["warnings"][0].startswith("**PUBLIC DEMO MODE IS ON.**") and "recorded" in page["warnings"][0]
        assert page["toggles"] == [] and "Groq model" not in page["selects"]        # no live option, no model
        assert any("OFFLINE replay" in text for text in page["info"])
    assert report["first"]["metrics"]["FSM state"] == "AWAITING_APPROVAL"           # the scenario really ran
    assert len(report["first"]["selects"]["Session"]) == 2
    assert report["second"]["selects"]["Session"] == ["(new session)"]              # nothing of the first visitor
    assert "fake-key-not-real" not in run.stdout + run.stderr
