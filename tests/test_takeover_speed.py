"""Takeover speed work: stage timing, connection reuse, settle wait, direct websites. Every executor test uses fake_os_interop: no real input or screen reads."""
from __future__ import annotations

import logging
import threading
import types

import pytest
import requests
from PIL import Image

import action_planner
import os_interop
import takeover_controller
import takeover_gate
from pink.takeover import settle
from pink.takeover.sites import simple_site_url
from pink.takeover.timing import StageTimer

ActionStep = action_planner.ActionStep


def _run_plan(monkeypatch, steps, on_confirm=None, request="reply to Mom saying on my way", img=None,
              decide_hook=None, target_app="Desktop", ground=lambda *a, **k: None, max_steps=None, on_step_start=None,
              on_step_complete=None, direct_url="", histories=None):
    image = img or Image.new("RGB", (64, 64), "white")

    def fake_capture(*_a, **_k):
        action_planner._LAST_RAW_SCREENSHOT = image
        return "ZmFrZQ==", image.width, image.height, (0, 0)

    scripted = iter(steps)

    def fake_decide(*_a, **k):
        if histories is not None:
            histories.append(list(k["history_lines"]))
        step = next(scripted, ActionStep(action_type="fail", target="script exhausted"))
        if decide_hook:
            decide_hook(step)
        return step

    monkeypatch.setattr(action_planner, "capture_screen_region", fake_capture)
    monkeypatch.setattr(action_planner, "ground_ui_element", ground)
    monkeypatch.setattr(action_planner.DesktopActionExecutor, "_decide_next_step", fake_decide)
    plan = action_planner.create_desktop_plan(intent=request, target_app=target_app, user_request=request,
                                              direct_url=direct_url)
    if max_steps:
        plan.max_steps = max_steps
    executor = action_planner.DesktopActionExecutor(api_key="test")
    executor.execute_plan(plan, on_confirm_action=on_confirm, on_step_start=on_step_start,
                          on_step_complete=on_step_complete)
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


def test_final_step_settles_like_a_slow_one(monkeypatch, fake_os_interop):
    step = ActionStep(action_type="click", wait_s=0.65, done_after_this=True)
    elapsed, _ = _executor_settle(monkeypatch, step, B)
    assert elapsed == pytest.approx(0.5)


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
        return A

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


def _run_settle_plan(monkeypatch, fake, step, after_thinking=A, after_input=None, later=None,
                     during_confirm=None, during_ground=None):
    """One step then "done" against a fake screen that shows A when observed.

    The screen becomes `after_thinking` while Gemini decides, `during_confirm` / `during_ground` while the user is asked
    or the target is looked up, `after_input` on the click or key press, and `later` right after the first grab that
    follows that input. Returns (events, [(settled early, seconds waited)], executor).
    """
    clock, screen, events, waits = FakeClock(), {"now": A, "pressed": False}, [], []

    def show(frame):
        screen["now"] = frame or screen["now"]

    def grab(_bbox):
        events.append("grab")
        frame = screen["now"]
        if screen["pressed"]:
            show(later)
        return frame

    def send(name):
        def _input(*_a, **_k):
            events.append(name)
            screen["pressed"] = True
            show(after_input)
        return _input

    def confirm(*_a):
        show(during_confirm)
        return True

    def ground(**_k):
        show(during_ground)
        return action_planner.GroundedBox(0, 0, 10, 10, "OK", 1.0, pixel_x=10, pixel_y=10, pixel_width=4,
                                          pixel_height=4)

    def timed_wait(*args, **kwargs):
        start = clock.now
        result = settle.wait_for_settle(*args, **kwargs)
        waits.append((result, clock.now - start))
        return result

    fake.smooth_move_mouse = lambda *a, **k: events.append("move")
    fake.click_mouse, fake.press_key, fake.type_text = send("click"), send("key"), send("type")
    monkeypatch.setattr(action_planner, "_grab_settle_frame", grab)
    monkeypatch.setattr(action_planner, "wait_for_settle", timed_wait)
    monkeypatch.setattr(action_planner, "time", types.SimpleNamespace(sleep=clock.sleep, monotonic=clock))
    _, executor = _run_plan(monkeypatch, [step, ActionStep(action_type="done")], img=A, request="look around",
                            on_confirm=confirm, ground=ground,
                            decide_hook=lambda s: show(after_thinking) if s is step else None)
    return events, waits, executor


