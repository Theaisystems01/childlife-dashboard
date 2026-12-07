from __future__ import annotations

import io
import re
from datetime import datetime
from itertools import chain, islice
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .. import phones
from ..db import calls, get_db
from ..security import current_user
from ..timeutil import as_utc, iso_utc, utcnow

router = APIRouter(prefix="/api/patients", tags=["patients"])

PATIENTS_COLLECTION = "patients"

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Column headings accepted in the upload. The first entry of each list is what the
# template ships with; the rest are aliases, so a sheet exported from a different
# system still imports without being reformatted by hand.
# visit_reason / visit_date were removed 2026-08-24: ChildLife confirmed they will not
# be supplying those two columns in the call list. The outbound agent no longer refers to
# the reason for the visit either — see _build_outbound_instructions in the agent repo.
COLUMN_ALIASES: dict[str, list[str]] = {
    "phone_number": ["phone number", "contact number", "phone", "contact", "mobile", "cell"],
    "patient_name": ["patient name", "name", "child name", "patient"],
    "mr_number": ["mr number", "mr#", "mr no", "mrn", "mr"],
    "er_name": ["er name", "er", "unit", "unit name", "hospital"],
    "patient_category": ["patient category", "category"],
    "disposition_category": ["disposition catg", "disposition category", "disposition"],
}

REQUIRED = ["phone_number"]

# What each column's VALUES look like, independent of what its heading claims.
#
# _map_columns trusts the heading, which is the right default — a sheet exported from
# another system can name its columns anything. But it means a sheet whose header row
# has drifted one place from its data imports confidently and wrongly, every heading
# sitting over its neighbour's values.
#
# That happened on 2026-10-26 with a 6,161-row list, and nothing caught it. ER name
# held P2/P3/P1, patient category held children's first names, MR number held QTA and
# MAYO, and patient name held the MR numbers — so the agent spent the morning calling
# families and addressing their child as "aapke bache one-five-two-six-zero...". The
# phone column happened to land correctly, which is why the calls connected and the
# fault stayed invisible until someone read the report.
#
# So each mapped column is also checked against the shape of its own contents. Only
# rules that are crisp and stable are listed: a predicate that is merely usually true
# would reject good files, which is worse than the problem being solved. Disposition
# category is deliberately absent — its vocabulary grows, and no stable rule fits it.
PATIENT_CATEGORY_RE = re.compile(r"[Pp][0-9]")

COLUMN_SHAPES: dict[str, tuple[Any, str]] = {
    # A number the dialler could actually ring.
    "phone_number": (lambda v: phones.is_plausible(v), "a phone number"),
    # Triage priority, always P-and-a-digit.
    "patient_category": (lambda v: bool(PATIENT_CATEGORY_RE.fullmatch(v)), "P1, P2 or P3"),
    # A hospital unit code — MUX, MAYO, NICH, K5. Never a triage priority.
    "er_name": (lambda v: not PATIENT_CATEGORY_RE.fullmatch(v), "a unit name like NICH or MAYO"),
    # Digits, one per patient.
    "mr_number": (lambda v: v.isdigit(), "a numeric MR number"),
    # A child's name, which is never a bare number.
    "patient_name": (lambda v: not v.isdigit(), "a patient name"),
}

# Below this share of a column matching its shape, the column is reported as wrong.
# Set low on purpose: at 0.6 a genuinely odd file still imports, while the drift above
# scored zero on four columns at once.
SHAPE_MIN_MATCH = 0.6
# Too few values to judge a column on. A short correction sheet should not be refused
# because its handful of rows happened to look unusual.
SHAPE_MIN_SAMPLE = 10


def _column_complaints(
    mapping: dict[int, str], sample: list[tuple]
) -> list[str]:
    """Which mapped columns hold values that do not match their own heading."""
    complaints: list[str] = []
    for index, field in sorted(mapping.items()):
        shape = COLUMN_SHAPES.get(field)
        if shape is None:
            continue
        predicate, expected = shape
        values = [
            _cell(row[index]) for row in sample
            if index < len(row) and _cell(row[index])
        ]
        if len(values) < SHAPE_MIN_SAMPLE:
            continue
        good = sum(1 for v in values if predicate(v))
        if good / len(values) >= SHAPE_MIN_MATCH:
            continue
        found = ", ".join(dict.fromkeys(values[:3]))
        complaints.append(
            f"column {index + 1} is read as {field.replace('_', ' ')} and should hold "
            f"{expected}, but holds: {found}"
        )
    return complaints




