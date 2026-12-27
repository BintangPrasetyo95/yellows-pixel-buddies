"""Takeover speed work: stage timing, connection reuse, settle wait. Every executor test uses fake_os_interop: no real input or screen reads."""
from __future__ import annotations

import logging
import threading
import types

import pytest
import requests
from PIL import Image

import action_planner
import os_interop
from pink.takeover import settle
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


# ---------------------------------------------------------------------------
# Settle wait
# ---------------------------------------------------------------------------
A, B, C = (Image.new("RGB", (64, 64), color) for color in ("black", "white", "gray"))


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _settle_run(frames, max_wait_s, stable_for_s, baseline=A, grab_cost=0.0):
    """Feed `frames` (the last one repeats) to wait_for_settle; return (result, elapsed seconds)."""
    clock, pending = FakeClock(), list(frames)

    def grab():
        clock.now += grab_cost
        return pending.pop(0) if len(pending) > 1 else pending[0]

    result = settle.wait_for_settle(grab, baseline, max_wait_s, stable_for_s, lambda a, b: a is not b,
                                    lambda: None, clock.sleep, clock)
    return result, clock.now


def test_settles_early_after_change():
    result, elapsed = _settle_run([B], 1.0, 0.2)
    assert result is True and elapsed <= 0.4


@pytest.mark.parametrize("frames,baseline", [
    ([A], A),               # unchanged screen
    ([B, C] * 10, A),       # constant motion
    ([B, A], A),            # went back to the baseline and stayed
    ([None], A),            # failed grab
    ([B], None),            # nothing to compare with
], ids=["unchanged", "motion", "back_to_baseline", "failed_grab", "no_baseline"])
def test_waits_full_time(frames, baseline):
    result, elapsed = _settle_run(frames, 0.65, 0.2, baseline=baseline)
    assert result is False and elapsed == pytest.approx(0.65)


def test_blank_frame_is_not_settled():
    result, elapsed = _settle_run([B, B, C], 1.0, 0.4)
    assert result is True and elapsed == pytest.approx(0.7)   # C first seen at 0.3, then 0.4 s of it


def test_failed_grab_restarts_the_stable_period():
    result, elapsed = _settle_run([B, B, None, B], 1.0, 0.2)
    assert result is True and elapsed == pytest.approx(0.6)


def test_slow_grabs_never_exceed_the_limit():
    result, elapsed = _settle_run([A], 0.65, 0.2, grab_cost=0.3)
    assert result is False and elapsed <= 0.65 + 0.3


def test_noop_sleep_is_bounded_by_the_poll_limit():
    polls = []
    result = settle.wait_for_settle(lambda: A, A, 0.65, 0.2, lambda a, b: a is not b,
                                    lambda: None, polls.append, lambda: 0.0)
    assert result is False and len(polls) == 7


def _executor_settle(monkeypatch, fake, step, frames, offset=(0, 0), executor=None):
    """Run _settle on a fake clock; return (seconds waited, bboxes grabbed)."""
    clock, bboxes = FakeClock(), []

    def grab(bbox):
        bboxes.append(bbox)
        return frames

    monkeypatch.setattr(action_planner, "_grab_settle_frame", grab)
    monkeypatch.setattr(action_planner, "time", types.SimpleNamespace(sleep=clock.sleep, monotonic=clock))
    obs = action_planner.Observation(b64="", image=A, size=A.size, offset=offset, fg_hwnd=None, fg_desc="",
                                     captured_at=0.0)
    (executor or action_planner.DesktopActionExecutor(api_key="test"))._settle(step, obs)
    return clock.now, bboxes


@pytest.mark.parametrize("action,wait_s,expected", [
    ("click", 0.65, 0.3),      # normal step: change seen at 0.1, stable 0.2 s
    ("click", 1.0, 0.5),       # slow step: stable 0.4 s
    ("wait", 1.0, 1.0),        # an explicit wait is never cut short
    ("wait", 0.0, 0.35),       # today's lower clamp
    ("wait", 9.0, 3.0),        # today's upper clamp
])
def test_executor_settle_wait_length(monkeypatch, fake_os_interop, action, wait_s, expected):
    elapsed, _ = _executor_settle(monkeypatch, fake_os_interop, ActionStep(action_type=action, wait_s=wait_s), B)
    assert elapsed == pytest.approx(expected)


def test_executor_settle_grabs_the_observed_monitor(monkeypatch, fake_os_interop):
    _, bboxes = _executor_settle(monkeypatch, fake_os_interop, ActionStep(action_type="click"), B, offset=(-1920, 40))
    assert set(bboxes) == {(-1920, 40, -1856, 104)}


def test_executor_settle_honors_abort_flag(monkeypatch, fake_os_interop):
    executor = action_planner.DesktopActionExecutor(api_key="test")
    executor._is_aborted = True
    with pytest.raises(os_interop.EmergencyAbortError):
        _executor_settle(monkeypatch, fake_os_interop, ActionStep(action_type="click"), B, executor=executor)


def test_abort_during_settle_stops_the_plan(monkeypatch, fake_os_interop, no_sleep):
    grabs = []

    def grab(_bbox):
        grabs.append(len(fake_os_interop.calls))
        fake_os_interop.panic = True

    monkeypatch.setattr(action_planner, "_grab_settle_frame", grab)
    steps = [ActionStep(action_type="press_key", key="tab"), ActionStep(action_type="press_key", key="tab")]
    plan, _ = _run_plan(monkeypatch, steps)
    assert plan.outcome_state == "aborted"
    assert len(grabs) == 1   # the wait itself stopped, not just the next turn
    assert fake_os_interop.names().count("press_key") == 1 and len(fake_os_interop.calls) == grabs[0]


def test_settle_grab_returns_the_raw_monitor_image(monkeypatch):
    calls, before = [], action_planner._LAST_RAW_SCREENSHOT
    monkeypatch.setattr(action_planner.ImageGrab, "grab", lambda **kw: calls.append(kw) or B)
    assert action_planner._grab_settle_frame((0, 0, 64, 64)) is B
    assert calls == [{"bbox": (0, 0, 64, 64), "all_screens": True}]
    assert action_planner._LAST_RAW_SCREENSHOT is before


def test_settle_grab_failure_returns_none(monkeypatch):
    def fail(**_kw):
        raise OSError("no display")

    monkeypatch.setattr(action_planner.ImageGrab, "grab", fail)
    assert action_planner._grab_settle_frame((0, 0, 64, 64)) is None