def _click(target="OK button", action="click", coords=(10, 10), **kwargs):
    return ActionStep(action_type=action, target=target, coordinates=coords, wait_s=0.65, **kwargs)


def _tab(wait_s, action="press_key"):
    return ActionStep(action_type=action, key="tab", wait_s=wait_s)


_FULL = [(False, pytest.approx(0.65))]


def test_change_during_confirmation_does_not_count(monkeypatch, fake_os_interop):
    events, waits, executor = _run_settle_plan(monkeypatch, fake_os_interop, _click("Send button"), during_confirm=B)
    assert executor.timer.counts["confirm"] == 1
    assert waits == _FULL


def test_change_during_target_lookup_does_not_count(monkeypatch, fake_os_interop):
    _, waits, executor = _run_settle_plan(monkeypatch, fake_os_interop, _click(coords=None), during_ground=B)
    assert executor.timer.counts["ground"] == 1
    assert waits == _FULL


@pytest.mark.parametrize("action", ["click", "double_click", "right_click"])
def test_click_takes_its_baseline_between_move_and_click(monkeypatch, fake_os_interop, action):
    events, _, _ = _run_settle_plan(monkeypatch, fake_os_interop, _click(action=action))
    assert events[:3] == ["move", "grab", "click"]
    assert len(events) == 3 + 7   # no second baseline, one grab per poll


@pytest.mark.parametrize("step,inputs", [
    (_click("notes", action="click_and_type", text="hi"), ["move", "click", "type"]),
    (_tab(0.65), ["key"]),
    (_tab(1.0), ["key"]),
], ids=["click_and_type", "key", "slow_key"])
def test_other_steps_take_their_baseline_after_the_input(monkeypatch, fake_os_interop, step, inputs):
    events, _, _ = _run_settle_plan(monkeypatch, fake_os_interop, step)
    assert events[:len(inputs) + 1] == inputs + ["grab"]


def test_click_ends_early_once_the_app_reacts(monkeypatch, fake_os_interop):
    _, waits, executor = _run_settle_plan(monkeypatch, fake_os_interop, _click(), after_input=B)
    assert waits == [(True, pytest.approx(0.3))]
    assert executor.timer.counts["baseline"] == 1 and executor.timer.counts["settle"] == 1


@pytest.mark.parametrize("wait_s,full", [(0.65, 0.65), (1.0, 1.0)])
def test_what_a_key_step_drew_itself_does_not_count(monkeypatch, fake_os_interop, wait_s, full):
    _, waits, _ = _run_settle_plan(monkeypatch, fake_os_interop, _tab(wait_s), after_thinking=B, after_input=C)
    assert waits == [(False, pytest.approx(full))]


def test_key_step_ends_early_once_the_app_reacts(monkeypatch, fake_os_interop):
    _, waits, executor = _run_settle_plan(monkeypatch, fake_os_interop, _tab(1.0), after_input=B, later=C)
    assert waits == [(True, pytest.approx(0.5))]
    assert executor.timer.counts["baseline"] == 1 and executor.timer.counts["settle"] == 1


@pytest.mark.parametrize("how", ["esc", "abort_flag"])
@pytest.mark.parametrize("action", ["click", "double_click", "right_click"])
def test_abort_during_the_click_baseline_grab_stops_the_click(monkeypatch, fake_os_interop, no_sleep, how, action):
    real_grab, grabs = action_planner.DesktopActionExecutor._grab_monitor, []

    def grab(self, offset, size):
        grabs.append(1)
        if how == "esc":
            fake_os_interop.panic = True
        else:
            self._is_aborted = True
        return real_grab(offset, size)

    monkeypatch.setattr(action_planner.DesktopActionExecutor, "_grab_monitor", grab)
    plan, _ = _run_plan(monkeypatch, [_click(action=action)], request="look around")
    assert grabs == [1] and "click_mouse" not in fake_os_interop.names()
    assert plan.outcome_state == "aborted" and [s.status for s in plan.steps] == ["aborted"]


def test_failed_click_grab_is_not_retried(monkeypatch, fake_os_interop, no_sleep):
    events = []
    fake_os_interop.click_mouse = lambda *a, **k: events.append("click")
    monkeypatch.setattr(action_planner, "_grab_settle_frame", lambda _bbox: events.append("grab"))
    _run_plan(monkeypatch, [_click()], request="look around")
    assert events == ["grab", "click"]


