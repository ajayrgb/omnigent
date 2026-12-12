"""Idle reclaim: keep a Job's ``activeDeadlineSeconds`` just ahead of activity."""

from __future__ import annotations

import math
from datetime import datetime

from omnigent.onboarding.sandboxes.kubernetes import _JOB_ACTIVE_DEADLINE_S

# Headroom for scheduling, image pull and workspace prep before the first keepalive.
BOOT_MARGIN_S = 300


def initial_deadline_s(idle_reclaim_s: int) -> int:
    """Deadline for a new Job: one idle window plus the boot margin, capped."""
    return min(idle_reclaim_s + BOOT_MARGIN_S, _JOB_ACTIVE_DEADLINE_S)


def pushed_deadline_s(start_time: datetime, now: datetime, idle_reclaim_s: int) -> int:
    """
    Deadline that expires *idle_reclaim_s* after *now*.

    ``activeDeadlineSeconds`` counts from the Job's ``status.startTime``.
    The result never drops below the boot deadline and never exceeds the
    built-in 7-day cap.
    """
    elapsed = math.ceil((now - start_time).total_seconds())
    return min(
        max(elapsed + idle_reclaim_s, initial_deadline_s(idle_reclaim_s)),
        _JOB_ACTIVE_DEADLINE_S,
    )
