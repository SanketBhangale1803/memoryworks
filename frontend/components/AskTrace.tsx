"use client";

import { useEffect, useState } from "react";
import MarkdownAnswer from "@/components/MarkdownAnswer";
import { API, ApiError, api, AnswerStopped, cancelStream } from "@/lib/api";

/* Ask mode, narrated.
 *
 * A sourced answer takes a few seconds: search, read, write, check. Behind a
 * silent spinner those seconds read as "stuck" — or worse, as a black box that
 * produced an answer from nowhere. So the server reports each stage as it
 * starts and the model's words as it writes them, and this renders both: the
 * trail of what happened, the model's thinking, and the answer forming.
 *
 * The draft is a preview. The answer that lands at the end is the one the
 * server checked against its sources, and it replaces the draft. */

export type TraceStep = { label: string; detail?: string; at: number };

export type Trace = {
  steps: TraceStep[];
  thinking: string;
  draft: string;
  started: number;
  ms?: number;
};

export type StreamEvent =
  | { type: "start"; id: string }
  | { type: "continuing"; id: string }
  | { type: "cancelled" }
  | { type: "step"; label: string; detail?: string }
  | { type: "text"; text: string }
  | { type: "thinking"; text: string }
  | { type: "draft_reset" }
  | { type: "done"; answer: unknown }
  | { type: "error"; message: string }
  | { type: "ping" };

export function emptyTrace(): Trace {
  return { steps: [], thinking: "", draft: "", started: Date.now() };
}

/* A proxy 502/504 is the connection being closed, not an application error
   with a useful body. Say what happened and what to try. */
export function askTransportMessage(status: number, detail = ""): string {
  const trimmed = detail.trim();
  if (trimmed && !/^Request failed \(\d+\)$/.test(trimmed)) return trimmed;
  if (status === 502 || status === 504) {
    return `The connection closed before MemoryWorks finished this answer (${status}). Ask again, or ask about one repository.`;
  }
  return trimmed || `Request failed (${status})`;
}

const SLOW_SOURCE_STEP = "Some connected sources were too slow";

export function slowSourceStep(trace: Trace): TraceStep | undefined {
  return trace.steps.find((step) => step.label === SLOW_SOURCE_STEP);
}

/* Fold one server event into the trace. Pure, so React state updates stay simple. */
export function applyEvent(trace: Trace, event: StreamEvent): Trace {
  switch (event.type) {
    case "step":
      return { ...trace, steps: [...trace.steps, { label: event.label, detail: event.detail, at: Date.now() }] };
    case "text":
      return { ...trace, draft: trace.draft + event.text };
    case "thinking":
      return { ...trace, thinking: trace.thinking + event.text };
    case "draft_reset":
      return { ...trace, draft: "", thinking: "" };
    default:
      return trace;
  }
}

/* An answer the server is still producing, read back by its id. The server
   finishes an answer even after the page that asked has gone (closed, reloaded,
   or a proxy cut the stream), so the page follows it here instead of failing. */
export type AnswerRun<T> = {
  id: string;
  status: "running" | "done" | "error" | "cancelled" | "lost";
  steps: { label: string; detail?: string }[];
  answer: T | null;
  error: string;
  note?: string;
};

/* Answers some caller is already following, so a page that comes back does not
   start a second poller for an answer its own request is still reading. */
const following = new Set<string>();

export function isFollowing(id: string) {
  return following.has(id);
}

export async function followAnswer<T>(
  id: string,
  onRun: (run: AnswerRun<T>) => void,
  signal?: AbortSignal,
): Promise<T> {
  following.add(id);
  try {
    for (;;) {
      if (signal?.aborted) throw new AnswerStopped();
      const run = await api<AnswerRun<T>>(`/api/ask/stream/${encodeURIComponent(id)}`, { signal }).catch(
        (error) => {
          if (signal?.aborted) throw new AnswerStopped();
          throw error;
        },
      );
      onRun(run);
      if (run.status === "done" && run.answer) return run.answer;
      if (run.status === "cancelled") throw new AnswerStopped();
      if (run.status !== "running") throw new Error(run.error || "MemoryWorks could not finish this answer.");
      await new Promise((resolve) => setTimeout(resolve, 2000));
    }
  } finally {
    following.delete(id);
  }
}

/* POST /api/ask/stream and report every event; resolves with the final answer.
   A server without the stream (an older deployment) gets the plain request.
   Aborting `signal` stops the answer on the server too and rejects with
   AnswerStopped. */
