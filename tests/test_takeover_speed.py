"""Takeover speed work: stage timing, connection reuse. Every executor test uses fake_os_interop: no real input or screen reads."""
from __future__ import annotations

import logging
import threading

import pytest
import requests
from PIL import Image

import action_planner
import os_interop
from pink.takeover.timing import StageTimer

ActionStep = action_planner.ActionStep


def _run_plan(monkeypatch, steps, on_confirm=None, request="reply to Mom saying on my way", img=None,
              decide_hook=None, target_app="Desktop"):
    image = img or Image.new("RGB", (64, 64), "white")

    def fake_capture(*_a, **_k):
        action_planner._LAST_RAW_SCREENSHOT = image
        return "ZmFrZQ==", image.width, image.height, (0, 0)

    scripted = iter(steps)

    def fake_decide(*_a, **_k):
        step = next(scripted, ActionStep(action_type="fail", target="script exhausted"))
        if decide_hook:
            decide_hook(step)
        return step

    monkeypatch.setattr(action_planner, "capture_screen_region", fake_capture)
    monkeypatch.setattr(action_planner, "ground_ui_element", lambda *a, **k: None)
    monkeypatch.setattr(action_planner.DesktopActionExecutor, "_decide_next_step", fake_decide)
    plan = action_planner.create_desktop_plan(intent=request, target_app=target_app, user_request=request)
    executor = action_planner.DesktopActionExecutor(api_key="test")
    executor.execute_plan(plan, on_confirm_action=on_confirm)
    return plan, executor


def _timing_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Takeover timing:")]


@pytest.fixture
def timing_log(caplog):
    caplog.set_level(logging.INFO, logger=action_planner.log.name)
    return caplog


def test_stage_timer_sums_and_sorts():
    now = iter([0.0, 1.0, 1.5, 2.0, 5.0, 6.0])   # init, enter/exit, enter/exit, summary
    t = StageTimer(clock=lambda: next(now))
    with t.stage("act"):
        pass
    with t.stage("decide"):
        pass
    assert t.totals == {"act": 0.5, "decide": 3.0}
    assert t.summary() == "total=6000ms decide=3000ms/1 act=500ms/1"


def test_stage_timer_counts_a_stage_that_raises():
    t = StageTimer()
    with pytest.raises(ValueError):
        with t.stage("act"):
            raise ValueError
    assert t.counts == {"act": 1}


def test_stage_timer_leaves_nested_time_out_of_the_outer_stage():
    #           init, act in, confirm in/out, confirm in/out (raises), act out, settle in/out
    now = iter([0.0, 1.0, 2.0, 5.0, 6.0, 8.0, 10.0, 10.0, 11.0])
    t = StageTimer(clock=lambda: next(now))
    with pytest.raises(ValueError):
        with t.stage("act"):
            with t.stage("confirm"):
                pass
            with t.stage("confirm"):
                raise ValueError
    with t.stage("settle"):
        pass
    assert t.totals == {"act": 4.0, "confirm": 5.0, "settle": 1.0}
    assert t.counts == {"act": 1, "confirm": 2, "settle": 1}


def test_plan_logs_one_private_timing_line(monkeypatch, fake_os_interop, no_sleep, timing_log):
    steps = [ActionStep(action_type="type_text", target="notes", text="secret words", press_enter=True),
             ActionStep(action_type="done", target="secret words sent")]
    plan, _ = _run_plan(monkeypatch, steps, on_confirm=lambda *a: True, request="type secret words in notes")
    assert plan.success
    lines = _timing_lines(timing_log)
    assert len(lines) == 1
    for stage in ("observe", "decide", "check", "act", "confirm", "settle"):
        assert f" {stage}=" in lines[0]
    assert lines[0].endswith("turns=2 outcome=success")
    assert "secret" not in lines[0] and "notes" not in lines[0]


def test_post_click_reconfirm_is_timed_as_confirm(monkeypatch, fake_os_interop, no_sleep):
    shell = os_interop.WindowInfo(hwnd=7, title="Command Prompt", process_id=5007, process_name="cmd.exe",
                                  bounds=(0, 0, 800, 600), is_minimized=False, is_cloaked=False)

    def click(*_a, **_k):
        fake_os_interop.foreground = shell   # only the window focused by the click makes the typing sensitive

    fake_os_interop.click_mouse = click
    step = ActionStep(action_type="click_and_type", target="Message box", text="hi", coordinates=(10, 10))
    _, executor = _run_plan(monkeypatch, [step], on_confirm=lambda *a: True)
    assert executor.timer.counts["confirm"] == 1