def _norm_header(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def _map_columns(header_row: tuple) -> dict[int, str]:
    """Map each spreadsheet column index to a known field name."""
    lookup: dict[str, str] = {}
    for field, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            lookup[alias] = field

    mapping: dict[int, str] = {}
    for index, cell in enumerate(header_row):
        field = lookup.get(_norm_header(cell))
        if field:
            mapping[index] = field
    return mapping


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    return re.sub(r"\s+", " ", str(value)).strip()


# The dialler's call_status, mapped to what the dashboard shows. Keeping the two
# vocabularies separate means the dialler can gain states without the UI changing.
DISPLAY_STATUS = {
    "pending": "pending",
    "in_progress": "calling",
    "attempted": "attempted",
    "completed": "completed",
    "exhausted": "unreachable",
    "failed": "unreachable",
}

# Still waiting on a call of some kind.
OPEN_STATUSES = {"pending", "calling", "attempted"}


def patients():
    return get_db()[PATIENTS_COLLECTION]


def uploads():
    """Audit trail of patient-list uploads."""
    return get_db()["patient-uploads"]


@router.get("/template")
async def template(_: dict[str, Any] = Depends(current_user)) -> StreamingResponse:
    """Blank upload sheet with the expected headings and one example row."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Patients"

    headings = [
        "Phone Number", "Patient Name", "MR Number", "ER name",
        "Patient Category", "Disposition Catg",
    ]
    ws.append(headings)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4A7FC0")
        cell.alignment = Alignment(horizontal="center")

    ws.append([
        "+923001234567", "Ali Khan", "MR-12345", "NIPA",
        "ER", "Sent Home",
    ])

    for i, h in enumerate(headings, start=1):
        ws.column_dimensions[get_column_letter(i)].width = max(len(h) + 6, 18)
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": 'attachment; filename="patient-upload-template.xlsx"'},
    )


# Which campaign an upload is for. Stamped on every patient in the sheet and read by
# the dialler per call, so a survey round and a feedback round can sit in the queue at
# the same time without a global switch anyone has to remember to put back.
# Kept in step with CAMPAIGNS in app/reporting.py, which is what the reports read. A
# campaign the dialler knows and this tuple does not is a campaign nobody can upload for.
CAMPAIGNS = ("ai", "robocall", "hybrid", "hybrid_uplift", "hybrid_realtime")


@router.post("/upload")
async def upload(
    file: UploadFile = File(...),
    recall_existing: bool = Form(True),
    ignore_column_check: bool = Form(False),
    # No default. See the check below: a silent default here placed the wrong kind of
    # call to a real family on 2026-11-12.
    campaign: str | None = Form(None),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Import patients from an .xlsx sheet.

    Rows are keyed on the normalized phone number, so a patient who appears in more
    than one sheet is one record rather than several.

    `recall_existing` decides what that means for someone already called:

      True  — the sheet is a new round of calls. Anyone in it becomes due again, even
              if a previous visit was already closed out. A family that comes back to
              the ER should be asked about the second visit.

      False — the sheet is a correction to one already uploaded. Details are updated
              but call progress is left alone, so nobody who has already been called
              gets rung a second time.

    There is no way to infer which is meant. Visit date would have distinguished them,
    but the foundation does not supply it, so the caller has to say.

    `ignore_column_check` forces the import past the column-contents check described at
    COLUMN_SHAPES. It exists so an unusual but correct sheet is never simply refused at
    an inconvenient hour, and it should be used only after reading what the check
    complained about — the check is there because a sheet whose columns had drifted was
    imported without anyone noticing, and 6,161 families were queued to be called by
    the wrong name.
    """
    if not (file.filename or "").lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(status_code=400, detail="Please upload an .xlsx file")

    raw = await file.read()
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File is larger than 10 MB")

    try:
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read that file as a spreadsheet") from None

    ws = wb.active
    rows = ws.iter_rows(values_only=True)

    try:
        header = next(rows)
    except StopIteration:
        raise HTTPException(status_code=400, detail="The sheet is empty") from None

    mapping = _map_columns(header)
    missing = [f for f in REQUIRED if f not in mapping.values()]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=(
                "The sheet needs a 'Phone Number' column. Found: "
                + (", ".join(str(h) for h in header if h) or "no headings")
            ),
        )

    # Read a sample forward to judge the columns by their contents, then put it back in
    # front of the iterator so the import still sees every row. read_only workbooks give
    # a one-pass generator, hence the chain rather than a second iter_rows().
    sample = list(islice(rows, 200))
    rows = chain(sample, rows)
    complaints = _column_complaints(mapping, sample)
    if complaints and not ignore_column_check:
        raise HTTPException(
            status_code=400,
            detail=(
                "The columns in this sheet do not match their headings"
                + (" — the header row looks shifted against the data"
                   if len(complaints) > 1 else "")
                + ". "
                + "; ".join(complaints)
                + ". Fix the sheet, or re-upload with the column check turned off if "
                  "it is correct as it stands."
            ),
        )

    # An absent field is refused, not assumed.
    #
    # It defaulted to "ai" when this was written, and on 2026-11-12 a browser tab
    # loaded before the campaign control shipped posted an upload without the field.
    # The default took it, the dialler rang the family with the AI feedback interview
    # instead of the survey that was intended, and nothing anywhere said so — the
    # upload summary reported a successful import, because it was one.
    #
    # There is no safe assumption available here. Guessing "ai" rings families with
    # the wrong call; guessing "robocall" does the same in the other direction. So the
    # upload stops and asks, and the message says what to do about it, because the
    # likely cause is a page that has been open since before a deploy.
    # `not isinstance(str)` as well as None: over HTTP FastAPI resolves the default to
    # None, but a direct call leaves the Form object itself, and that must give the same
    # answer rather than falling through to the "unknown campaign" message below.
    if campaign is None or not isinstance(campaign, str) or not campaign.strip():
        raise HTTPException(
            status_code=400,
            detail="This page is out of date and did not say which call to place. "
                   "Reload it (Ctrl+Shift+R, or Cmd+Shift+R on a Mac), choose under "
                   "'Which call' whether this sheet is for feedback calls or the "
                   "robocall survey, and upload it again. Nothing was imported.",
        )
    if campaign not in CAMPAIGNS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown campaign {campaign!r}. Expected one of: {', '.join(CAMPAIGNS)}",
        )

    batch_id = f"{datetime.now():%Y%m%d-%H%M%S}"
    collection = patients()
    await collection.create_index("phone_key", unique=True)
    await collection.create_index("call_status")

    created = updated = skipped = duplicates = recalled = 0
    problems: list[dict[str, Any]] = []
    # Two rows carrying the same number are one patient. Without this the second row
    # silently overwrote the first and the caller was told "1 created, 1 updated" for
    # what they believed were two people.
    seen_rows: dict[str, int] = {}

    line_count = 0
    for line_no, row in enumerate(rows, start=2):
        line_count += 1
        record = {field: _cell(row[i]) for i, field in mapping.items() if i < len(row)}
        number = record.get("phone_number", "")

        if not any(record.values()):
            continue  # blank row

        if not phones.is_plausible(number):
            skipped += 1
            if len(problems) < 25:
                problems.append({
                    "row": line_no,
                    "value": number,
                    "reason": "Not a valid Pakistani mobile number",
                })
            continue

        key = phones.normalize(number)

        if key in seen_rows:
            duplicates += 1
            if len(problems) < 25:
                problems.append({
                    "row": line_no,
                    "value": number,
                    "reason": f"Same number as row {seen_rows[key]}; the later row was used",
                })
        seen_rows[key] = line_no

        doc = {
            "phone_key": key,
            "phone_e164": phones.to_e164(number),
            "phone_variants": phones.variants(number),
            "phone_raw": number,
            "patient_name": record.get("patient_name", ""),
            "mr_number": record.get("mr_number", ""),
            "er_name": record.get("er_name", ""),
            "patient_category": record.get("patient_category", ""),
            "disposition_category": record.get("disposition_category", ""),
            "batch_id": batch_id,
            # Which call these people get. Travels with the patient rather than living
            # in a global setting, so the choice cannot be left switched on by mistake
            # after a test.
            "campaign": campaign,
            "source_file": file.filename or "",
            "uploaded_at": utcnow(),
            "uploaded_by": user.get("username", ""),
            # Uploading someone is an explicit request to call them, so un-archive on
            # the way in. Without this, re-uploading a sheet whose numbers were
            # previously archived silently imports them straight back into the hidden
            # state and the queue stays empty for no visible reason.
            "archived": False,
        }

        if recall_existing:
            # A new round of calls: put them back in the queue with a fresh attempt
            # budget. The call records themselves are untouched, so the history of what
            # was said last time survives.
            #
            # These fields go in $set alone. Mongo rejects the same path appearing in
            # both $set and $setOnInsert, and on an insert $set already covers them.
            update: dict[str, Any] = {
                "$set": {
                    **doc,
                    "call_status": "pending",
                    "attempts": 0,
                    "last_called_at": None,
                    "next_retry_at": None,
                },
            }
            recalled += 1
        else:
            update = {
                "$set": doc,
                # Only on insert, so a correction upload does not clobber the call
                # progress of someone who has already been rung.
                "$setOnInsert": {
                    "call_status": "pending",
                    "attempts": 0,
                    "last_called_at": None,
                },
            }

        result = await collection.update_one({"phone_key": key}, update, upsert=True)
        if result.upserted_id:
            created += 1
            recalled = max(0, recalled - 1)  # a new patient was not "recalled"
        else:
            updated += 1

    wb.close()

    summary = {
        "batch_id": batch_id,
        "campaign": campaign,
        "filename": file.filename or "",
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "duplicates": duplicates,
        "recalled": recalled,
        "recall_existing": recall_existing,
        "rows_read": line_count,
        "problems": problems,
    }

    # The response is the only place these numbers existed, so they vanished the moment
    # the page was refreshed. Recorded so "who uploaded what, when, and what happened to
    # it" survives the session.
    await uploads().insert_one({
        **summary,
        "uploaded_at": utcnow(),
        "uploaded_by": user.get("username", ""),
        "size_bytes": len(raw),
    })

    return {
        **summary,
        "total_patients": await collection.count_documents({"archived": {"$ne": True}}),
    }


