"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import Page from "@/components/Page";
import { api, reportApiFailure } from "@/lib/api";
import { safeExternalHref } from "@/lib/safeUrl";

/* What the team actually did, in one place.
 *
 * Memory Work records an objective and its status; the outcome ledger records
 * what a worker reported after a briefing. Both are written while people work,
 * so this page only reads them back — it never infers activity from documents
 * that merely mention a name. The worker filter chips and the per-worker counts
 * come from the same rows, which is why the backend, not this page, owns the
 * matching rules.
 */

type WorkerCount = {
  worker: string;
  succeeded: number;
  partial: number;
  failed: number;
  open_work: number;
};

type LatestEvent = {
  summary: string;
  event_type?: string;
  created_at?: string;
};

type WorkEntry = {
  kind: "work";
  id: string;
  project_id: string;
  objective: string;
  status: string;
  worker: string;
  workers: string[];
  updated_at: string;
  latest_event: LatestEvent | null;
};

type OutcomeEntry = {
  kind: "outcome";
  id: string;
  project_id: string;
  task: string;
  action: string;
  outcome: string;
  reason: string;
  target: string;
  actor: string;
  workers: string[];
  observed_at: string;
};

type ActivityEntry = WorkEntry | OutcomeEntry;

type ActivityFeed = {
  worker: string;
  since: string;
  limit: number;
  offset: number;
  count: number;
  total: number;
  has_more: boolean;
  workers: WorkerCount[];
  items: ActivityEntry[];
};

const PAGE_SIZE = 100;

const STATUS_TONE: Record<string, string> = {
  completed: "success",
  succeeded: "success",
  partial: "warning",
  failed: "danger",
  cancelled: "danger",
  rejected: "danger",
  post_failed: "danger",
  in_review: "info",
  ready_for_worker: "info",
  posting: "info",
  assigned: "info",
  waiting: "warning",
};

function stamp(entry: ActivityEntry) {
  return entry.kind === "work" ? entry.updated_at : entry.observed_at;
}

function asDate(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? undefined : date;
}

function localDayKey(date: Date) {
  return [
    date.getFullYear(),
    String(date.getMonth() + 1).padStart(2, "0"),
    String(date.getDate()).padStart(2, "0"),
  ].join("-");
}

function dayKey(entry: ActivityEntry) {
  const date = asDate(stamp(entry));
  return date ? localDayKey(date) : "unknown";
}

function dayLabel(key: string) {
  if (key === "unknown") return "Date unknown";
  const date = new Date(`${key}T00:00:00`);
  const today = new Date();
  const yesterday = new Date();
  yesterday.setDate(today.getDate() - 1);
  if (key === localDayKey(today)) return "Today";
  if (key === localDayKey(yesterday)) return "Yesterday";
  return new Intl.DateTimeFormat("en", {
    weekday: "long",
    month: "short",
    day: "numeric",
  }).format(date);
}

function timeLabel(entry: ActivityEntry) {
  const date = asDate(stamp(entry));
  if (!date) return "—";
  return new Intl.DateTimeFormat("en", { hour: "numeric", minute: "2-digit" }).format(date);
}

function statusOf(entry: ActivityEntry) {
  return entry.kind === "work" ? entry.status : entry.outcome;
}

function statusTone(entry: ActivityEntry) {
  return STATUS_TONE[statusOf(entry)] || "info";
}

function statusLabel(value: string) {
  return (value || "unknown").replaceAll("_", " ");
}

function mergeWorkers(current: string[], entries: WorkerCount[]) {
  const seen = new Set(current.map((name) => name.toLocaleLowerCase()));
  const merged = [...current];
  for (const entry of entries) {
    const key = entry.worker.toLocaleLowerCase();
    if (!entry.worker || seen.has(key)) continue;
    seen.add(key);
    merged.push(entry.worker);
  }
  return merged;
}

function Entry({ entry }: { entry: ActivityEntry }) {
  const owners = entry.workers?.length ? entry.workers.join(" · ") : "Unassigned";
  const target = entry.kind === "outcome" ? safeExternalHref(entry.target) : undefined;

  return (
    <article style={{ padding: "13px 0", borderTop: "1px solid var(--border)" }}>
      <div className="row" style={{ flexWrap: "wrap", gap: 8 }}>
        <span className={`badge ${statusTone(entry)}`}>{statusLabel(statusOf(entry))}</span>
        <span className="subtle">{timeLabel(entry)}</span>
        <span className="subtle">{entry.kind === "work" ? "Work item" : "Reported outcome"}</span>
      </div>
      <strong style={{ display: "block", marginTop: 7 }}>
        {entry.kind === "work" ? entry.objective : entry.task}
      </strong>
      <p className="subtle" style={{ marginTop: 4 }}>
        {owners}
        {entry.kind === "work"
          ? entry.worker && entry.worker !== owners
            ? ` · worker field: ${entry.worker}`
            : ""
          : entry.actor
            ? ` · reported by ${entry.actor}`
            : ""}
      </p>
      {entry.kind === "work" && entry.latest_event?.summary && (
        <p className="subtle" style={{ marginTop: 6 }}>
          Latest event: {entry.latest_event.summary}
        </p>
      )}
      {entry.kind === "outcome" && (
        <p className="subtle" style={{ marginTop: 6 }}>
          {[entry.action, entry.reason].filter(Boolean).join(" — ") ||
            "No action or reason recorded."}
          {target ? (
            <>
              {" · "}
              <a href={target} target="_blank" rel="noreferrer">
                Open target ↗
              </a>
            </>
          ) : entry.target ? (
            ` · ${entry.target}`
          ) : null}
        </p>
      )}
    </article>
  );
}