@pytest.mark.parametrize("step,on_confirm", [
    (_click(coords=None), None),                                       # target not found: failed
    (_click("Send button"), lambda *a: False),                         # canceled
    (ActionStep(action_type="hotkey", target="nothing"), lambda *a: True),   # no keys: skipped
], ids=["failed", "canceled", "skipped"])
def test_step_that_did_not_run_makes_no_grab(monkeypatch, fake_os_interop, no_sleep, step, on_confirm):
    grabs = []
    monkeypatch.setattr(action_planner, "_grab_settle_frame", grabs.append)
    _run_plan(monkeypatch, [step], request="look around", on_confirm=on_confirm)
    assert grabs == []


def test_explicit_wait_is_never_cut_short_or_grabbed(monkeypatch, fake_os_interop):
    events, waits, _ = _run_settle_plan(monkeypatch, fake_os_interop, _tab(1.0, action="wait"), after_thinking=B)
    assert events == [] and waits == [(False, pytest.approx(1.0))]


# ---------------------------------------------------------------------------
# Step limit: skipped turns (nothing attempted) don't count
# ---------------------------------------------------------------------------
GAVE_UP = "The screen kept changing or I kept repeating a step, so I stopped."


def _key(target="tab"):
    return ActionStep(action_type="press_key", key="tab", target=target)


def _early_done():
    return ActionStep(action_type="done")   # rejected while the message in the default request isn't typed


def _script_skips(monkeypatch):
    """Steps targeted "stale" or "blocked" are skipped by the stale-step guard or the step policy."""
    monkeypatch.setattr(action_planner.DesktopActionExecutor, "_stale_step_reason",
                        staticmethod(lambda step, *a: "moved" if step.target == "stale" else ""))
    monkeypatch.setattr(action_planner.StepPolicy, "before_run",
                        lambda self, progress, step, *a, **k: action_planner.PolicyVerdict(
                            "skip" if step.target == "blocked" else "run", note="blocked"))


def test_skipped_turns_do_not_use_the_step_limit(monkeypatch, fake_os_interop, no_sleep):
    plan, _ = _run_plan(monkeypatch, [_early_done(), _key("one"), _key("two")], max_steps=2)
    assert fake_os_interop.names().count("press_key") == 2
    assert [s.target for s in plan.steps] == ["one", "two"]
    assert plan.outcome_state == "unverified" and "maximum steps (2)" in plan.summary_message


def test_skipped_turns_are_capped(monkeypatch, fake_os_interop, no_sleep, timing_log):
    decided = []
    plan, _ = _run_plan(monkeypatch, [_early_done() for _ in range(20)], decide_hook=decided.append)
    assert len(decided) == action_planner.MAX_SKIPPED_TURNS == 5
    assert plan.success is False and plan.outcome_state == "failed"
    assert plan.summary_message == GAVE_UP and len(GAVE_UP) <= 75   # the bubble shows 75 characters
    assert _timing_lines(timing_log)[0].endswith("turns=5 outcome=failed")


def test_every_kind_of_skip_counts_toward_the_cap(monkeypatch, fake_os_interop, no_sleep):
    _script_skips(monkeypatch)
    decided = []
    steps = [_key("one"), _early_done(), _key("stale"), _key("blocked"), _early_done(), _key("stale"), _key("never")]
    plan, _ = _run_plan(monkeypatch, steps, decide_hook=decided.append)
    assert len(decided) == 6
    assert fake_os_interop.names().count("press_key") == 1
    assert plan.success is False and plan.outcome_state == "unverified" and plan.summary_message == GAVE_UP


@pytest.mark.parametrize("action,status", [
    (_key("one"), "completed"),
    (ActionStep(action_type="click", target="missing button"), "failed"),   # never found, but attempted
], ids=["executed", "failed"])
def test_an_attempted_action_resets_the_skip_count(monkeypatch, fake_os_interop, no_sleep, action, status):
    _script_skips(monkeypatch)
    skips = [_key("stale") for _ in range(4)]
    plan, _ = _run_plan(monkeypatch, [*skips, action, *skips, _key("two"), ActionStep(action_type="fail", target="end")])
    assert [s.status for s in plan.steps] == [status, "completed", "failed"]
    assert plan.summary_message == "end"