# The phone fields a conversation-log may carry its number in, oldest schema last.
# Shared so _reached_since() and _attach_call_activity() read the same places.
CALL_PHONE_FIELDS = [
    "patient_context.contact_number",
    "caller_number",
    "feedback_output.Phone Number",
]


async def _reached_since() -> dict[str, Any]:
    """phone_key -> the most recent moment a call to it actually connected.

    The dialler's call_status is not the last word on whether a family was reached.
    Until 2026-10-26 it allowed the agent 300 seconds to write its record, counted from
    when the call was placed — but the record is written when the call ENDS, so every
    conversation longer than five minutes was filed `no_record` and the row marked
    failed, which this dashboard showed as "unreachable". Eight rows carried a saved
    conversation of 296 to 760 seconds while reading as never reached, and the bias ran
    the wrong way: the calls that run long are the dissatisfied parents giving detail.

    So a connected call on file outranks the dialler's verdict. This is not a second
    opinion of the kind that was removed before — it never invents a call, and it only
    ever moves a row from unreachable to completed on the strength of a record that
    exists.
    """
    reached: dict[str, Any] = {}
    async for doc in calls().find(
        {"archived": {"$ne": True}, "connected": True},
        {"patient_context.contact_number": 1, "caller_number": 1,
         "feedback_output.Phone Number": 1, "timestamp": 1},
    ):
        pc = doc.get("patient_context") or {}
        fo = doc.get("feedback_output") or {}
        num = pc.get("contact_number") or doc.get("caller_number") or fo.get("Phone Number") or ""
        key = phones.normalize(num)
        ts = doc.get("timestamp")
        if not key or ts is None:
            continue
        if key not in reached or ts > reached[key]:
            reached[key] = ts
    return reached


