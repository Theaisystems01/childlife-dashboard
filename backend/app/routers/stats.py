from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from ..db import calls, get_db
from ..pricing import Tariff
from ..reporting import (
    AREAS,
    COMPLAINT_CATEGORIES,
    COMPLAINT_SUBCATEGORIES,
    SURVEY_QUESTIONS,
)
from ..security import current_user
from .calls import build_filter

router = APIRouter(prefix="/api/stats", tags=["stats"])


async def _facet_counts(match: dict[str, Any], field: str) -> dict[str, int]:
    pipeline = [
        {"$match": match},
        {"$group": {"_id": f"${field}", "count": {"$sum": 1}}},
    ]
    out: dict[str, int] = {}
    async for row in calls().aggregate(pipeline):
        key = row["_id"]
        if key in (None, ""):
            continue
        out[str(key)] = row["count"]
    return out


def _ordered(counts: dict[str, int], order: tuple[str, ...]) -> list[dict[str, Any]]:
    """Fixed order so a category keeps its color slot even when its count is zero."""
    rows = [{"label": label, "value": counts.get(label, 0)} for label in order]
    extras = sorted(
        ((k, v) for k, v in counts.items() if k not in order),
        key=lambda kv: -kv[1],
    )
    rows.extend({"label": k, "value": v} for k, v in extras)
    return rows