def test_total_turns_are_bounded(monkeypatch, fake_os_interop, no_sleep, timing_log):
    _script_skips(monkeypatch)
    decided = []
    steps = [_key(target) for _ in range(10) for target in ("stale", "stale", "stale", "go")]   # never 5 skips in a row
    plan, _ = _run_plan(monkeypatch, steps, max_steps=4, decide_hook=decided.append)
    assert len(decided) == 8 and len(plan.steps) == 2
    assert plan.success is False and plan.outcome_state == "unverified" and plan.summary_message == GAVE_UP
    assert _timing_lines(timing_log)[0].endswith("turns=8 outcome=unverified")


def test_step_limit_reached_on_the_last_allowed_turn_is_reported_as_the_step_limit(monkeypatch, fake_os_interop, no_sleep):
    _script_skips(monkeypatch)
    plan, _ = _run_plan(monkeypatch, [_key("stale"), _key("one"), _key("stale"), _key("two")], max_steps=2)
    assert len(plan.steps) == 2 and "maximum steps (2)" in plan.summary_message


def test_failed_actions_still_count(monkeypatch, fake_os_interop, no_sleep):
    decided = []
    lost = [ActionStep(action_type="click", target="missing button") for _ in range(4)]   # never found: failed
    plan, _ = _run_plan(monkeypatch, lost, max_steps=2, decide_hook=decided.append)
    assert len(decided) == 2
    assert [s.status for s in plan.steps] == ["failed", "failed"]


def test_step_callbacks_count_attempted_actions(monkeypatch, fake_os_interop, no_sleep):
    started, completed = [], []
    plan, _ = _run_plan(monkeypatch, [_early_done(), _key(), _early_done(), _key()], max_steps=2,
                        on_step_start=lambda i, _s: started.append(i),
                        on_step_complete=lambda i, _s: completed.append(i))
    assert started == completed == [0, 1]
    assert plan.current_step_index == 1


def test_model_and_recorder_get_the_right_numbers(monkeypatch, fake_os_interop, no_sleep):
    replies = iter([{"action": "done"}, {"action": "press_key", "key": "tab"}, {"action": "press_key", "key": "tab"}])
    prompts, recorded = [], []

    def reply(**kwargs):
        prompts.append(kwargs["user_prompt"])
        return next(replies)

    monkeypatch.setattr(action_planner, "capture_screen_region", lambda *a, **k: ("ZmFrZQ==", 64, 64, (0, 0)))
    monkeypatch.setattr(action_planner, "_call_gemini_json", reply)
    monkeypatch.setattr(action_planner, "_grab_settle_frame", lambda _bbox: None)
    plan = action_planner.create_desktop_plan(intent="reply to Mom saying on my way", target_app="Desktop")
    plan.max_steps = 2
    action_planner.DesktopActionExecutor(
        api_key="test", on_decision=lambda idx, *_a: recorded.append(idx)).execute_plan(plan)

    # the prompt counts attempted actions, so it never goes past the maximum
    assert [p.split("CURRENT STEP: ")[1].split("\n")[0] for p in prompts] == ["1 of 2", "1 of 2", "2 of 2"]
    assert recorded == [0, 1, 2]   # one per turn: the replay recorder names screenshots after it
    history = prompts[-1].split("STEPS TAKEN SO FAR:")[1]
    assert "Step 1: [REJECTED PREMATURE DONE]" in history and "Step 2: action=press_key" in history


@pytest.mark.parametrize("steps,checked", [
    ([_early_done(), _key("one")], [2]),                                 # nothing to check before the first action
    ([_key("one"), _early_done(), _key("two")], [1, 1, 3]),              # names the turn that action ran on
    ([_early_done(), _key("one"), _early_done(), _key("two")], [2, 2, 4]),
], ids=["skip_first", "skip_between", "skips_around"])
def test_visual_check_names_the_turn_of_the_last_action(monkeypatch, fake_os_interop, no_sleep, steps, checked):
    seen = []
    monkeypatch.setattr(action_planner.DesktopActionExecutor, "_visual_check_report",
                        staticmethod(lambda plan, number, *a: seen.append(number) or ""))
    _run_plan(monkeypatch, steps, max_steps=3)   # the script then runs out: one more turn, which gives up
    assert seen == checked


def test_abort_after_a_skip_marks_the_running_step(monkeypatch, fake_os_interop, no_sleep):
    def press(*_a, **_k):
        raise os_interop.EmergencyAbortError("Esc")

    fake_os_interop.press_key = press
    plan, _ = _run_plan(monkeypatch, [_early_done(), _key()])
    assert plan.outcome_state == "aborted"
    assert [s.status for s in plan.steps] == ["aborted"]