def _reached_at(history: list[dict[str, Any]]) -> Any:
    """The most recent moment a call in this history connected, or None."""
    best = None
    for call in history:
        if not call.get("connected"):
            continue
        ts = call.get("timestamp")
        if ts is not None and (best is None or ts > best):
            best = ts
    return best


def _was_reached(patient: dict[str, Any], reached_at: Any) -> bool:
    """Did a call to this row connect at any point AFTER the row was uploaded?

    The one place this rule lives. The table feeds it a timestamp taken from the call
    history it already loaded for the page; the tiles feed it one from _reached_since().
    Both must come through here, because a row and the tile counting it disagreeing is
    the exact failure that retired the previous attempt at deriving status.

    Dated from the upload, not from the row's attempt counter: the same timeout that
    mislabelled the call also advanced that counter past it, so the successful call
    often sits against an earlier attempt number than the row now shows. Dating it from
    the upload also keeps an OLD call to a number that was uploaded again from marking
    the new row as already done.
    """
    # Through as_utc because the two sides arrive in different shapes: the table has
    # already run uploaded_at through iso_utc() by this point, while a call timestamp is
    # still a naive datetime out of pymongo. Comparing those raises.
    when = as_utc(reached_at)
    if when is None:
        return False
    uploaded = as_utc(patient.get("uploaded_at"))
    return uploaded is None or when >= uploaded


