import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { api, fetchBlobUrl } from "../lib/api";
import { PK_TIME_ZONE, formatWhen } from "../lib/time";
import { Badge, Button, Card, EmptyState, Field, Input, MultiSelect, Pagination, Segmented, Select, Skeleton, Stat, StatStrip } from "../components/ui";

// The feedback report's columns, used until /api/calls/filters answers with the real
// list. The server owns the column order per campaign — a survey has four answer
// columns and no Remarks — and this is only what the first paint shows.
const COLUMNS = [
  "Phone Number",
  "Received Time",
  "Disposition Catg",
  "Patient Category",
  "ER name",
  "MR Number",
  "Patient Name",
  "Remarks",
  "Complaint Category",
  "Complaint Sub Category",
  "Area",
];

/** A survey answer reads as a word, so colour it rather than leaving four grey columns. */
function AnswerCell({ value }) {
  if (!value) {
    // Not "No". The family never answered this question, and showing it as a complaint
    // is exactly the mistake the client caught us making on the AI calls.
    return <span style={{ color: "var(--text-muted)" }} title="Not answered">—</span>;
  }
  // The word is in the badge, so the meaning never rests on colour alone.
  return <Badge tone={value === "Yes" ? "good" : "critical"}>{value}</Badge>;
}

/** Per-question results for the survey, above the table. The whole point of the campaign. */
function SurveySummary({ stats }) {
  if (!stats) return <Skeleton className="h-28" />;
  const { kpis, questions } = stats;
  return (
    <Card
      title="Survey results"
      subtitle="Each percentage is of the families who answered that question — never of everyone called"
    >
      <StatStrip>
        <Stat label="Calls placed" value={kpis.total_calls} />
        <Stat label="Answered" value={kpis.connected} />
        <Stat label="All four answered" value={kpis.completed} hint={`${kpis.completion_rate}% of those who picked up`} />
        <Stat label="Answered nothing" value={kpis.no_response} hint="voicemail, or nobody holding the phone" />
      </StatStrip>
      <div className="-mx-5 mt-4 overflow-x-auto">
        <table className="w-full text-[13px]">
          <thead>
            <tr style={{ borderBottom: "1px solid var(--border)" }}>
              {["Question", "Yes", "No", "No answer", "% Yes"].map((h, i) => (
                <th
                  key={h}
                  className={`px-3 py-2.5 font-medium whitespace-nowrap ${i ? "text-right" : "text-left"}`}
                  style={{ color: "var(--text-muted)" }}
                >
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {questions.map((q) => (
              <tr key={q.field} style={{ borderBottom: "1px solid var(--border)" }}>
                <td className="px-3 py-2.5">{q.question}</td>
                <td className="tnum px-3 py-2.5 text-right">{q.yes}</td>
                <td className="tnum px-3 py-2.5 text-right">{q.no}</td>
                <td className="tnum px-3 py-2.5 text-right" style={{ color: "var(--text-muted)" }}>
                  {q.no_answer}
                </td>
                <td className="tnum px-3 py-2.5 text-right font-medium">
                  {q.percent_yes === null ? "—" : `${q.percent_yes}%`}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

/** How satisfied each ER's families are, question by question.
 *
 *  The network-wide figure says whether the service is fine; this says which ER to go
 *  and look at, which is the only version of the number anyone can act on.
 */
function SurveyByEr({ stats }) {
  if (!stats) return <Skeleton className="h-40" />;
  const rows = stats.by_er || [];
  if (!rows.length) {
    return (
      <Card title="By ER">
        <EmptyState
          title="No answered survey calls yet"
          hint="Each ER appears here once a family from it has answered at least one question."
        />
      </Card>
    );
  }
  const questions = stats.questions || [];
  return (
    <Card
      title="By ER"
      subtitle="Share answering yes, per question, shown as yes out of answered. Both counts are families who answered that question — never everyone called."
    >
      <div className="-mx-5 overflow-x-auto">
        <table className="w-full text-[13px]">
          <thead>
            <tr style={{ borderBottom: "1px solid var(--border)" }}>
              <th className="px-3 py-2.5 text-left font-medium whitespace-nowrap" style={{ color: "var(--text-muted)" }}>ER</th>
              <th className="px-3 py-2.5 text-right font-medium whitespace-nowrap" style={{ color: "var(--text-muted)" }}>Answered</th>
              <th className="px-3 py-2.5 text-right font-medium whitespace-nowrap" style={{ color: "var(--text-muted)" }}>All four</th>
              {questions.map((q) => (
                <th
                  key={q.field}
                  className="px-3 py-2.5 text-right font-medium"
                  style={{ color: "var(--text-muted)", minWidth: 104 }}
                  title={q.question}
                >
                  {/* Shortened, because four full question headings across a table push
                      the ER column off the screen. The full text is in the tooltip and
                      spelled out in the summary above. */}
                  {q.question.replace(/^Satisfied with /, "").replace(/^Treated /, "")}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.er} style={{ borderBottom: "1px solid var(--border)" }}>
                <td className="px-3 py-2.5 font-medium whitespace-nowrap">{row.er}</td>
                <td className="tnum px-3 py-2.5 text-right">{row.connected}</td>
                <td className="tnum px-3 py-2.5 text-right" style={{ color: "var(--text-muted)" }}>
                  {row.completed}
                </td>
                {row.questions.map((q) => (
                  <td key={q.field} className="px-3 py-2.5 text-right">
                    {q.percent_yes === null ? (
                      <span style={{ color: "var(--text-muted)" }} title="Nobody at this ER answered this question">—</span>
                    ) : (
                      <>
                        <span
                          className="tnum font-medium"
                          style={{
                            // Colour follows the number, and the counts behind it are
                            // always visible beside it: a percentage from three answers
                            // is not evidence, so BOTH terms are on screen rather than
                            // in a tooltip nobody opens. The denominator alone was not
                            // enough — "70%/100" made a reader divide to recover the 70
                            // families it stood for, and the summary table above has
                            // listed yes and no outright since it was written.
                            color:
                              q.percent_yes >= 80
                                ? "var(--good)"
                                : q.percent_yes >= 50
                                  ? "var(--warning-ink)"
                                  : "var(--critical)",
                          }}
                        >
                          {q.percent_yes}%
                        </span>
                        <span
                          className="tnum ml-1 text-[11px]"
                          style={{ color: "var(--text-muted)" }}
                          title={`${q.yes} of ${q.answered} answered yes${
                            q.no_answer ? `, ${q.no_answer} did not answer this question` : ""
                          }`}
                        >
                          {q.yes}/{q.answered}
                        </span>
                      </>
                    )}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

/** Did we reach the number, and on which try. */

function TrackPlayer({ sessionId, track, label }) {
  const [src, setSrc] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);

  // Re-fetched per call, and the blob URL released when the panel moves on — without
  // the revoke, every call you listen to stays in memory for the life of the tab.
  useEffect(() => {
    if (!sessionId) {
      setSrc(null);
      setError(null);
      return undefined;
    }
    let url = null;
    let cancelled = false;
    setLoading(true);
    setError(null);
    const q = track ? `?track=${encodeURIComponent(track)}` : "";
    fetchBlobUrl(`/api/calls/${encodeURIComponent(sessionId)}/recording${q}`)
      .then((blobUrl) => {
        url = blobUrl;
        if (cancelled) {
          URL.revokeObjectURL(blobUrl);
          return;
        }
        setSrc(blobUrl);
      })
      .catch((e) => !cancelled && setError(e.message || "Could not load the recording"))
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
      if (url) URL.revokeObjectURL(url);
    };
  }, [sessionId, track]);

  return (
    <div>
      {label && (
        <div className="mb-1 text-[12px]" style={{ color: "var(--text-muted)" }}>
          {label}
        </div>
      )}
      {loading && <Skeleton className="h-10" />}
      {error && (
        <div className="text-[13px]" style={{ color: "var(--text-muted)" }}>
          {error}
        </div>
      )}
      {src && (
        /* The browser's own controls: a custom transport would be a lot of code to
           reimplement seeking and volume for no gain. Opus in Ogg plays in Chrome,
           Firefox, Edge and Safari 15+. */
        <audio controls preload="metadata" src={src} className="w-full" />
      )}
    </div>
  );
}

function Recording({ sessionId, available, tracks }) {
  // One player per published track. From 2026-10-23 a call is recorded per participant
  // rather than as a single mix — the family's side and the assistant's — because the
  // room composite that produced one file was rendered in a headless browser that
  // failed on about one call in ten. Earlier calls still resolve as the single
  // "Full call" they were recorded as.
  //
  // `tracks` missing with `available` true means an older API: fall back to one
  // unlabelled player, which is exactly what that backend serves.
  const list =
    tracks && tracks.length ? tracks : available ? [{ track: "", label: "" }] : [];

  // Nothing to offer: a call that never connected, or one from before recording was on.
  if (!list.length) return null;

  return (
    <div className="mt-4">
      <div
        className="mb-2 text-[11px] font-medium uppercase tracking-wider"
        style={{ color: "var(--text-muted)" }}
      >
        {list.length > 1 ? "Recording — both sides" : "Recording"}
      </div>
      <div className="flex flex-col gap-3">
        {list.map((t) => (
          <TrackPlayer
            key={t.track || "only"}
            sessionId={sessionId}
            track={t.track}
            label={list.length > 1 ? t.label : ""}
          />
        ))}
      </div>
    </div>
  );
}

function ConnectionBadge({ connection, attempt }) {
  const answered = connection === "Answered";
  return (
    <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
      <Badge tone={answered ? "good" : "critical"}>{connection || "—"}</Badge>
      {/* On every row, not only the retries: the table lists one row per attempt, so
          without a marker on the first call "no marker" is a convention the reader has
          to work out. The tooltip has to follow the outcome — 1,345 of these rows are a
          second attempt that still did not connect, and they used to read "Connected on
          attempt 2". */}
      <span
        className="tnum text-[11px]"
        style={{ color: "var(--text-muted)" }}
        title={
          answered
            ? `Reached on attempt ${attempt}`
            : `Attempt ${attempt} — still not reached`
        }
      >
        try {attempt}
      </span>
    </span>
  );
}

/** What the caller pressed. Only meaningful once the call was answered. */
function InputBadge({ input, connected }) {
  if (!connected) {
    return <span className="text-[13px]" style={{ color: "var(--text-muted)" }}>{input || "—"}</span>;
  }
  const tone =
    input === "Satisfied" ? "good"
    : input === "Dissatisfied" ? "critical"
    : input === "Hung up" ? "warning"
    : undefined;
  return <Badge tone={tone}>{input || "\u2014"}</Badge>;
}

/** "1.77" minutes is not a thing anyone says out loud. Render it as 1m 46s. */
function formatDuration(minutes) {
  const total = Math.round((Number(minutes) || 0) * 60);
  if (total <= 0) return "0s";
  const m = Math.floor(total / 60);
  const s = total % 60;
  if (!m) return `${s}s`;
  return s ? `${m}m ${s}s` : `${m}m`;
}

/** Rupees, the currency the costing conversation actually happens in. */
function pkr(value) {
  const n = Number(value) || 0;
  return `Rs ${n.toLocaleString("en-PK", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

/** Today as YYYY-MM-DD in Pakistan, so the pickers cannot run past the current day. */
const pkToday = () => new Date().toLocaleDateString("en-CA", { timeZone: PK_TIME_ZONE });

export default function Calls({ filters, campaign = "ai" }) {
  // The campaign is the page, not a filter — App.jsx passes it per route, and the route
  // change remounts this component, so none of the state below leaks between the two.
  const [query, setQuery] = useState({ search: "", status: "", caller_input: "", category: "", er: "", days: null, date_from: "", date_to: "", batches: [], latest_only: false });
  const [debounced, setDebounced] = useState("");
  const [page, setPage] = useState(1);
  const [data, setData] = useState(null);
  const [selected, setSelected] = useState(null);
  const [downloading, setDownloading] = useState(false);
  const [surveyStats, setSurveyStats] = useState(null);

  // Three campaigns, and the distinctions the table needs are not the same as the
  // campaign names. A hybrid call has four keypresses LIKE a survey and an AI
  // conversation with a cost LIKE a feedback call, so neither flag alone describes it.
  const survey = campaign === "robocall";
  // Either voice stack. Both collect the same four answers and the same complaint, so
  // everything below this line treats them identically — only the costing differs, and
  // that is the server's business.
  const hybrid =
    campaign === "hybrid" ||
    campaign === "hybrid_uplift" ||
    campaign === "hybrid_realtime";
  // Has four answers and a drop-off curve to report.
  const hasAnswers = survey || hybrid;
  // Has model time, a model cost and a complaint to categorise.
  const hasAi = !survey;
  // The server owns the column order for each campaign; COLUMNS is only the fallback
  // for the first paint, before /filters has answered.
  const columns = filters?.columns?.[campaign] || COLUMNS;
  // Named by the server, so the question list lives in exactly one place.
  const answerColumns = new Set(filters?.answer_columns || []);

  // Debounce the search box so each keystroke isn't a round trip.
  useEffect(() => {
    const t = setTimeout(() => setDebounced(query.search), 300);
    return () => clearTimeout(t);
  }, [query.search]);

  useEffect(() => setPage(1), [debounced, query.status, query.caller_input, query.category, query.er, query.date_from, query.date_to, query.batches, query.latest_only]);

  useEffect(() => {
    let cancelled = false;
    setData(null);
    api
      .calls({ ...query, campaign, search: debounced, page, limit: 25 })
      .then((d) => !cancelled && setData(d))
      .catch(() => !cancelled && setData({ items: [], total: 0, pages: 1 }));
    return () => {
      cancelled = true;
    };
  }, [debounced, query.status, query.caller_input, query.category, query.er, query.days, query.date_from, query.date_to, query.batches, query.latest_only, page]);

  // Per-question results, fetched only in survey mode — the feedback view has no use
  // for them and should not pay for the query.
  useEffect(() => {
    if (!hasAnswers) {
      setSurveyStats(null);
      return undefined;
    }
    let cancelled = false;
    setSurveyStats(null);
    api
      .surveyStats({ er: query.er, days: query.days, batches: query.batches, campaign })
      .then((d) => !cancelled && setSurveyStats(d))
      .catch(() => !cancelled && setSurveyStats(null));
    return () => {
      cancelled = true;
    };
  }, [hasAnswers, campaign, query.er, query.days, query.batches]);

  const set = (key) => (value) => setQuery((q) => ({ ...q, [key]: value }));

  async function download() {
    setDownloading(true);
    try {
      await api.download({ ...query, campaign, search: debounced });
    } finally {
      setDownloading(false);
    }
  }

  return (
    <div className="flex flex-col gap-5">
      <Card>
        <div className="flex flex-wrap items-end gap-3">
          <div className="min-w-[230px] flex-1">
            <Field label="Search">
              <Input
                value={query.search}
                onChange={(e) => set("search")(e.target.value)}
                placeholder="Patient name, MR number, phone, remarks…"
              />
            </Field>
          </div>

          <Select label="Status" value={query.status} onChange={set("status")} options={filters?.statuses || []} />
          {/* Input describes ONE keypress, so it means nothing where there are four.
              Category describes a complaint, which the hybrid campaign does have — so
              these two are offered separately rather than as a pair. Offering either
              where it does not apply filters every row away and looks like missing
              data. */}
          {!hasAnswers && (
            <Select label="Input" value={query.caller_input} onChange={set("caller_input")} options={filters?.inputs || []} />
          )}
          {hasAi && (
            <Select label="Category" value={query.category} onChange={set("category")} options={filters?.categories || []} />
          )}
          <Select label="ER" value={query.er} onChange={set("er")} options={filters?.ers || []} />
          <MultiSelect
            label="Upload"
            value={query.batches}
            onChange={set("batches")}
            options={filters?.batches || []}
            allLabel="All uploads"
          />

          <Field label="From">
            <Input
              type="date"
              value={query.date_from}
              max={query.date_to || pkToday()}
              onChange={(e) => set("date_from")(e.target.value)}
            />
          </Field>
          <Field label="To">
            <Input
              type="date"
              value={query.date_to}
              min={query.date_from}
              max={pkToday()}
              onChange={(e) => set("date_to")(e.target.value)}
            />
          </Field>

          <Button variant="primary" onClick={download} disabled={downloading}>
            {downloading ? "Preparing…" : "↓ Export Excel"}
          </Button>
        </div>

        {/* On its own row because it changes what a row *is*, rather than which rows
            are shown — and because the export follows it, so it has to be visible
            rather than tucked in among the dropdowns. */}
        <div
          className="mt-4 flex flex-wrap items-center gap-x-4 gap-y-2 border-t pt-4"
          style={{ borderColor: "var(--border)" }}
        >
          <Segmented
            label="Rows"
            value={query.latest_only}
            onChange={set("latest_only")}
            options={[
              { label: "Every attempt", value: false },
              { label: "Latest per number", value: true },
            ]}
          />
          <span className="text-[12.5px]" style={{ color: "var(--text-muted)" }}>
            {query.latest_only
              ? "One row per phone number — the most recent call to it, earlier tries hidden."
              : "One row per dial, so a number called twice appears twice."}
          </span>
        </div>
      </Card>

      {hasAnswers && <SurveySummary stats={surveyStats} />}
      {hasAnswers && <SurveyByEr stats={surveyStats} />}

      <Card
        title={`${query.latest_only ? "Numbers called" : survey ? "Survey calls" : "Call records"}${data ? ` · ${data.total}` : ""}`}
        subtitle={
          query.latest_only
            ? "One row per number, showing its latest call — newest first"
            : survey
              ? "One row per call, with each question's answer — newest first"
              : "The foundation reporting format, newest first"
        }
      >
        {!data ? (
          <div className="flex flex-col gap-2">
            {Array.from({ length: 8 }).map((_, i) => <Skeleton key={i} className="h-11" />)}
          </div>
        ) : data.items.length === 0 ? (
          <EmptyState title="No calls match these filters" hint="Try widening the period or clearing a filter." />
        ) : (
          <div className="-mx-5 overflow-x-auto">
            <table className="w-full text-[13px]">
              <thead>
                <tr style={{ borderBottom: "1px solid var(--border)" }}>
                  {/* Two columns, not one. "Answered" and "Silent" are different
                      questions: the first is whether the number is reachable, the
                      second is whether the family engaged. Merged, a silent answer
                      looked the same as a dead number. */}
                  <th className="px-3 py-2.5 text-left font-medium whitespace-nowrap" style={{ color: "var(--text-muted)" }}>Status</th>
                  {/* A pure survey has no single keypress, no model time and no AI
                      cost. A hybrid call has no single keypress either, but it does have
                      the other two on the calls that reached a conversation. */}
                  {!hasAnswers && (
                    <th className="px-3 py-2.5 text-left font-medium whitespace-nowrap" style={{ color: "var(--text-muted)" }}>Input</th>
                  )}
                  {hasAi && (
                    <>
                      <th className="px-3 py-2.5 text-left font-medium whitespace-nowrap" style={{ color: "var(--text-muted)" }}>AI time</th>
                      <th className="px-3 py-2.5 text-left font-medium whitespace-nowrap" style={{ color: "var(--text-muted)" }}>Cost</th>
                    </>
                  )}
                  {columns.map((c) => (
                    <th key={c} className="px-3 py-2.5 text-left font-medium whitespace-nowrap" style={{ color: "var(--text-muted)" }}>
                      {c}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.items.map((row) => (
                  <tr
                    key={row.id}
                    onClick={() => setSelected(row.session_id)}
                    className="cursor-pointer transition-colors hover:brightness-[0.98]"
                    style={{ borderBottom: "1px solid var(--border)" }}
                  >
                    <td className="px-3 py-2.5 whitespace-nowrap">
                      <ConnectionBadge connection={row.connection} attempt={row.attempt} />
                    </td>
                    {/* Mirrors the header's split exactly. These two conditions drifting
                        apart shifts every cell one column left of its heading. */}
                    {!hasAnswers && (
                      <td className="px-3 py-2.5 whitespace-nowrap">
                        <InputBadge input={row.caller_input} connected={row.connection === "Answered"} />
                      </td>
                    )}
                    {hasAi && (
                      <>
                        <td
                          className="tnum px-3 py-2.5 whitespace-nowrap"
                          style={{ color: row.ai_minutes ? "var(--text-primary)" : "var(--text-muted)" }}
                          title={row.ai_engaged ? "Minutes spent with the AI" : "IVR only — no AI, no model cost"}
                        >
                          {row.ai_engaged ? formatDuration(row.ai_minutes) : "—"}
                        </td>
                        <td
                          className="tnum px-3 py-2.5 whitespace-nowrap"
                          style={{ color: row.cost_pkr ? "var(--text-primary)" : "var(--text-muted)" }}
                          title={
                            row.cost_pkr_breakdown
                              ? `carrier ${row.cost_pkr_breakdown.carrier} + menu ${row.cost_pkr_breakdown.ivr} + AI ${row.cost_pkr_breakdown.ai}`
                              : ""
                          }
                        >
                          {row.connection === "Answered" ? pkr(row.cost_pkr) : "—"}
                        </td>
                      </>
                    )}
                    {columns.map((c) => (
                      <td
                        key={c}
                        className={`px-3 py-2.5 ${c === "Remarks" ? "max-w-[280px] truncate" : "whitespace-nowrap"} ${
                          ["Phone Number", "MR Number", "Received Time", "Questions Answered"].includes(c) ? "tnum" : ""
                        }`}
                        style={{ color: row.report[c] ? "var(--text-primary)" : "var(--text-muted)" }}
                        title={row.report[c] || ""}
                      >
                        {c === "Received Time" ? (
                          formatWhen(row.report[c])
                        ) : answerColumns.has(c) ? (
                          <AnswerCell value={row.report[c]} />
                        ) : (
                          row.report[c] || "—"
                        )}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {data && (
          <Pagination
            page={data.page}
            pages={data.pages}
            total={data.total}
            onPage={setPage}
            unit={query.latest_only ? "numbers" : "calls"}
          />
        )}
      </Card>

      {selected && <CallDetail sessionId={selected} onClose={() => setSelected(null)} />}
    </div>
  );
}

function CallDetail({ sessionId, onClose }) {
  const [call, setCall] = useState(null);

  useEffect(() => {
    setCall(null);
    api.call(sessionId).then(setCall).catch(() => setCall(false));
  }, [sessionId]);

  useEffect(() => {
    const onKey = (e) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  // Portalled to <body> on purpose. App.jsx wraps every page in .animate-in, which
  // animates `transform` — and a transformed ancestor becomes the containing block for
  // position:fixed. Rendered in place, this drawer anchored to the centred, max-width
  // <main> and slid out of the page gutter instead of the edge of the screen.
  return createPortal(
    <div className="fixed inset-0 z-50 flex justify-end" style={{ background: "rgba(11,11,11,0.35)" }} onClick={onClose}>
      {/* The panel itself never scrolls. It is a flex column of three parts: a fixed
          header, a fixed report block, and a transcript that scrolls on its own. The
          previous version put overflow-y-auto on the whole aside, so a long transcript
          dragged the header and the report off-screen together. */}
      <aside
        className="animate-in flex h-full w-full max-w-[560px] flex-col overflow-hidden border-l"
        style={{ background: "var(--surface)", borderColor: "var(--border)", boxShadow: "var(--shadow-lg)" }}
        onClick={(e) => e.stopPropagation()}
      >
        <header
          className="flex shrink-0 items-center justify-between border-b px-5 py-4"
          style={{ background: "var(--surface)", borderColor: "var(--border)" }}
        >
          <div>
            <h2 className="text-sm font-medium">Call detail</h2>
            <p className="tnum mt-0.5 text-xs" style={{ color: "var(--text-muted)" }}>{sessionId}</p>
          </div>
          <Button variant="ghost" onClick={onClose} aria-label="Close">✕</Button>
        </header>

        {call === null && <div className="flex flex-col gap-2 p-5">{Array.from({ length: 6 }).map((_, i) => <Skeleton key={i} className="h-10" />)}</div>}
        {call === false && <div className="p-5 text-sm" style={{ color: "var(--critical)" }}>Could not load this call.</div>}

        {call && (
          <>
            {/* Fixed upper block — stays visible while the transcript scrolls. */}
            <div className="shrink-0 border-b px-5 py-4" style={{ borderColor: "var(--border)" }}>
              <div className="mb-4 flex flex-wrap items-center gap-2">
                <ConnectionBadge connection={call.connection} attempt={call.attempt} />
                {call.campaign === "robocall" ? (
                  <Badge tone={call.answered_count === 4 ? "good" : call.answered_count ? "warning" : "neutral"}>
                    {call.answered_count} of 4 answered
                  </Badge>
                ) : (
                  <InputBadge input={call.caller_input} connected={call.connection === "Answered"} />
                )}
                <Badge tone="accent">{call.direction}</Badge>
                {call.patient_matched && <Badge tone="good">✓ patient matched</Badge>}
                {call.support_required && <Badge tone="critical">follow-up needed</Badge>}
              </div>

              <Recording
                sessionId={call.session_id}
                available={call.has_recording}
                tracks={call.recordings}
              />

              <dl className="grid grid-cols-[minmax(120px,auto)_1fr] gap-x-4 gap-y-1.5 text-[13px]">
                {/* The record's own columns, in its own order — a survey's report has
                    four answers where a feedback call has a remark and a category, and
                    this panel is opened from both. */}
                {Object.keys(call.report || {}).map((c) => (
                  <div key={c} className="contents">
                    <dt style={{ color: "var(--text-muted)" }}>{c}</dt>
                    <dd className={["Phone Number", "MR Number"].includes(c) ? "tnum" : ""} style={{ color: call.report[c] ? "var(--text-primary)" : "var(--text-muted)" }}>
                      {c === "Received Time" ? formatWhen(call.report[c]) : call.report[c] || "—"}
                    </dd>
                  </div>
                ))}
                <div className="contents">
                  <dt style={{ color: "var(--text-muted)" }}>Call length</dt>
                  <dd className="tnum">{formatDuration(call.duration_minutes)}</dd>
                </div>
                <div className="contents">
                  <dt style={{ color: "var(--text-muted)" }}>AI minutes</dt>
                  <dd className="tnum" title="Time with the model. The recorded menu is free.">
                    {call.ai_engaged ? formatDuration(call.ai_minutes) : "— (IVR only)"}
                  </dd>
                </div>
                <div className="contents">
                  <dt style={{ color: "var(--text-muted)" }}>Cost</dt>
                  <dd className="tnum font-medium">{pkr(call.cost_pkr)}</dd>
                </div>
                {call.cost_pkr_breakdown && (
                  <>
                    <div className="contents">
                      <dt className="pl-3" style={{ color: "var(--text-muted)" }}>· carrier</dt>
                      <dd className="tnum" style={{ color: "var(--text-muted)" }}>
                        {pkr(call.cost_pkr_breakdown.carrier)}
                      </dd>
                    </div>
                    <div className="contents">
                      <dt className="pl-3" style={{ color: "var(--text-muted)" }}>· menu</dt>
                      <dd className="tnum" style={{ color: "var(--text-muted)" }}>
                        {pkr(call.cost_pkr_breakdown.ivr)}
                      </dd>
                    </div>
                    <div className="contents">
                      <dt className="pl-3" style={{ color: "var(--text-muted)" }}>· AI</dt>
                      <dd className="tnum" style={{ color: "var(--text-muted)" }}>
                        {pkr(call.cost_pkr_breakdown.ai)}
                      </dd>
                    </div>
                  </>
                )}

              </dl>
            </div>

            {/* min-h-0 is what actually lets this scroll: without it the flex child
                grows to fit its content instead of clipping. */}
            <div className="flex min-h-0 flex-1 flex-col">
              <h3
                className="shrink-0 px-5 pb-2 pt-4 text-[11px] font-medium uppercase tracking-wider"
                style={{ color: "var(--text-muted)" }}
              >
                Transcript {call.transcript?.length ? `· ${call.transcript.length} turns` : ""}
              </h3>
              {call.transcript?.length ? (
                <div className="flex flex-1 flex-col gap-2 overflow-y-auto px-5 pb-5">
                  {call.transcript.map((turn, i) => (
                    <div
                      key={i}
                      className="shrink-0 rounded-lg px-3 py-2 text-[13px]"
                      style={{
                        background: turn.role === "assistant" ? "var(--accent-wash)" : "var(--surface-sunken)",
                        marginLeft: turn.role === "assistant" ? 0 : "1.5rem",
                      }}
                    >
                      <div className="mb-0.5 text-[10px] font-medium uppercase tracking-wider" style={{ color: "var(--text-muted)" }}>
                        {turn.role === "assistant" ? "Ayesha" : "Caller"}
                      </div>
                      <div className="whitespace-pre-wrap break-words" style={{ color: "var(--text-primary)" }}>{turn.text}</div>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="px-5 pb-5 text-[13px]" style={{ color: "var(--text-muted)" }}>
                  No transcript recorded for this call.
                </p>
              )}
            </div>
          </>
        )}
      </aside>
    </div>,
    document.body,
  );
}
