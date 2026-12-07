"""What a call costs the foundation, in rupees.

Kept separate from the raw USD figures the agent writes. Those stay untouched in Mongo
as the actual provider spend; this is the tariff the foundation is billed on, and the two
are not the same number. The dashboard shows rupees because that is the currency the
costing conversation happens in.

The model, per the rates confirmed 2026-08-24:

    carrier   2.15 PKR/min  on the whole call
    IVR       0.80 PKR/min  on the minutes that were menu only
    AI        7.00 PKR/min  on the minutes spent with the model

IVR and AI are exclusive: a minute is one or the other, never both. So a call that never
reaches the AI is charged carrier + IVR for its whole length, and a call that does is
charged AI for the conversation and IVR only for the menu that preceded it.

The carrier bills in pulses rounded up, commonly 30 or 60 seconds. Which one, and
whether an unanswered call is charged at all, are still unconfirmed — so both are
settings rather than constants. See carrier_pulse_seconds and charge_unanswered.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

# Fallbacks. The dashboard settings override these; they exist so a missing settings
# document produces sensible numbers rather than zeros.
DEFAULT_CARRIER_PKR_PER_MIN = 2.15
DEFAULT_IVR_PKR_PER_MIN = 0.80
DEFAULT_AI_PKR_PER_MIN = 7.00

# The hybrid campaign's conversation minutes, which are not the same product as the AI
# pilot's. GPT-Live bills OpenAI's meter per second of session, and costs us about
# Rs 14.60 a minute including the tokens its tool calls delegate — roughly 70% more than
# the pipeline the Rs 7.00 above was set against.
#
# DEFAULTS TO ZERO ON PURPOSE. No rate has been agreed with the foundation for this
# campaign, and a placeholder that happened to be above cost would read as a quote. Zero
# means the dashboard reports the minutes and bills nothing for them, which is the honest
# state until somebody sets a number here or in settings.
DEFAULT_LIVE_PKR_PER_MIN = 0.00

# The Uplift-voiced survey-plus-agent campaign, which is a different product again:
# OpenAI STT and LLM with UpliftAI Orator speaking, measured at about Rs 3.73 a minute
# against GPT-Live's Rs 13.85. Zero for the same reason as above — no rate agreed — and
# separate from the Live rate because pricing them together would hide exactly the
# difference the two campaigns exist to measure.
DEFAULT_HYBRID_UPLIFT_PKR_PER_MIN = 0.00

# The gpt-realtime-voiced survey-plus-agent campaign. Same survey, same agent, a third
# voice stack and a third meter: gpt-realtime bills audio and text tokens per modality
# where GPT-Live bills session seconds flat, so its minute cost is not derivable from
# either rate above. Zero for the same reason as the other two — no rate agreed with the
# foundation — and separate so the three-way comparison stays a comparison.
DEFAULT_HYBRID_REALTIME_PKR_PER_MIN = 0.00


@dataclass(slots=True)
class Tariff:
    carrier_pkr_per_min: float = DEFAULT_CARRIER_PKR_PER_MIN
    ivr_pkr_per_min: float = DEFAULT_IVR_PKR_PER_MIN
    ai_pkr_per_min: float = DEFAULT_AI_PKR_PER_MIN
    live_pkr_per_min: float = DEFAULT_LIVE_PKR_PER_MIN
    hybrid_uplift_pkr_per_min: float = DEFAULT_HYBRID_UPLIFT_PKR_PER_MIN
    hybrid_realtime_pkr_per_min: float = DEFAULT_HYBRID_REALTIME_PKR_PER_MIN

    # Pakistani carriers bill in pulses, commonly 30 or 60 seconds, rounded up. 0 means
    # bill the exact duration. Applied to the carrier leg only — the IVR and AI rates are
    # ours, not the carrier's, so there is no reason to round them.
    #
    # This matters more than it looks: on a 60-second pulse a 26-second satisfied call
    # costs a full minute, which is most of the calls.
    carrier_pulse_seconds: int = 0

    # UNCONFIRMED with Telecard. Carriers normally do not charge for a call that was
    # never answered, which is what makes three retry attempts affordable. If they do,
    # every unreachable number costs ring time three times over.
    charge_unanswered: bool = False

    @classmethod
    def from_settings(cls, doc: dict[str, Any] | None) -> "Tariff":
        if not doc:
            return cls()
        return cls(
            carrier_pkr_per_min=float(
                doc.get("rate_carrier_pkr_per_min", DEFAULT_CARRIER_PKR_PER_MIN)
            ),
            ivr_pkr_per_min=float(doc.get("rate_ivr_pkr_per_min", DEFAULT_IVR_PKR_PER_MIN)),
            ai_pkr_per_min=float(doc.get("rate_ai_pkr_per_min", DEFAULT_AI_PKR_PER_MIN)),
            live_pkr_per_min=float(
                doc.get("rate_live_pkr_per_min", DEFAULT_LIVE_PKR_PER_MIN)
            ),
            hybrid_uplift_pkr_per_min=float(
                doc.get(
                    "rate_hybrid_uplift_pkr_per_min",
                    DEFAULT_HYBRID_UPLIFT_PKR_PER_MIN,
                )
            ),
            hybrid_realtime_pkr_per_min=float(
                doc.get(
                    "rate_hybrid_realtime_pkr_per_min",
                    DEFAULT_HYBRID_REALTIME_PKR_PER_MIN,
                )
            ),
            carrier_pulse_seconds=int(
                doc.get(
                    "carrier_pulse_seconds",
                    # Older settings documents stored a boolean.
                    60 if doc.get("carrier_bills_whole_minutes") else 0,
                )
            ),
            charge_unanswered=bool(doc.get("charge_unanswered", False)),
        )


def _billable(minutes: float, pulse_seconds: int) -> float:
    """Round up to the next whole pulse. A 0 pulse bills the exact duration."""
    if minutes <= 0:
        return 0.0
    if pulse_seconds <= 0:
        return minutes
    pulse_minutes = pulse_seconds / 60.0
    return math.ceil(minutes / pulse_minutes) * pulse_minutes


def cost_breakdown(
    *,
    duration_minutes: float,
    ai_minutes: float,
    connected: bool,
    tariff: Tariff | None = None,
) -> dict[str, float]:
    """Rupee cost of one call, split into the three legs.

    `ai_minutes` is the time the model was actually in the conversation, which the agent
    records separately from call duration precisely so this calculation is possible.
    """
    tariff = tariff or Tariff()

    if not connected and not tariff.charge_unanswered:
        return {"carrier": 0.0, "ivr": 0.0, "ai": 0.0, "total": 0.0}

    duration = max(0.0, float(duration_minutes or 0))
    ai = min(max(0.0, float(ai_minutes or 0)), duration)
    # Whatever was not spent with the model was spent in the menu.
    ivr = max(0.0, duration - ai)

    carrier = tariff.carrier_pkr_per_min * _billable(duration, tariff.carrier_pulse_seconds)
    ivr_cost = tariff.ivr_pkr_per_min * ivr
    ai_cost = tariff.ai_pkr_per_min * ai

    return {
        "carrier": round(carrier, 2),
        "ivr": round(ivr_cost, 2),
        "ai": round(ai_cost, 2),
        "total": round(carrier + ivr_cost + ai_cost, 2),
    }