async def _attach_call_activity(items: list[dict[str, Any]]) -> None:
    """Fill in each patient's call history from conversation-logs.

    Done as one query for the whole page rather than per patient.
    """
    if not items:
        return

    all_variants: list[str] = []
    for p in items:
        all_variants.extend(p.get("phone_variants") or [])
    if not all_variants:
        return

    fields = CALL_PHONE_FIELDS
    # Archived calls must be excluded here as well. This was the one query in the
    # backend that read conversation-logs without the filter, so a patient's "latest
    # call" could be an archived record — and since pre-2026-08-24 records stored
    # Pakistan wall-clock as if it were UTC, those sort ahead of calls that genuinely
    # happened later. A patient who had just gone unanswered showed as completed.
    query = {
        "archived": {"$ne": True},
        "$or": [{f: {"$in": all_variants}} for f in fields],
    }

    by_key: dict[str, list[dict[str, Any]]] = {}
    async for doc in calls().find(
        query,
        {"logs": 0, "metrics": 0},
    ).sort("timestamp", -1):
        pc = doc.get("patient_context") or {}
        fo = doc.get("feedback_output") or {}
        num = pc.get("contact_number") or doc.get("caller_number") or fo.get("Phone Number") or ""
        key = phones.normalize(num)
        if key:
            by_key.setdefault(key, []).append(doc)

    for p in items:
        history = by_key.get(p["phone_key"], [])
        p["call_count"] = len(history)
        latest = history[0] if history else None
        if latest:
            ts = latest.get("timestamp")
            p["last_call"] = {
                "at": iso_utc(ts),
                "status": latest.get("status", ""),
                "session_id": latest.get("session_id", ""),
                "satisfied": latest.get("satisfied"),
            }
        else:
            p["last_call"] = None

        # Status comes from the dialler's own record, except where a connected call on
        # file contradicts it — see _reached_since(). Anything beyond that correction is
        # left to the dialler: deriving the whole status here was a second, independent
        # opinion, and the two disagreed, so the upload summary and the patient list
        # below it reported different totals for the same batch. The correction is
        # applied to the tiles in queue() through the SAME helpers, so they still agree.
        status = DISPLAY_STATUS.get(p.get("call_status") or "pending", "pending")
        if status == "unreachable" and _was_reached(p, _reached_at(history)):
            status = "completed"
        p["derived_status"] = status


def _clean(doc: dict[str, Any]) -> dict[str, Any]:
    doc["id"] = str(doc.pop("_id"))
    for k in ("uploaded_at", "last_called_at", "next_retry_at", "claimed_at"):
        if isinstance(doc.get(k), datetime):
            doc[k] = iso_utc(doc[k])
    # Written by dialer.py; absent on rows uploaded before retries existed.
    doc.setdefault("attempts", 0)
    doc.setdefault("call_status", "pending")
    doc.setdefault("last_outcome", "")
    doc.setdefault("next_retry_at", None)
    # Rows uploaded before campaigns existed were all feedback calls.
    doc.setdefault("campaign", "ai")
    return doc


