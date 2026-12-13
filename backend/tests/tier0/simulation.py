"""The simulated world of every Tier 0 meeting: part of the frozen calibration (gate.CALIBRATION_FILES).

These settings decide meeting outcomes as much as the personas do, so they change
only through a reviewed recalibration (README.md, 'Recalibration'): when the
simulated day starts, how long the owner takes to confirm a brief, the cap on a
call's simulated duration, the synthetic price list and the owner's spending
policy. The answer key's verdict on a recommendation is ``BriefSpec.judge``
(briefs.py), also part of the calibration.
"""
from __future__ import annotations

from datetime import datetime, timezone

#: The simulated clock starts here; briefs.START_DATE is its date.
START = datetime(2026, 11, 16, 16, 0, tzinfo=timezone.utc)
#: The owner confirms the brief this long after intake asks its questions.
OWNER_REPLY_SECONDS = 120
#: Steps complete in order of their start plus their simulated latency, which counts for at most the fake advisers' 90-second read timeout.
LATENCY_CAP_SECONDS = 90.0
#: The synthetic prices every provider is configured with (Tier 0 funds live mode only inside this simulation).
PRICING = {"version": "tier0-synthetic-prices", "input_usd_per_million": "2", "output_usd_per_million": "10",
           "billable_output_bound_tokens": 4096, "reasoning_exposure_bounded": True}
#: The owner's spending policy, in USD: the limit of the policy row and its daily and monthly caps.
OWNER_POLICY = {"limit_usd": "10", "daily_usd": "10", "monthly_usd": "50"}
