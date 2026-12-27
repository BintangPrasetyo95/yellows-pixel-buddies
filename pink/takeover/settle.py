"""End the post-action wait as soon as the screen has changed and then stopped moving.

No Qt, os_interop or main-script imports: the grab, comparison, abort check, sleep and clock are passed in.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:
    from PIL import Image

POLL_S = 0.1
STABLE_FOR_S = 0.2        # normal steps
STABLE_FOR_SLOW_S = 0.4   # steps whose wait_s >= 1.0 (focus, Enter, Win), and final steps


def wait_for_settle(
    grab: Callable[[], Optional[Image.Image]],
    baseline: Optional[Image.Image],
    max_wait_s: float,
    stable_for_s: float,
    changed: Callable[[Image.Image, Image.Image], bool],
    check_abort: Callable[[], None],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> bool:
    """True if the screen changed from ``baseline`` and then stayed still; False if max_wait_s ran out."""
    start = clock()
    previous = None
    stable_since = None   # when the current run of identical, changed frames began
    for _ in range(math.ceil(max_wait_s / POLL_S)):   # also bounds a sleep that doesn't advance the clock
        left = max_wait_s - (clock() - start)
        if left <= 0:
            break
        check_abort()
        sleep(min(POLL_S, left))
        frame = grab() if baseline is not None else None
        check_abort()
        now = clock()
        if frame is None or not changed(baseline, frame):
            stable_since = None
        elif stable_since is None or changed(previous, frame):
            stable_since = now
        elif now - stable_since >= stable_for_s - 1e-6:   # float drift from summed sleeps
            return True
        previous = frame
    return False