@router.get("")
async def list_patients(
    search: str | None = None,
    status: str | None = Query(None, description="pending | attempted | completed"),
    er: str | None = None,
    batch_id: str | None = None,
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=200),
    _: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    query: dict[str, Any] = {"archived": {"$ne": True}}
    if er:
        query["er_name"] = er
    if batch_id:
        query["batch_id"] = batch_id
    if search:
        rx = re.compile(re.escape(search.strip()), re.IGNORECASE)
        query["$or"] = [
            {"patient_name": rx}, {"mr_number": rx},
            {"phone_e164": rx}, {"phone_raw": rx}, {"phone_key": rx},
        ]

    collection = patients()
    total = await collection.count_documents(query)
    cursor = (
        collection.find(query)
        .sort([("uploaded_at", -1), ("patient_name", 1)])
        .skip((page - 1) * limit)
        .limit(limit)
    )
    items = [_clean(d) async for d in cursor]
    await _attach_call_activity(items)

    # Status is derived from call history, so it is filtered after that lookup.
    if status:
        items = [p for p in items if p.get("derived_status") == status]

    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "pages": max(1, (total + limit - 1) // limit),
    }


async def _max_attempts() -> int:
    """The dialler's retry budget, as the dashboard's own settings page writes it.

    Who is still callable depends on it, so reading it here keeps this endpoint and
    dialer.py in agreement rather than hard-coding a number that drifts.
    """
    doc = await get_db()["settings"].find_one({"_id": "dialer"}) or {}
    try:
        return max(1, int(doc.get("max_attempts") or 3))
    except (TypeError, ValueError):
        return 3