@pytest.mark.parametrize("when", ["next_turn_start", "next_decide"])
def test_abort_before_a_new_step_leaves_the_finished_one_alone(monkeypatch, fake_os_interop, no_sleep, when):
    def panic(*_a):
        fake_os_interop.panic = True

    if when == "next_turn_start":
        monkeypatch.setattr(action_planner.DesktopActionExecutor, "_settle", panic)
    plan, _ = _run_plan(monkeypatch, [_key("one"), _key("two")],
                        decide_hook=lambda s: when == "next_decide" and s.target == "two" and panic())
    assert plan.outcome_state == "aborted"
    assert [s.status for s in plan.steps] == ["completed"]


# ---------------------------------------------------------------------------
# Task 5: plain website requests open directly
# ---------------------------------------------------------------------------
YOUTUBE = "https://www.youtube.com"
SECRET_URL = "https://secret.example.com/token"
BAD_ADDRESSES = [
    "http://example.com", "javascript:alert(1)", "file:///C:/Windows", "https://", "https:///a", "https://localhost",
    "https://user@evil.com", "https://user:pw@evil.com", "https://@evil.com", "https://example.com:8443/a",
    "https://example.com:", "https://127.0.0.1/a", "https://127.1", "https://0x7f.0x1", "https://[::1]/",
    "https://[::1", "https://good.com\\@evil.com", "https://example.com/\n/a", "https://exam\tple.com",
    "https://example.com/\x00", "https://example.com/a b", 'https://example.com/" --flag', 'https://example.com/"x',
    "https://ex\u00e4mple.com", "https://\u212aexample.com", "https://example\uff0ecom", "",
]


@pytest.mark.parametrize("request_text,url", [
    ("open youtube", YOUTUBE),
    ("/takeover open YouTube", YOUTUBE),
    ("Pink, please OPEN YouTube!", YOUTUBE),
    ("  visit youtube please.  ", YOUTUBE),
    ("open youtube music.", "https://music.youtube.com"),
    ("please go to github", "https://github.com"),
    ("open gmail", "https://mail.google.com"),
    ("open claude", "https://claude.ai"),
    ("open chatgpt", "https://chatgpt.com"),
    ("open whatsapp web", "https://web.whatsapp.com"),
    ("open reddit", "https://www.reddit.com"),
    ("open https://example.com/a", "https://example.com/a"),
    ("open HTTPS://Example.com/A?q=1&r=%20#Top!", "HTTPS://Example.com/A?q=1&r=%20#Top!"),   # unchanged
    ("open https://example.com/@user please", "https://example.com/@user"),
])
def test_simple_site_url(request_text, url):
    assert simple_site_url(request_text) == url


@pytest.mark.parametrize("request_text", [
    "open youtube and play lofi", "open youtube in chrome", "open notepad", "", "open", "youtube", YOUTUBE,
    "open whatsapp",   # the desktop app, not WhatsApp Web
    "reopen youtube", "don't open youtube", "open youtube\nopen github", "open youtube!!",
    "open https://example.com and log in", "open https://example.com https://evil.com",
])
def test_other_requests_have_no_direct_url(request_text):
    assert simple_site_url(request_text) == ""


@pytest.mark.parametrize("address", BAD_ADDRESSES)
def test_bad_addresses_have_no_direct_url(address):
    assert simple_site_url(f"open {address}") == ""


@pytest.fixture
def startfile(monkeypatch):
    """Records os.startfile calls: no browser may open during tests."""
    opened = []
    monkeypatch.setattr(os_interop.os, "startfile", opened.append, raising=False)
    monkeypatch.setattr(os_interop, "IS_WINDOWS", True)
    return opened


@pytest.mark.parametrize("url", [
    "http://example.com", "javascript:alert(1)", "file:///C:/Windows", "notepad.exe", "https://", "https:///a", "",
    "https://user@evil.com", "https://user:pw@evil.com", "https://@evil.com", "https://[::1",
    "https://good.com\\@evil.com", "https://example.com/\n", " https://example.com", 'https://example.com/"x',
])
def test_open_url_refuses_non_https(startfile, url):
    assert os_interop.open_url(url) is False
    assert startfile == []


