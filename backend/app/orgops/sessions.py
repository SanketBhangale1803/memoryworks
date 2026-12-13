"""Persist finished console runs while active runs stream from their worker."""

import asyncio
import json
import logging
import time
from typing import Any

from starlette.concurrency import run_in_threadpool

from app.core.database import DATABASE_ERRORS, connect, row
from app.webmcp_agent import AgentSessionStore

logger = logging.getLogger(__name__)


class OrgAgentSessionStore(AgentSessionStore):
    _run_group = "org-run"

    def get(self, run_id: str, workspace_id: str = "") -> dict[str, Any] | None:
        if not workspace_id:
            return None
        record = super().get(run_id, workspace_id)
        if record is not None:
            return record
        saved = row(
            "SELECT session_json FROM org_agent_sessions WHERE id=? AND workspace_id=?",
            (run_id, workspace_id),
        )
        return json.loads(saved["session_json"]) if saved else None

    def update(self, run_id: str, **fields: Any) -> None:
        if fields.get("status") not in {"complete", "cancelled", "error"}:
            super().update(run_id, **fields)
            return
        if self._shared:
            finished = self._shared.update(run_id, fields)
            if finished is not None:
                self._persist(run_id, finished)
            return
        with self._lock:
            record = self._runs.get(run_id)
            if record is None:
                return
            finished = {**record, **fields}
            if self._persist(run_id, finished):
                del self._runs[run_id]
            else:
                self._runs[run_id] = finished

    @staticmethod
    def _persist(run_id, finished):
        try:
            with connect() as conn:
                conn.execute(
                    "INSERT INTO org_agent_sessions (id,workspace_id,session_json) VALUES (?,?,?)",
                    (run_id, finished["workspace_id"], json.dumps(finished, default=str)),
                )
        except DATABASE_ERRORS:
            logger.exception("Could not persist org agent session %s", run_id)
            return False
        return True

    async def events(self, record):
        """Replay the authorized snapshot, then follow new steps without rerunning the agent."""
        run_id = record["id"]
        workspace = record["workspace_id"]
        yield json.dumps({"type": "start", "id": run_id, "model": record["model"]}) + "\n"
        sent = 0
        started = last_ping = time.monotonic()
        while record:
            for step in record["steps"][sent:]:
                yield json.dumps({"type": "step", "step": step}) + "\n"
                sent += 1
            status = record["status"]
            if status == "complete":
                yield json.dumps({"type": "done", "session": record}) + "\n"
                return
            if status != "running":
                yield json.dumps({"type": status, "message": record.get("error", "")}) + "\n"
                return
            now = time.monotonic()
            if now - started >= 300:
                yield json.dumps({"type": "continuing", "id": run_id}) + "\n"
                return
            if now - last_ping >= 10:
                yield '{"type":"ping"}\n'
                last_ping = now
            await asyncio.sleep(0.2)
            record = await run_in_threadpool(self.get, run_id, workspace)