@router.get("/queue")
async def queue(
    er: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    include_attempted: bool = True,
    _: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Patients still due a call, oldest upload first."""
    query: dict[str, Any] = {"archived": {"$ne": True}}
    if er:
        query["er_name"] = er

    collection = patients()
    now = utcnow()
    max_attempts = await _max_attempts()

    # Every figure below is counted across the WHOLE collection, not over the page of
    # rows fetched for the table. They used to be derived from a `limit * 4` slice taken
    # oldest-upload-first, which meant the tiles described the earliest 400 patients and
    # nothing else: with three files loaded they reported 37 completed out of 1,590, and
    # a retry breakdown that summed to exactly 400.
    #
    # Counted from call_status, then corrected by the same rule the table applies to
    # each row, so the tiles and the rows cannot disagree — which is the failure that
    # retired the previous attempt at deriving status here.
    counts: dict[str, int] = {"pending": 0, "calling": 0, "attempted": 0,
                              "completed": 0, "unreachable": 0}
    for status, display in DISPLAY_STATUS.items():
        counts[display] += await collection.count_documents({**query, "call_status": status})
    # Rows uploaded before the dialler wrote a status at all.
    counts["pending"] += await collection.count_documents(
        {**query, "call_status": {"$in": [None, ""]}}
    )

    # Move every row the dialler gave up on that nevertheless has a connected call.
    # Only these rows are examined, so the scan is bounded by the unreachable count
    # rather than the whole collection.
    reached = await _reached_since()
    rescued = 0
    async for row in collection.find(
        {**query, "call_status": {"$in": [s for s, d in DISPLAY_STATUS.items()
                                          if d == "unreachable"]}},
        {"phone_key": 1, "uploaded_at": 1},
    ):
        if _was_reached(row, reached.get(row.get("phone_key") or "")):
            rescued += 1
    counts["unreachable"] -= rescued
    counts["completed"] += rescued

    by_attempt: dict[str, int] = {}
    async for row in collection.aggregate(
        [{"$match": query}, {"$group": {"_id": "$attempts", "n": {"$sum": 1}}}]
    ):
        by_attempt[str(int(row["_id"] or 0))] = row["n"]

    # Who the dialler would actually pick up, which is narrower than "not completed".
    # A patient out of attempts can never be called again however old their next_retry_at
    # is, and listing them as work to do had the dashboard offering 100 patients to call
    # on a queue that was finished.
    retryable = {
        "call_status": "attempted",
        "attempts": {"$lt": max_attempts},
    }
    due_query: dict[str, Any] = {
        **query,
        "$or": [
            {"call_status": {"$in": [None, "", "pending"]}},
            {"call_status": "in_progress"},
            *([{**retryable, "next_retry_at": {"$lte": now}}] if include_attempted else []),
        ],
    }
    total_due = await collection.count_documents(due_query)
    retries_waiting = await collection.count_documents(
        {**query, **retryable, "next_retry_at": {"$gt": now}}
    )
    # Out of attempts but still filed as "attempted", because the dialler only writes
    # "exhausted" at the moment it records a final failure — lowering max_attempts
    # afterwards leaves these behind. Surfaced so the dashboard can stop counting them
    # as outstanding work.
    stalled = await collection.count_documents(
        {**query, "call_status": "attempted", "attempts": {"$gte": max_attempts}}
    )

    items = [_clean(d) async for d in collection.find(due_query).sort("uploaded_at", 1).limit(limit)]
    await _attach_call_activity(items)

    return {
        "items": items,
        "counts": counts,
        "by_attempt": by_attempt,
        "retries_waiting": retries_waiting,
        "stalled": stalled,
        "max_attempts": max_attempts,
        "total_due": total_due,
        "scanned": await collection.count_documents(query),
    }


@router.get("/batches")
async def batches(_: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    """Upload history, newest first.

    Driven by the audit records rather than by grouping the patients themselves, so an
    upload still appears once its rows have been removed — otherwise deleting a batch
    also erases the evidence that it ever happened.
    """
    audit: dict[str, dict[str, Any]] = {}
    async for row in uploads().find().sort("uploaded_at", -1).limit(30):
        audit[row.get("batch_id", "")] = row

    # Two different numbers, and conflating them was the bug: how many rows from the
    # batch are still in the system at all, versus how many are still waiting to be
    # called. A batch whose calls have all completed was reporting its whole size as
    # "still in queue".
    live: dict[str, int] = {}
    waiting: dict[str, int] = {}
    async for row in patients().aggregate([
        {"$match": {"archived": {"$ne": True}}},
        {"$group": {
            "_id": "$batch_id",
            "count": {"$sum": 1},
            # The same definition the patient list uses, so the upload summary and
            # the table below it cannot report different totals.
            "waiting": {"$sum": {"$cond": [
                {"$in": [{"$ifNull": ["$call_status", "pending"]},
                         ["pending", "in_progress", "attempted"]]},
                1, 0,
            ]}},
        }},
    ]):
        live[row["_id"]] = row["count"]
        waiting[row["_id"]] = row.get("waiting", 0)

    out: list[dict[str, Any]] = []
    for batch_id, row in audit.items():
        ts = row.get("uploaded_at")
        out.append({
            "batch_id": batch_id,
            "filename": row.get("filename", ""),
            # Uploads from before campaigns existed have no field; they were all
            # feedback rounds, so that is what they read as rather than "unknown".
            "campaign": row.get("campaign") or "ai",
            "uploaded_at": iso_utc(ts),
            "uploaded_by": row.get("uploaded_by", ""),
            "rows_read": row.get("rows_read", 0),
            "created": row.get("created", 0),
            "updated": row.get("updated", 0),
            "skipped": row.get("skipped", 0),
            "duplicates": row.get("duplicates", 0),
            # Rows from this batch still in the system, as opposed to how many the
            # sheet contained.
            "count": live.get(batch_id, 0),
            # Of those, how many have not yet been reached.
            "waiting": waiting.get(batch_id, 0),
        })

    # Batches predating the audit collection still have patients pointing at them.
    for batch_id, count in live.items():
        if batch_id not in audit:
            out.append({
                "batch_id": batch_id, "filename": "", "uploaded_at": None,
                "uploaded_by": "", "rows_read": 0, "created": 0, "updated": 0,
                "skipped": 0, "duplicates": 0, "count": count,
                "waiting": waiting.get(batch_id, 0),
            })

    out.sort(key=lambda r: r["uploaded_at"] or "", reverse=True)
    return out