def test_open_url_opens_https_only_on_windows(startfile, monkeypatch):
    assert os_interop.open_url(YOUTUBE) is True
    monkeypatch.setattr(os_interop, "IS_WINDOWS", False)
    assert os_interop.open_url(YOUTUBE) is False
    assert startfile == [YOUTUBE]


def test_open_url_failure_is_false_and_never_logs_the_address(monkeypatch, startfile, caplog):
    def fail(url):
        raise OSError(1155, "No application is associated", url)

    monkeypatch.setattr(os_interop.os, "startfile", fail, raising=False)
    caplog.set_level(logging.DEBUG)
    assert os_interop.open_url(SECRET_URL) is False
    assert "secret" not in caplog.text


def _browser(process_name="chrome.exe"):
    return os_interop.WindowInfo(hwnd=9, title="New Tab", process_id=5009, process_name=process_name,
                                 bounds=(0, 0, 800, 600), is_minimized=False, is_cloaked=False)


def _opened(fake):
    return [args for name, args, _ in fake.calls if name == "open_url"]


def _run_direct(monkeypatch, url=YOUTUBE, request="open youtube", steps=(), histories=None):
    decided = []
    plan, executor = _run_plan(monkeypatch, steps, request=request, direct_url=url, decide_hook=decided.append,
                               histories=histories)
    return plan, executor, decided


@pytest.mark.parametrize("url,request_text,summary", [
    (YOUTUBE, "open youtube", "Opened YouTube."),
    (SECRET_URL, f"open {SECRET_URL}", "Opened the website."),
])
def test_direct_url_finishes_without_gemini(monkeypatch, fake_os_interop, no_sleep, caplog, url, request_text, summary):
    caplog.set_level(logging.DEBUG)
    fake_os_interop.foreground = _browser("Chrome.exe")
    plan, _, decided = _run_direct(monkeypatch, url, request_text)
    assert _opened(fake_os_interop) == [(url,)] and decided == []
    assert plan.success and plan.is_finished and plan.outcome_state == "success"
    assert plan.summary_message == summary
    assert url not in caplog.text and "secret" not in caplog.text
    lines = _timing_lines(caplog)
    assert len(lines) == 1 and " open=" in lines[0] and lines[0].endswith("turns=0 outcome=success")


def test_direct_url_waits_for_the_browser_to_appear(monkeypatch, fake_os_interop):
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 5:
            fake_os_interop.foreground = _browser()

    monkeypatch.setattr(action_planner.time, "sleep", sleep)
    plan, _, decided = _run_direct(monkeypatch)
    assert plan.success and decided == [] and slept == [0.1] * 5


def test_direct_url_falls_back_to_the_loop(monkeypatch, fake_os_interop):
    slept = []
    monkeypatch.setattr(action_planner.time, "sleep", slept.append)
    plan, _, decided = _run_direct(monkeypatch, steps=[ActionStep(action_type="done", target="ok")])
    assert len(decided) == 1 and plan.outcome_state == "success"
    assert _opened(fake_os_interop) == [(YOUTUBE,)]
    assert sum(slept) == pytest.approx(3.0)


def test_failed_open_falls_back_without_waiting(monkeypatch, fake_os_interop, no_sleep):
    opened = []
    fake_os_interop.open_url = lambda url: opened.append(url) or False
    fake_os_interop.foreground = _browser()   # already in front, which proves nothing when the open failed
    _, _, decided = _run_direct(monkeypatch)
    assert opened == [YOUTUBE] and len(decided) == 1


def test_loop_is_told_the_website_was_already_opened(monkeypatch, fake_os_interop, no_sleep):
    histories = []
    _run_direct(monkeypatch, histories=histories)   # the open works, but no known browser comes to the front
    assert histories == [["The requested website was already opened in the default browser. Look for it, or wait for "
                          "it to load, before opening it again."]]


def test_loop_starts_with_no_history_when_the_open_failed(monkeypatch, fake_os_interop, no_sleep):
    histories = []
    fake_os_interop.open_url = lambda url: False
    _run_direct(monkeypatch, histories=histories)
    assert histories == [[]]