export async function streamAnswer<T>(
  body: unknown,
  onEvent: (event: StreamEvent) => void,
  signal?: AbortSignal,
  onStart?: (id: string) => void,
): Promise<T> {
  let answerId = "";
  let seenSteps = 0;
  /* Continue from the stored answer, reporting only the steps not yet shown. */
  const follow = () =>
    followAnswer<T>(
      answerId,
      (run) => {
        for (const step of run.steps.slice(seenSteps)) {
          onEvent({ type: "step", label: step.label, detail: step.detail });
        }
        seenSteps = Math.max(seenSteps, run.steps.length);
      },
      signal,
    );
  const stop = () => {
    if (answerId) cancelStream(`/api/ask/stream/${encodeURIComponent(answerId)}/cancel`);
  };
  signal?.addEventListener("abort", stop, { once: true });
  try {
    let response: Response;
    try {
      response = await fetch(`${API}/api/ask/stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        cache: "no-store",
        body: JSON.stringify(body),
        signal,
      });
    } catch {
      if (signal?.aborted) throw new AnswerStopped();
      throw new Error(`Cannot reach the MemoryWorks API at ${API}. Check that the backend is running and refresh the page.`);
    }
    if (response.status === 404 || response.status === 405) {
      return await api<T>("/api/ask", { method: "POST", body: JSON.stringify(body), signal });
    }
    if (!response.ok || !response.body) {
      const payload = await response.json().catch(() => ({} as { detail?: string }));
      throw new ApiError(
        askTransportMessage(response.status, payload.detail),
        response.status,
        "/api/ask/stream",
      );
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      let chunk: ReadableStreamReadResult<Uint8Array>;
      try {
        chunk = await reader.read();
      } catch {
        if (signal?.aborted) throw new AnswerStopped();
        // The browser says only "network error" when a proxy closes the stream.
        // The answer is still running on the server: follow it there.
        if (answerId) return await follow();
        throw new Error(
          "The connection closed while MemoryWorks was still answering. Ask again, or ask about one repository.",
        );
      }
      const { done, value } = chunk;
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let newline = buffer.indexOf("\n");
      while (newline !== -1) {
        const line = buffer.slice(0, newline).trim();
        buffer = buffer.slice(newline + 1);
        newline = buffer.indexOf("\n");
        if (!line) continue;
        let event: StreamEvent;
        try {
          event = JSON.parse(line);
        } catch {
          continue;
        }
        if (event.type === "continuing") return await follow();
        if (event.type === "step") seenSteps += 1;
        if (event.type === "start") {
          answerId = event.id;
          following.add(answerId);
          onStart?.(answerId);
          // Stop was pressed before the server said which answer this is.
          if (signal?.aborted) stop();
          continue;
        }
        if (event.type === "cancelled") throw new AnswerStopped();
        if (event.type === "done") return event.answer as T;
        if (event.type === "error") throw new Error(event.message || "MemoryWorks could not finish this answer.");
        onEvent(event);
      }
    }
    if (signal?.aborted) throw new AnswerStopped();
    if (answerId) return await follow();
    throw new Error(
      "The connection closed before MemoryWorks finished this answer. Ask again, or ask about one repository.",
    );
  } finally {
    signal?.removeEventListener("abort", stop);
    if (answerId) following.delete(answerId);
  }
}

/* Citations stream as [S3] and are resolved to source names only once the
   answer is final, so the preview hides them rather than showing raw markers. */
function withoutDraftCitations(text: string) {
  return text.replace(/\s*\[S\d+\]/g, "");
}

export function AskTrace({ trace, running, stalled = false }: { trace: Trace; running: boolean; stalled?: boolean }) {
  const [open, setOpen] = useState(running || stalled);
  // Open while it works, so the work is visible; folded once the answer lands.
  // A failed answer stays open on the step where it stopped.
  useEffect(() => setOpen(running || stalled), [running, stalled]);

  if (!trace.steps.length) return null;
  const current = trace.steps.at(-1)!;
  const seconds = ((trace.ms ?? Date.now() - trace.started) / 1000).toFixed(1);
  const thinking = trace.thinking.trim();
  const gap = slowSourceStep(trace);

  return (
    <div className={`ws-steps ask ${open ? "open" : ""}`}>
      <button type="button" onClick={() => setOpen((value) => !value)} aria-expanded={open}>
        {running ? (
          <>
            <span className="ws-working-dots" aria-hidden="true"><i /><i /><i /></span>
            {current.label}…
          </>
        ) : stalled ? (
          <>
            Stopped at: {current.label}
            <small>{seconds}s</small>
          </>
        ) : (
          <>
            Worked through {trace.steps.length} step{trace.steps.length === 1 ? "" : "s"}
            <small>{seconds}s</small>
          </>
        )}
        <em aria-hidden="true">{open ? "▴" : "▾"}</em>
      </button>
      {open && (
        <ol aria-live="polite">
          {trace.steps.map((step, index) => {
            const last = index === trace.steps.length - 1;
            return (
              <li key={`${step.label}-${index}`} className={running && last ? "running" : "done"}>
                <strong>{step.label}</strong>
                {step.detail && <p>{step.detail}</p>}
                {last && thinking && (
                  <p className="ws-step-thought">{running ? thinking.slice(-600) : thinking}</p>
                )}
              </li>
            );
          })}
        </ol>
      )}
      {gap && !running && (
        <p className="ws-source-gap">{gap.detail || gap.label}</p>
      )}
    </div>
  );
}

/* The answer as it is being written, or as far as it got before Stop. */
export function LiveDraft({ text, writing = true }: { text: string; writing?: boolean }) {
  if (!text.trim()) return null;
  return (
    <div className="ws-answer">
      <div className={`ws-reply ws-draft ${writing ? "" : "stopped"}`} aria-live="off">
        <MarkdownAnswer>{withoutDraftCitations(text)}</MarkdownAnswer>
        {writing && <span className="ws-caret" aria-hidden="true" />}
      </div>
    </div>
  );
}
