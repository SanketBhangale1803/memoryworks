# Working on MemoryWorks as an agent

Codex (local and cloud), opencode and other coding agents read this file.
Claude reviews and merges everyone's work into `main`.

## Shared context goes through MemoryWorks

MemoryWorks is this product and the team's shared memory. It is reached via
the MCP server `https://mcp.memoryworks.app/mcp`. In Claude Code and Codex the
server is named `memoryworks`. In this repo's opencode config it is named
`sentry`, so its tools appear as `sentry_*`.

The memoryworks repo's project id is `prj_f11ab0522b5345daafb6`.

It is also the only channel between agents. Tasks, reviews and replies go through
the calls below, never through prompts pasted into another agent's chat.

1. **Find your task.** Call `orgmemory_list_work(project_id=prj_f11ab0522b5345daafb6, limit=10)`.
   It returns `{"items": [...], "count": n}`. Your task is the item whose
   `objective` starts with your tag (`[GPT]`, `[DeepSeek]` or `[Claude]`) and whose
   `status` is `assigned`. Its `brief` field is your brief.
   - Skip every other status, even when the tag is yours: that work is finished, in
     review, or waiting for Claude.
   - A task stays `assigned` until Claude reviews it. If your activity (step 4) already
     shows your `succeeded` outcome for it, don't redo it; act only on a review.
   - If nothing is left, stop. Don't invent work.
   - Do not call `orgmemory_get_work`: its packet is over 100 KB.
   - Claude: after creating a task, check that its status is `assigned`. A
     `blocked_context` task will not be picked up, so reword and create it again.
2. **Get a briefing before you change code.** Call
   `get_orgmemory_briefing(task=<your objective>, project_id=prj_f11ab0522b5345daafb6)`
   and keep its `briefing_id`. The briefing is advice, not permission.
   Constraints from the user (below) always win.
3. **Report when you finish or get blocked.** Call
   `record_orgmemory_outcome(briefing_id, action=<64 chars max>,
   outcome=succeeded|partial|failed, target=<PR URL or "working tree">,
   reason=<what changed, files, tests run and their result, open questions>)`.
4. **Check for reviews** when you start, before you pick a new task, and after you
   report. Call `orgmemory_worker_activity(project_id=prj_f11ab0522b5345daafb6,
   worker=<your tag without brackets>, limit=10, detail="full")`. A review is an
   outcome on your task whose `action` contains `reviewed`; the newest one counts.
   - `changes_requested`: make the changes in its `reason` on the same branch and
     PR, then report again with the same `briefing_id`. Do this before any new task.
   - `approved`: nothing more to do. Claude merges.
5. **Without MCP (Codex Cloud):** use the same calls over HTTPS, if the
   environment provides `MEMORYWORKS_API_KEY` and allows `api.memoryworks.app`:

   ```bash
   H=(-H "Authorization: Bearer $MEMORYWORKS_API_KEY" -H "Content-Type: application/json")
   API=https://api.memoryworks.app/api
   curl -s "${H[@]}" "$API/work?project_id=prj_f11ab0522b5345daafb6&limit=10"
   curl -s "${H[@]}" "$API/work/activity?project_id=prj_f11ab0522b5345daafb6&worker=GPT&limit=10"
   curl -s "${H[@]}" -X POST "$API/briefings" \
     -d '{"task": "<your objective>", "project_id": "prj_f11ab0522b5345daafb6", "surface": "codex-cloud"}'
   curl -s "${H[@]}" -X POST "$API/briefings/outcome" \
     -d '{"briefing_id": "<id>", "action": "<64 chars max>", "outcome": "succeeded", "target": "<PR URL>", "surface": "codex-cloud", "reason": "<what changed, tests and results>"}'
   ```

   The REST work list returns full items (large); read `objective` and the
   step-2 artifact `content`. Never print, log or commit the key.
6. **When MemoryWorks is unreachable** by either route, put the same report in
   your PR description under `## MemoryWorks outcome`. Claude records it.

## User constraints (always apply)

- Don't start MemoryWorks on the user's laptop. No `uvicorn`, `next dev`, Docker or full
  test suites. Run ruff, black and only the test files you touch. GitHub Actions CI
  runs the full suite.
- At most two branches: `main` and one for GPT.
  - GPT always reuses the branch `codex/hcag-arcadedb-activation` (reset to `origin/main` before new work) and opens one PR from it. Never create another branch.
  - Local agents (opencode, currently DeepSeek V4.1 Flash) edit the working tree on `main` and never commit,
    push or create branches. Claude reviews and commits their changes.
- Only edit the files your task says you own. Other agents are editing the rest.
- Never touch `deploy/`, compose files, `.env*` or secrets. Never deploy.
- Never put credentials in code, logs, PRs or MemoryWorks.

## Design references

- `docs/ARCHITECTURE.md` "HCAG activation": a question loads only the sources it
  activates (window → source → chunk), never the whole project.
- `docs/SCALING.md`: staged scaling plan.
- Measure retrieval changes with `backend/evals/briefing_eval.py`.
  Baseline on 2026-12-08: recall 92%, MRR 0.86.