@pytest.mark.parametrize("how", ["esc", "abort_flag"])
def test_abort_during_the_browser_check(monkeypatch, fake_os_interop, how):
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 3:
            if how == "esc":
                fake_os_interop.panic = True
            else:
                executor_box[0]._is_aborted = True

    executor_box = []
    real_init = action_planner.DesktopActionExecutor.__init__

    def init(self, *a, **k):
        real_init(self, *a, **k)
        executor_box.append(self)

    monkeypatch.setattr(action_planner.DesktopActionExecutor, "__init__", init)
    monkeypatch.setattr(action_planner.time, "sleep", sleep)
    plan, _, decided = _run_direct(monkeypatch)
    assert plan.outcome_state == "aborted" and not plan.success
    assert decided == [] and len(slept) == 3


def test_abort_before_the_start_opens_nothing(monkeypatch, fake_os_interop, no_sleep):
    monkeypatch.setattr(fake_os_interop, "reset_panic_abort", lambda: None)   # an Esc pressed just before the run
    fake_os_interop.panic = True
    plan, _, decided = _run_direct(monkeypatch)
    assert plan.outcome_state == "aborted" and decided == [] and _opened(fake_os_interop) == []


class _IdleWorker:
    """Takes the plan and never runs it."""

    def __init__(self, plan, **_kwargs):
        self.plan = plan

    def start(self):
        pass

    def isRunning(self):  # noqa: N802 - Qt name
        return False


def _start_controller(monkeypatch, action, user_request):
    monkeypatch.setattr(os_interop, "set_window_exclude_from_capture", lambda *a, **k: True)
    host = types.SimpleNamespace(_takeover_mode=takeover_gate.TAKEOVER_MODE_SLASH_ONLY, _question_token=0,
                                 _phase=types.SimpleNamespace(name="PAUSE"), _memory=None)
    controller = takeover_controller.TakeoverController(host, worker_factory=_IdleWorker, abort_reaction="laughing")
    assert controller.start(action, user_request)
    return controller.worker.plan


@pytest.mark.parametrize("user_request", ["", "open notepad"])
def test_model_intent_never_becomes_a_direct_url(qapp, monkeypatch, user_request):
    action = {"app": "Desktop", "intent": "open https://evil.com", "target": "open youtube", "text": "open youtube"}
    assert _start_controller(monkeypatch, action, user_request).direct_url == ""


def test_user_words_reach_the_direct_url(qapp, monkeypatch):
    action = {"app": "Desktop", "intent": "open https://evil.com"}
    assert _start_controller(monkeypatch, action, "open youtube").direct_url == YOUTUBE


def test_direct_open_through_the_real_controller_and_worker(qapp, monkeypatch, fake_os_interop, no_sleep):
    from PyQt5.QtCore import QObject

    decided, said = [], []
    monkeypatch.setattr(os_interop, "set_window_exclude_from_capture", lambda *a, **k: True)
    monkeypatch.setattr(takeover_controller, "_play_sound", lambda name: None)
    monkeypatch.setattr(action_planner.DesktopActionExecutor, "_decide_next_step",
                        lambda self, **k: decided.append(k) or ActionStep(action_type="fail", target="not expected"))
    monkeypatch.setattr(action_planner, "capture_screen_region", lambda *a, **k: ("ZmFrZQ==", 64, 64, (0, 0)))
    fake_os_interop.foreground = _browser()

    host = QObject()   # the worker thread needs a real Qt parent
    host._takeover_mode, host._question_token = takeover_gate.TAKEOVER_MODE_SLASH_ONLY, 0
    host._phase, host._memory = types.SimpleNamespace(name="PAUSE"), None
    host._say = lambda text, **k: said.append(text)
    controller = takeover_controller.TakeoverController(host)
    finished = []
    controller.finished.connect(lambda ok, msg: finished.append((ok, msg)))

    assert controller.start({"app": "Desktop", "intent": "open youtube"}, "open youtube")
    worker = controller.worker
    try:
        assert type(worker) is action_planner.DesktopActionWorkerThread
        assert worker.wait(5000)
        qapp.processEvents()   # delivers the finish signal queued by the worker thread
    finally:
        if worker.isRunning():
            worker.abort()
            worker.wait(5000)
    assert not worker.isRunning()
    assert controller.state is takeover_controller.TakeoverState.IDLE and controller.teardown_count == 1
    assert _opened(fake_os_interop) == [(YOUTUBE,)] and decided == []
    assert finished == [(True, "Opened YouTube.")] and len(said) == 1


def test_create_desktop_plan_never_works_out_the_url_itself():
    assert action_planner.create_desktop_plan(intent="open youtube", user_request="open youtube").direct_url == ""