def test_skipped_turns_count_and_a_failed_plan_logs_once(monkeypatch, fake_os_interop, no_sleep, timing_log):
    # "done" before the required text is typed is rejected (a skipped turn), then the model gives up
    steps = [ActionStep(action_type="done"), ActionStep(action_type="fail", target="nope")]
    _run_plan(monkeypatch, steps)
    lines = _timing_lines(timing_log)
    assert len(lines) == 1 and lines[0].endswith("turns=2 outcome=failed")


def test_aborted_plan_logs_once(monkeypatch, fake_os_interop, no_sleep, timing_log):
    _run_plan(monkeypatch, [ActionStep(action_type="press_key", key="tab")],
              decide_hook=lambda _step: setattr(fake_os_interop, "panic", True))
    lines = _timing_lines(timing_log)
    assert len(lines) == 1 and lines[0].endswith("turns=1 outcome=aborted")


def test_simple_open_early_finish_logs_once(monkeypatch, fake_os_interop, no_sleep, timing_log):
    plan, _ = _run_plan(monkeypatch, [], request="open notepad", target_app="notepad")
    assert plan.success
    lines = _timing_lines(timing_log)
    assert len(lines) == 1 and " turns=0 " in lines[0]


def test_target_lookup_is_timed_as_ground(monkeypatch, fake_os_interop, no_sleep):
    box = action_planner.GroundedBox(0, 0, 10, 10, "OK", 1.0, pixel_x=30, pixel_y=40, pixel_width=4, pixel_height=4)
    monkeypatch.setattr(action_planner, "ground_ui_element", lambda **_k: box)
    executor = action_planner.DesktopActionExecutor(api_key="test")

    step = ActionStep(action_type="click", target="OK button")
    out = executor._execute_step(step, "ZmFrZQ==", (64, 64), (0, 0))
    assert out == "Clicked 'OK button' at (30, 40)"
    assert step.coordinates == (30, 40) and step.grounded_box is box
    assert executor.timer.counts == {"ground": 1}

    # a step that already has coordinates makes no lookup call
    executor._execute_step(ActionStep(action_type="click", target="OK button", coordinates=(1, 2)),
                           "ZmFrZQ==", (64, 64), (0, 0))
    assert executor.timer.counts == {"ground": 1}


def _gemini_ok():
    class Reply:
        status_code = 200

        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": '{"action": "wait"}'}]}}]}

    return Reply()


def test_http_post_reuses_one_session_per_thread(monkeypatch):
    sessions = []

    class FakeSession:
        def __init__(self):
            self.calls = []
            sessions.append(self)

        def post(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return url

    monkeypatch.setattr(action_planner.requests, "Session", FakeSession)
    monkeypatch.setattr(action_planner, "_http_local", threading.local())   # forget sessions cached earlier

    assert action_planner._http_post("a", headers={"x": "1"}) == "a"
    action_planner._http_post("b")
    assert len(sessions) == 1
    assert sessions[0].calls == [("a", {"headers": {"x": "1"}}), ("b", {})]

    worker = threading.Thread(target=action_planner._http_post, args=("c",))
    worker.start()
    worker.join()
    assert len(sessions) == 2 and sessions[1].calls == [("c", {})]


def _call_with_failures(monkeypatch, *errors):
    """Run one Gemini call whose first requests raise `errors`; return (result, URLs tried)."""
    pending, urls = list(errors), []

    def post(url, **_kwargs):
        urls.append(url)
        if pending:
            raise pending.pop(0)
        return _gemini_ok()

    monkeypatch.setattr(action_planner, "_http_post", post)
    return action_planner._call_gemini_json("s", "u", None, "k"), urls


def test_dropped_connection_retries_same_model_once(monkeypatch):
    out, urls = _call_with_failures(monkeypatch, requests.exceptions.ConnectionError())
    assert out == {"action": "wait"}
    assert len(urls) == 2 and urls[0] == urls[1]


def test_second_dropped_connection_moves_to_next_model(monkeypatch):
    out, urls = _call_with_failures(monkeypatch, *[requests.exceptions.ConnectionError() for _ in range(2)])
    assert out == {"action": "wait"}
    assert len(urls) == 3 and urls[0] == urls[1] != urls[2]


def test_only_one_same_model_retry_per_call(monkeypatch):
    _, urls = _call_with_failures(monkeypatch, *[requests.exceptions.ConnectionError() for _ in range(3)])
    assert len(urls) == 4 and urls[0] == urls[1] and len(set(urls[1:])) == 3


@pytest.mark.parametrize("error", [requests.exceptions.ReadTimeout, requests.exceptions.ConnectTimeout])
def test_timeouts_are_not_retried_on_the_same_model(monkeypatch, error):
    out, urls = _call_with_failures(monkeypatch, error())
    assert out == {"action": "wait"}
    assert len(urls) == 2 and urls[0] != urls[1]
