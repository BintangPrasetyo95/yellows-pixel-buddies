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


def _assert_full_wait(frames, baseline=A):
    result, elapsed = _settle_run(frames, 0.65, 0.2, baseline=baseline)
    assert result is False and elapsed == pytest.approx(0.65)


def test_unchanged_screen_waits_full_time():
    _assert_full_wait([A])


def test_constant_motion_waits_full_time():
    _assert_full_wait([B, C] * 10)


def test_return_to_baseline_waits_full_time():
    _assert_full_wait([B, A])


def test_failed_grab_waits_full_time():
    _assert_full_wait([None])


def test_no_baseline_waits_full_time():
    _assert_full_wait([B], baseline=None)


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


def _executor_settle(monkeypatch, step, frame, offset=(0, 0), executor=None):
    """Run _settle on a fake clock; return (seconds waited, bboxes grabbed)."""
    clock, bboxes = FakeClock(), []

    def grab(bbox):
        bboxes.append(bbox)
        return frame

    monkeypatch.setattr(action_planner, "_grab_settle_frame", grab)
    monkeypatch.setattr(action_planner, "time", types.SimpleNamespace(sleep=clock.sleep, monotonic=clock))
    obs = action_planner.Observation(b64="", image=A, size=A.size, offset=offset, fg_hwnd=None, fg_desc="",
                                     captured_at=0.0)
    (executor or action_planner.DesktopActionExecutor(api_key="test"))._settle(step, obs, A)
    return clock.now, bboxes


@pytest.mark.parametrize("action,wait_s,expected", [
    ("click", 0.65, 0.3),      # normal step: change seen at 0.1, stable 0.2 s
    ("click", 1.0, 0.5),       # slow step: stable 0.4 s
])
def test_executor_settle_wait_length(monkeypatch, fake_os_interop, action, wait_s, expected):
    elapsed, _ = _executor_settle(monkeypatch, ActionStep(action_type=action, wait_s=wait_s), B)
    assert elapsed == pytest.approx(expected)


@pytest.mark.parametrize("wait_s,expected", [(0.0, 0.35), (9.0, 3.0)], ids=["lower", "upper"])
def test_executor_settle_clamps_the_wait(monkeypatch, fake_os_interop, wait_s, expected):
    elapsed, _ = _executor_settle(monkeypatch, ActionStep(action_type="click", wait_s=wait_s), A)   # never changes
    assert elapsed == pytest.approx(expected)


def test_executor_settle_grabs_the_observed_monitor(monkeypatch, fake_os_interop):
    _, bboxes = _executor_settle(monkeypatch, ActionStep(action_type="click"), B, offset=(-1920, 40))
    assert set(bboxes) == {(-1920, 40, -1856, 104)}


def test_executor_settle_honors_abort_flag(monkeypatch, fake_os_interop):
    executor = action_planner.DesktopActionExecutor(api_key="test")
    executor._is_aborted = True
    with pytest.raises(os_interop.EmergencyAbortError):
        _executor_settle(monkeypatch, ActionStep(action_type="click"), B, executor=executor)


def test_abort_during_settle_stops_the_plan(monkeypatch, fake_os_interop, no_sleep):
    grabs = []

    def grab(_bbox):
        grabs.append(len(fake_os_interop.calls))
        if len(grabs) > 1:   # the first grab is the baseline; panic once the wait is running
            fake_os_interop.panic = True

    monkeypatch.setattr(action_planner, "_grab_settle_frame", grab)
    steps = [ActionStep(action_type="press_key", key="tab"), ActionStep(action_type="press_key", key="tab")]
    plan, _ = _run_plan(monkeypatch, steps)
    assert plan.outcome_state == "aborted"
    assert len(grabs) == 2   # the wait itself stopped, not just the next turn
    assert fake_os_interop.names().count("press_key") == 1 and len(fake_os_interop.calls) == grabs[1]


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


def _run_settle_plan(monkeypatch, fake, step, after_thinking=A, after_input=None, later=None):
    """One step then "done" against a fake screen that shows A when observed.

    The screen becomes `after_thinking` while Gemini decides, `after_input` when the key is pressed, and `later`
    right after the first grab that follows the input. Returns (events, [(settled early, seconds waited)]).
    """
    clock, screen, events, waits = FakeClock(), {"now": A, "pressed": False}, [], []

    def grab(_bbox):
        events.append("grab")
        frame = screen["now"]
        if screen["pressed"] and later is not None:
            screen["now"] = later
        return frame

    def press(*_a, **_k):
        events.append("input")
        screen["pressed"] = True
        screen["now"] = after_input or screen["now"]

    def timed_wait(*args, **kwargs):
        start = clock.now
        result = settle.wait_for_settle(*args, **kwargs)
        waits.append((result, clock.now - start))
        return result

    fake.press_key = press
    monkeypatch.setattr(action_planner, "_grab_settle_frame", grab)
    monkeypatch.setattr(action_planner, "wait_for_settle", timed_wait)
    monkeypatch.setattr(action_planner, "time", types.SimpleNamespace(sleep=clock.sleep, monotonic=clock))
    _run_plan(monkeypatch, [step, ActionStep(action_type="done")], img=A, request="look around",
              decide_hook=lambda s: screen.update(now=after_thinking) if s is step else None)
    return events, waits


def _tab(wait_s, action="press_key"):
    return ActionStep(action_type=action, key="tab", wait_s=wait_s)


def test_change_while_thinking_does_not_end_the_wait(monkeypatch, fake_os_interop):
    _, waits = _run_settle_plan(monkeypatch, fake_os_interop, _tab(0.65), after_thinking=B)
    assert waits == [(False, pytest.approx(0.65))]


def test_change_after_a_normal_step_ends_the_wait_early(monkeypatch, fake_os_interop):
    _, waits = _run_settle_plan(monkeypatch, fake_os_interop, _tab(0.65), after_input=B)
    assert waits == [(True, pytest.approx(0.3))]


def test_slow_step_ignores_what_its_own_input_drew(monkeypatch, fake_os_interop):
    _, waits = _run_settle_plan(monkeypatch, fake_os_interop, _tab(1.0), after_input=B)
    assert waits == [(False, pytest.approx(1.0))]


def test_slow_step_ends_early_once_the_app_reacts(monkeypatch, fake_os_interop):
    _, waits = _run_settle_plan(monkeypatch, fake_os_interop, _tab(1.0), after_input=B, later=C)
    assert waits == [(True, pytest.approx(0.5))]


@pytest.mark.parametrize("wait_s,order,polls", [(0.65, ["grab", "input"], 7), (1.0, ["input", "grab"], 10)],
                         ids=["normal", "slow"])
def test_baseline_is_grabbed_before_a_normal_step_and_after_a_slow_one(monkeypatch, fake_os_interop, wait_s, order,
                                                                       polls):
    events, _ = _run_settle_plan(monkeypatch, fake_os_interop, _tab(wait_s))
    assert events[:2] == order
    assert len(events) == 2 + polls   # the input, exactly one baseline, one grab per poll


def test_explicit_wait_is_never_cut_short_or_grabbed(monkeypatch, fake_os_interop):
    events, waits = _run_settle_plan(monkeypatch, fake_os_interop, _tab(1.0, action="wait"), after_thinking=B)
    assert events == [] and waits == [(False, pytest.approx(1.0))]