export default function TeamActivity() {
  const [feed, setFeed] = useState<ActivityFeed>();
  const [knownWorkers, setKnownWorkers] = useState<string[]>([]);
  const [worker, setWorker] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let live = true;
    setLoaded(false);
    setError("");
    const params = new URLSearchParams({ limit: String(PAGE_SIZE) });
    if (worker) params.set("worker", worker);
    api<ActivityFeed>(`/api/work/activity?${params.toString()}`)
      .then((next) => {
        if (!live) return;
        setFeed(next);
        setKnownWorkers((current) => mergeWorkers(current, next.workers || []));
      })
      .catch((exc) => {
        if (live) reportApiFailure(exc, setError);
      })
      .finally(() => {
        if (live) setLoaded(true);
      });
    return () => {
      live = false;
    };
  }, [worker]);

  const loadMore = useCallback(async () => {
    if (!feed || loadingMore) return;
    setLoadingMore(true);
    setError("");
    const params = new URLSearchParams({
      limit: String(PAGE_SIZE),
      offset: String(feed.items.length),
    });
    if (worker) params.set("worker", worker);
    try {
      const next = await api<ActivityFeed>(`/api/work/activity?${params.toString()}`);
      setFeed((current) =>
        current
          ? {
              ...next,
              items: [...current.items, ...next.items],
              count: current.items.length + next.items.length,
            }
          : next,
      );
      setKnownWorkers((current) => mergeWorkers(current, next.workers || []));
    } catch (exc) {
      reportApiFailure(exc, setError);
    } finally {
      setLoadingMore(false);
    }
  }, [feed, loadingMore, worker]);

  const selected = useMemo(() => {
    const needle = worker.toLocaleLowerCase();
    return feed?.workers?.find((entry) => entry.worker.toLocaleLowerCase() === needle);
  }, [feed, worker]);

  const days = useMemo(() => {
    const grouped = new Map<string, ActivityEntry[]>();
    for (const entry of feed?.items ?? []) {
      const key = dayKey(entry);
      const bucket = grouped.get(key);
      if (bucket) bucket.push(entry);
      else grouped.set(key, [entry]);
    }
    return [...grouped.entries()];
  }, [feed]);

  const empty = loaded && !error && feed && feed.items.length === 0;

  return (
    <Page
      title="Team activity"
      description="What every worker did, from assigned Memory Work to the outcomes they reported."
    >
      {error && <div className="notice error">{error}</div>}

      <div className="source-filters" role="tablist" aria-label="Filter activity by worker">
        <button
          type="button"
          role="tab"
          className={worker ? "" : "active"}
          aria-selected={!worker}
          onClick={() => setWorker("")}
        >
          All workers
        </button>
        {knownWorkers.map((name) => (
          <button
            key={name}
            type="button"
            role="tab"
            className={worker === name ? "active" : ""}
            aria-selected={worker === name}
            onClick={() => setWorker((current) => (current === name ? "" : name))}
          >
            {name}
          </button>
        ))}
      </div>

      <div className="row" style={{ justifyContent: "space-between", margin: "14px 0" }}>
        <p className="subtle" style={{ margin: 0 }}>
          {feed
            ? `${feed.total} event${feed.total === 1 ? "" : "s"}${
                worker ? ` for ${worker}` : ""
              }${feed.items.length < feed.total ? ` · showing ${feed.items.length}` : ""}`
            : loaded
              ? "No activity recorded yet."
              : "Loading team activity…"}
        </p>
        {selected && (
          <div className="row" style={{ flexWrap: "wrap", gap: 6 }}>
            <span className="badge success">{selected.succeeded} succeeded</span>
            <span className="badge warning">{selected.partial} partial</span>
            <span className="badge danger">{selected.failed} failed</span>
            <span className="badge info">{selected.open_work} open</span>
          </div>
        )}
      </div>

      {empty ? (
        <div className="card">
          <div className="empty">
            {worker
              ? `No recorded activity for ${worker} yet. Work items and reported outcomes appear here as soon as they are written.`
              : "No team activity yet. Assign Memory Work to a worker, or record an outcome after a briefing, and it appears here."}
          </div>
        </div>
      ) : !feed && !error ? (
        <div className="card">
          <div className="empty">Loading team activity…</div>
        </div>
      ) : (
        days.map(([key, entries]) => (
          <section className="card" key={key} style={{ marginBottom: 14 }}>
            <div className="panel-head">
              <div>
                <span className="panel-label">{dayLabel(key)}</span>
                <strong>
                  {entries.length} event{entries.length === 1 ? "" : "s"}
                </strong>
              </div>
            </div>
            <div className="panel-body" style={{ paddingTop: 4, paddingBottom: 8 }}>
              {entries.map((entry) => (
                <Entry key={`${entry.kind}-${entry.id}`} entry={entry} />
              ))}
            </div>
          </section>
        ))
      )}

      {feed?.has_more && (
        <div className="row" style={{ justifyContent: "center", marginTop: 16 }}>
          <button
            type="button"
            className="button secondary"
            onClick={loadMore}
            disabled={loadingMore}
          >
            {loadingMore ? "Loading…" : `Load more (${feed.total - feed.items.length} left)`}
          </button>
        </div>
      )}
    </Page>
  );
}