@router.get("/overview")
async def overview(
    days: int | None = None,
    er: str | None = None,
    direction: str | None = None,
    batches: list[str] | None = Query(None),
    # Defaults to the feedback pilot, exactly as this endpoint behaved before campaigns
    # could be asked for here, so the Overview page is unaffected by its arrival.
    campaign: str | None = None,
    _: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    match = build_filter(
        er=er, direction=direction, days=days, batches=batches, campaign=campaign
    )
    collection = calls()

    total = await collection.count_documents(match)
    status_counts = await _facet_counts(match, "status")

    # Totals for duration and cost in one pass.
    #
    # The rupee total is summed from the billable quantities rather than from each
    # call's stored figure, because the tariff can change and old records would then
    # be priced at whatever rate happened to apply when they were written.
    #
    # A call counts as connected unless it explicitly says otherwise — inbound records
    # predate the `connected` field and are connected by definition.
    is_connected = {"$ne": [{"$ifNull": ["$connected", True]}, False]}
    billable_duration = {"$cond": [is_connected, {"$ifNull": ["$duration", 0]}, 0]}
    billable_ai = {"$cond": [is_connected, {"$ifNull": ["$ai_duration", 0]}, 0]}

    totals = {
        "duration": 0.0, "cost": 0.0, "billable": 0.0,
        "billable_60": 0.0, "billable_30": 0.0, "ai": 0.0,
    }
    async for row in collection.aggregate(
        [
            {"$match": match},
            {
                "$group": {
                    "_id": None,
                    "duration": {"$sum": {"$ifNull": ["$duration", 0]}},
                    "cost": {"$sum": {"$ifNull": ["$cost.total_cost", 0]}},
                    "billable": {"$sum": billable_duration},
                    # Pulse rounding cannot be derived from the plain sum after the
                    # fact, so both roundings are computed per call here.
                    "billable_60": {"$sum": {"$ceil": billable_duration}},
                    "billable_30": {"$sum": {
                        "$multiply": [{"$ceil": {"$multiply": [billable_duration, 2]}}, 0.5]
                    }},
                    "ai": {"$sum": billable_ai},
                }
            },
        ]
    ):
        totals["duration"] = float(row.get("duration") or 0)
        totals["cost"] = float(row.get("cost") or 0)
        totals["billable"] = float(row.get("billable") or 0)
        totals["billable_60"] = float(row.get("billable_60") or 0)
        totals["billable_30"] = float(row.get("billable_30") or 0)
        totals["ai"] = float(row.get("ai") or 0)

    tariff = Tariff.from_settings(await get_db()["settings"].find_one({"_id": "dialer"}))
    if tariff.carrier_pulse_seconds >= 60:
        carrier_minutes = totals["billable_60"]
    elif tariff.carrier_pulse_seconds > 0:
        carrier_minutes = totals["billable_30"]
    else:
        carrier_minutes = totals["billable"]
    ai_minutes = min(totals["ai"], totals["billable"])
    menu_minutes = max(0.0, totals["billable"] - ai_minutes)

    # The hybrid campaign's conversation minutes are GPT-Live, not the pipeline, and are
    # a different product at a different cost — so they are priced on their own rate and
    # reported on their own line rather than folded into the pilot's AI figure. That rate
    # defaults to zero until one is agreed, so until then this reports the minutes and
    # bills nothing: see DEFAULT_LIVE_PKR_PER_MIN.
    #
    # Split by the campaign being ASKED FOR rather than per row, because this endpoint
    # already answers for one campaign at a time. On `campaign=all` the minutes fall into
    # the AI line, which overstates nothing — it prices them at the lower rate.
    # Four conversation products, four rates. The minutes land on exactly one of the
    # lines below, chosen by the campaign asked for, so no minute is priced twice and
    # none is priced on another product's rate.
    live_minutes = ai_minutes if campaign == "hybrid" else 0.0
    uplift_minutes = ai_minutes if campaign == "hybrid_uplift" else 0.0
    realtime_minutes = ai_minutes if campaign == "hybrid_realtime" else 0.0
    pipeline_minutes = ai_minutes - live_minutes - uplift_minutes - realtime_minutes
    total_pkr = (
        tariff.carrier_pkr_per_min * carrier_minutes
        + tariff.ivr_pkr_per_min * menu_minutes
        + tariff.ai_pkr_per_min * pipeline_minutes
        + tariff.live_pkr_per_min * live_minutes
        + tariff.hybrid_uplift_pkr_per_min * uplift_minutes
        + tariff.hybrid_realtime_pkr_per_min * realtime_minutes
    )

    valid_complaints = await collection.count_documents(
        {**match, "feedback_summary.is_valid_feedback": True}
    )
    support_required = await collection.count_documents(
        {**match, "feedback_summary.support_required": True}
    )
    satisfied = status_counts.get("satisfied", 0)

    # Calls per day for the trend line.
    trend: list[dict[str, Any]] = []
    async for row in collection.aggregate(
        [
            {"$match": match},
            {
                "$group": {
                    "_id": {
                        "$dateToString": {"format": "%Y-%m-%d", "date": "$timestamp"}
                    },
                    "calls": {"$sum": 1},
                    "complaints": {
                        "$sum": {
                            "$cond": [
                                {"$eq": ["$feedback_summary.is_valid_feedback", True]},
                                1,
                                0,
                            ]
                        }
                    },
                }
            },
            {"$sort": {"_id": 1}},
        ]
    ):
        if row["_id"]:
            trend.append(
                {"date": row["_id"], "calls": row["calls"], "complaints": row["complaints"]}
            )

    er_counts = await _facet_counts(match, "patient_context.er_name")

    return {
        "kpis": {
            "total_calls": total,
            "valid_complaints": valid_complaints,
            "satisfied": satisfied,
            "support_required": support_required,
            "total_minutes": round(totals["duration"], 1),
            "avg_minutes": round(totals["duration"] / total, 2) if total else 0.0,
            "total_cost_pkr": round(total_pkr, 2),
            "ai_minutes": round(ai_minutes, 2),
            "menu_minutes": round(menu_minutes, 2),
            # Conversation minutes billed on the Live rate, and the rate itself, so the
            # tile can say "not yet priced" rather than showing a bare Rs 0.00 that looks
            # like a bug.
            "live_minutes": round(live_minutes, 2),
            "live_rate_pkr_per_min": tariff.live_pkr_per_min,
            "uplift_minutes": round(uplift_minutes, 2),
            "uplift_rate_pkr_per_min": tariff.hybrid_uplift_pkr_per_min,
            "realtime_minutes": round(realtime_minutes, 2),
            "realtime_rate_pkr_per_min": tariff.hybrid_realtime_pkr_per_min,
            "campaign": campaign or "ai",
        },
        "status": _ordered(status_counts, ("answered", "satisfied", "silent", "unanswered")),
        "categories": _ordered(
            await _facet_counts(match, "feedback_summary.complaint_category"),
            COMPLAINT_CATEGORIES,
        ),
        "subcategories": _ordered(
            await _facet_counts(match, "feedback_summary.complaint_subcategory"),
            COMPLAINT_SUBCATEGORIES,
        ),
        "areas": _ordered(
            await _facet_counts(match, "feedback_summary.complaint_area"), AREAS
        ),
        "ers": sorted(
            ({"label": k, "value": v} for k, v in er_counts.items()),
            key=lambda r: -r["value"],
        ),
        "trend": trend,
    }


@router.get("/survey")
async def survey_stats(
    days: int | None = None,
    er: str | None = None,
    batches: list[str] | None = Query(None),
    # The hybrid campaign asks the same four questions, so it reads the same results.
    # Defaults to the robocall, which is how this endpoint behaved before it had a
    # second caller.
    campaign: str | None = None,
    _: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Results of the robocall survey: per question, and how far callers got.

    Separate endpoint rather than a branch inside /overview, because almost nothing on
    the Overview applies to a survey. There is no complaint category, no subcategory, no
    area and no AI spend — a survey call never constructs a model. What there is instead
    is four questions and a drop-off curve, and those have no column on that screen.

    THE PERCENTAGE IS OF THE PEOPLE WHO ANSWERED THAT QUESTION. Not of everyone
    reached: a call that rang a voicemail answers nothing, and dividing by everyone
    would let voicemails drag a hospital's satisfaction figure down. Each question has
    its own denominator for the same reason — callers drop off as the survey goes on, so
    question four is answered by fewer people than question one, and that difference is
    reported as `answered` rather than smuggled into the percentage.
    """
    # Only the two keypress campaigns have questions to report. Anything else would
    # count zero answers over every feedback call ever placed and render as a drop-off
    # curve that fell to nothing at question one.
    match = build_filter(
        er=er,
        days=days,
        batches=batches,
        campaign=(
            campaign
            if campaign in ("robocall", "hybrid", "hybrid_uplift", "hybrid_realtime")
            else "robocall"
        ),
    )
    collection = calls()

    total = await collection.count_documents(match)
    connected = await collection.count_documents({**match, "connected": True})

    # One pass for all four questions, rather than four counts per question.
    group: dict[str, Any] = {"_id": None}
    for field, _heading in SURVEY_QUESTIONS:
        group[f"{field}__yes"] = {"$sum": {"$cond": [{"$eq": [f"$survey.{field}", "yes"]}, 1, 0]}}
        group[f"{field}__no"] = {"$sum": {"$cond": [{"$eq": [f"$survey.{field}", "no"]}, 1, 0]}}
    tallies: dict[str, int] = {}
    async for row in collection.aggregate(
        [{"$match": {**match, "connected": True}}, {"$group": group}]
    ):
        tallies = {k: v for k, v in row.items() if k != "_id"}

    questions = []
    for field, heading in SURVEY_QUESTIONS:
        yes = int(tallies.get(f"{field}__yes", 0))
        no = int(tallies.get(f"{field}__no", 0))
        answered = yes + no
        questions.append({
            "field": field,
            "question": heading,
            "yes": yes,
            "no": no,
            # Everyone who was reached but did not answer THIS question — they hung up
            # before it, or let it pass without pressing anything.
            "no_answer": max(0, connected - answered),
            "answered": answered,
            "percent_yes": round(100 * yes / answered, 1) if answered else None,
        })

    # How far people got. The shape of this is the argument for or against a four
    # question survey on the phone: if most calls stop after two, it is too long.
    completion = []
    async for row in collection.aggregate(
        [
            {"$match": {**match, "connected": True}},
            {"$group": {"_id": {"$ifNull": ["$answered_count", 0]}, "calls": {"$sum": 1}}},
            {"$sort": {"_id": 1}},
        ]
    ):
        completion.append({"answered": int(row["_id"]), "calls": row["calls"]})

    status_counts = await _facet_counts(match, "status")
    fully = next((c["calls"] for c in completion if c["answered"] == len(SURVEY_QUESTIONS)), 0)

    # --- the same thing again, per ER ----------------------------------------
    # This is the question the Foundation actually acts on: a satisfaction figure for
    # the whole network tells them the service is fine, while the same figure split by
    # ER tells them which ER to visit. Grouped on the coalesced name because the ER is
    # written to the patient record by the upload and echoed into feedback_output by the
    # agent, and older rows have only one of the two.
    er_expr = {
        "$ifNull": [
            "$patient_context.er_name",
            {"$ifNull": ["$feedback_output.ER name", {"$ifNull": ["$feedback_output.ER Name", ""]}]},
        ]
    }
    er_group: dict[str, Any] = {
        "_id": er_expr,
        "calls": {"$sum": 1},
        "completed": {"$sum": {
            "$cond": [{"$eq": [{"$ifNull": ["$answered_count", 0]}, len(SURVEY_QUESTIONS)]}, 1, 0]
        }},
    }
    for field, _heading in SURVEY_QUESTIONS:
        er_group[f"{field}__yes"] = {"$sum": {"$cond": [{"$eq": [f"$survey.{field}", "yes"]}, 1, 0]}}
        er_group[f"{field}__no"] = {"$sum": {"$cond": [{"$eq": [f"$survey.{field}", "no"]}, 1, 0]}}

    by_er: list[dict[str, Any]] = []
    async for row in collection.aggregate(
        [{"$match": {**match, "connected": True}}, {"$group": er_group}, {"$sort": {"calls": -1}}]
    ):
        questions_here = []
        for field, heading in SURVEY_QUESTIONS:
            yes = int(row.get(f"{field}__yes", 0))
            no = int(row.get(f"{field}__no", 0))
            answered_here = yes + no
            questions_here.append({
                "field": field,
                "question": heading,
                "yes": yes,
                "no": no,
                "no_answer": max(0, int(row["calls"]) - answered_here),
                "answered": answered_here,
                # None, not 0, when nobody answered. An ER with no answers yet is not an
                # ER with no satisfied families, and a 0% that means "no data" is the
                # kind of number that gets someone sent to the wrong hospital.
                "percent_yes": round(100 * yes / answered_here, 1) if answered_here else None,
            })
        by_er.append({
            # Unnamed rather than dropped: a survey call whose patient row carried no ER
            # still happened, and hiding it would make the per-ER counts disagree with
            # the totals above for no visible reason.
            "er": row["_id"] or "(no ER recorded)",
            "connected": int(row["calls"]),
            "completed": int(row["completed"]),
            "questions": questions_here,
        })

    return {
        "kpis": {
            "total_calls": total,
            "connected": connected,
            "completed": fully,
            # Of the people who picked up, how many answered all four.
            "completion_rate": round(100 * fully / connected, 1) if connected else 0.0,
            "no_response": status_counts.get("no_response", 0),
            "partial": status_counts.get("partial", 0),
        },
        "questions": questions,
        "by_er": by_er,
        "completion": completion,
        "status": _ordered(status_counts, ("completed", "partial", "no_response", "not_connected")),
    }
