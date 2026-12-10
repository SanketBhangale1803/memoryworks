from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from app.auth import ConnectorSecrets
from app.auth.vault import access_expired, expires_at_from
from app.connectors.base import (
    Connector,
    ConnectorAccount,
    ConnectorCapabilityError,
    ConnectorHealth,
    ConnectorManifest,
    ConnectorResource,
    ConnectorTool,
    DataPolicy,
    ExecutionMode,
    OAuthConfig,
    RateLimitPolicy,
    RetryPolicy,
    SyncBatch,
    SyncOperation,
    SyncRecord,
    ToolKind,
    WebhookEvent,
    WebhookRequest,
    WebhookSubscription,
)
from app.connectors.sync import ConnectorRateLimiter
from app.core.config import settings

from .signals import (
    _SignalProducerUnavailable,
    _SignalThrottle,
    github_repository_slug,
    poll_signals,
)

_GITHUB_MANIFEST = ConnectorManifest(
    id="github",
    name="GitHub",
    icon="github",
    version="1.0.0",
    execution_mode=ExecutionMode.CLOUD,
    oauth=OAuthConfig(
        authorization_url="https://github.com/login/oauth/authorize",
        token_url="https://github.com/login/oauth/access_token",
        scopes=("repo", "read:org", "read:user", "user:email"),
        pkce_required=True,
    ),
    resources=(
        ConnectorResource("repository", "Repositories"),
        ConnectorResource("commit", "Commits"),
        ConnectorResource("issue", "Issues"),
        ConnectorResource("pull_request", "Pull requests"),
    ),
    tools=(
        ConnectorTool(
            "list_repositories",
            "List repositories visible to the delegated GitHub user.",
            ToolKind.READ,
        ),
        ConnectorTool(
            "get_repository",
            "Get repository metadata visible to the delegated GitHub user.",
            ToolKind.READ,
        ),
        ConnectorTool(
            "search_issues",
            "Search issues visible to the delegated GitHub user.",
            ToolKind.READ,
        ),
    ),
    webhooks=(
        WebhookSubscription("push", "Repository push", "x-hub-signature-256"),
        WebhookSubscription("pull_request", "Pull request change", "x-hub-signature-256"),
        WebhookSubscription("issues", "Issue change", "x-hub-signature-256"),
        WebhookSubscription("check_run", "Check run terminal state", "x-hub-signature-256"),
        WebhookSubscription("workflow_run", "Workflow run terminal state", "x-hub-signature-256"),
        WebhookSubscription("deployment_status", "Deployment status change", "x-hub-signature-256"),
        WebhookSubscription(
            "pull_request_review", "Pull request review submitted", "x-hub-signature-256"
        ),
    ),
    rate_limit=RateLimitPolicy(requests=4_500, window_seconds=3_600, burst=20),
    retry=RetryPolicy(max_attempts=6, base_delay_seconds=2, max_delay_seconds=300),
    data_policy=DataPolicy(
        residency="MemoryWorks workspace region",
        retention="Until source disconnect or workspace retention policy",
    ),
    package="orgmemory.connector.github",
)
GITHUB_MANIFEST = replace(_GITHUB_MANIFEST, signature=_GITHUB_MANIFEST.digest())

# Process-local pacing for signal polling reads, keyed by delegated
# workspace/user. Manifest hourly policy plus a 2/second burst ceiling; the
# worker never sleeps out a quota window (see _signal_api).
_SIGNAL_LIMITER = ConnectorRateLimiter()
_SIGNAL_HOURLY_REQUESTS = 4_500
_SIGNAL_HOURLY_WINDOW = 3_600
_SIGNAL_BURST_REQUESTS = 2
_SIGNAL_BURST_WINDOW = 1


class GitHubConnector(Connector):
    manifest = GITHUB_MANIFEST

    def __init__(self, secrets: ConnectorSecrets | None = None):
        self.secrets = secrets or ConnectorSecrets()

    def token(self) -> str | None:
        account = self.secrets.account("github")
        if account and account.access_token:
            # GitHub App user tokens last eight hours; OAuth App tokens never
            # expire and carry no expiry, so this only fires for the former.
            if access_expired(account):
                return self._renew() or account.access_token
            return account.access_token
        return settings.github_token if not self.secrets.workspace_id else None

    def _renew(self) -> str | None:
        if not self.secrets.workspace_id or not self.secrets.user_id:
            return None
        renewed = self.secrets.renew("github", _refresh_exchange)
        return renewed.access_token if renewed else None

    def connection_statuses(self) -> list[dict[str, Any]]:
        return self.secrets.status(self.manifest.id)

    def oauth_configured(self) -> bool:
        return bool(settings.github_client_id and settings.github_client_secret)

    def authorize(self, user: dict[str, Any], scopes: list[str]) -> str:
        flow = user.get("flow") or user
        wanted = " ".join(scopes or list(self.manifest.oauth.scopes if self.manifest.oauth else ()))
        return self.oauth_url(
            flow,
            scopes=wanted,
            redirect_uri=str(flow.get("redirect_uri") or ""),
        )

    def complete_authorization(self, code: str, flow: dict[str, Any]) -> dict[str, Any]:
        return self.complete_oauth(code, flow)

    def discover(self, account: ConnectorAccount | None = None) -> list[dict[str, Any]]:
        return self.list_repositories()

    def sync(self, account: ConnectorAccount, cursor: dict[str, Any] | None = None) -> SyncBatch:
        cursor = dict(cursor or {})
        repository = str(cursor.get("repository") or "")
        if not repository:
            records = tuple(
                SyncRecord(
                    id=f"github-repository:{item.get('id')}",
                    resource_type="repository",
                    operation=SyncOperation.UPSERT,
                    version=str(item.get("pushed_at") or item.get("updated_at") or ""),
                    title=str(item.get("full_name") or item.get("name") or ""),
                    content=str(item.get("description") or ""),
                    source_url=str(item.get("html_url") or ""),
                    updated_at=str(item.get("updated_at") or ""),
                    metadata={
                        "repository": item.get("full_name"),
                        "clone_url": item.get("clone_url"),
                        "default_branch": item.get("default_branch"),
                        "private": bool(item.get("private")),
                    },
                )
                for item in self.list_repositories()
            )
            return SyncBatch(records, {"synced_at": datetime.now(UTC).isoformat()})

        previous_sha = str(cursor.get("last_commit_sha") or "")
        signals = cursor.get("signals")
        if cursor.get("signals_only") or isinstance(signals, dict):
            # Internal signals_only jobs skip commits; resumed cycles keep
            # polling from their saved snapshot.
            return self.poll(cursor)
        commits = self.recent_commits(repository, 100)
        fresh: list[dict[str, Any]] = []
        for commit in commits:
            if str(commit.get("sha") or "") == previous_sha:
                break
            fresh.append(commit)
        records = tuple(
            SyncRecord(
                id=f"commit-source:{repository}:{item.get('sha')}",
                resource_type="commit",
                operation=SyncOperation.UPSERT,
                version=str(item.get("sha") or ""),
                title=str(((item.get("commit") or {}).get("message") or "").splitlines()[0]),
                content="\n".join(
                    (
                        f"Repository: {repository}",
                        f"Commit SHA: {item.get('sha') or ''}",
                        "Author: "
                        + str(
                            (item.get("author") or {}).get("login")
                            or (((item.get("commit") or {}).get("author") or {}).get("name"))
                            or "unknown"
                        ),
                        "Committed at: "
                        + str((((item.get("commit") or {}).get("author") or {}).get("date")) or ""),
                        f"Message: {(item.get('commit') or {}).get('message') or ''}",
                    )
                ),
                source_url=str(item.get("html_url") or ""),
                updated_at=str(((item.get("commit") or {}).get("author") or {}).get("date") or ""),
                metadata={"repository": repository, "sha": item.get("sha")},
            )
            for item in reversed(fresh)
        )
        next_cursor = {
            **cursor,
            "repository": repository,
            "last_commit_sha": (
                str(commits[0].get("sha") or previous_sha) if commits else previous_sha
            ),
            "synced_at": datetime.now(UTC).isoformat(),
            # The commit page is the cycle's first batch. Operational polling
            # follows in later batches even when the SHA is unchanged: reruns
            # and reviews change without a commit.
            "signals": {"version": 1},
        }
        return SyncBatch(records, next_cursor, has_more=True, retry_after_seconds=1)

    def poll(self, cursor: dict[str, Any], *, now: str | None = None) -> SyncBatch:
        """Run one resumable signal-polling batch for a repository cursor."""
        return poll_signals(self, cursor, now=now)

    def search(self, account: ConnectorAccount, query: str, **filters: Any) -> list[dict[str, Any]]:
        repository = str(filters.get("repository") or "")
        qualifier = f" repo:{repository}" if repository else ""
        result = self._api("GET", f"/search/issues?q={urlencode({'q': query + qualifier})[2:]}")
        return list(result.get("items") or [])

    def execute(
        self,
        account: ConnectorAccount,
        action: str,
        arguments: dict[str, Any],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        tool = self.manifest.tool(action)
        if tool.kind == ToolKind.WRITE:
            raise ConnectorCapabilityError("The built-in GitHub connector is read-only")
        if action == "list_repositories":
            return {"repositories": self.list_repositories()}
        if action == "get_repository":
            return self.repository(str(arguments.get("repository") or ""))
        if action == "search_issues":
            return {
                "items": self.search(
                    account,
                    str(arguments.get("query") or ""),
                    repository=arguments.get("repository") or "",
                )
            }
        raise ConnectorCapabilityError(f"Unsupported GitHub action {action!r}")

    def handle_webhook(self, request: WebhookRequest) -> WebhookEvent:
        if not settings.github_webhook_secret:
            raise ValueError("GitHub webhook verification is not configured")
        expected = (
            "sha256="
            + hmac.new(
                settings.github_webhook_secret.encode(), request.body, hashlib.sha256
            ).hexdigest()
        )
        signature = request.headers.get("x-hub-signature-256", "")
        if not signature or not hmac.compare_digest(expected, signature):
            raise ValueError("Invalid GitHub webhook signature")
        payload = json.loads(request.body)
        repository = str((payload.get("repository") or {}).get("full_name") or "")
        delivery_id = (
            request.headers.get("x-github-delivery") or hashlib.sha256(request.body).hexdigest()
        )
        event_type = request.headers.get("x-github-event", "push")
        after = str(
            ((payload.get("pull_request") or {}).get("head") or {}).get("sha")
            or payload.get("after")
            or ""
        )
        cursor: dict[str, Any] = {"repository": repository, "webhook_after": after}
        hints = _webhook_hints(event_type, payload)
        if hints:
            cursor["hints"] = hints
        return WebhookEvent(
            delivery_id=delivery_id,
            event_type=event_type,
            resource_id=repository,
            cursor=cursor,
        )

    def revoke(self, account: ConnectorAccount) -> None:
        self.secrets.disconnect(self.manifest.id)

    def health(self, account: ConnectorAccount | None = None) -> ConnectorHealth:
        if not self.token():
            return ConnectorHealth(self.manifest.id, "disconnected", datetime.now(UTC).isoformat())
        started = time.monotonic()
        try:
            self._api("GET", "/user")
            return ConnectorHealth(
                self.manifest.id,
                "healthy",
                datetime.now(UTC).isoformat(),
                int((time.monotonic() - started) * 1_000),
            )
        except Exception as exc:
            return ConnectorHealth(
                self.manifest.id,
                "degraded",
                datetime.now(UTC).isoformat(),
                int((time.monotonic() - started) * 1_000),
                str(exc),
            )

    def oauth_url(
        self,
        flow: dict[str, str],
        scopes: str = "repo read:org read:user user:email",
        redirect_uri: str = "",
    ) -> str:
        if not settings.github_client_id:
            raise ValueError("GitHub OAuth is not configured")
        params = {
            "client_id": settings.github_client_id,
            "redirect_uri": redirect_uri or settings.github_redirect_uri,
            "scope": scopes,
            "state": flow["state"],
            "prompt": "select_account",
        }
        if flow.get("code_challenge"):
            params.update(
                {"code_challenge": flow["code_challenge"], "code_challenge_method": "S256"}
            )
        return "https://github.com/login/oauth/authorize?" + urlencode(params)

    def complete_oauth(self, code: str, flow: dict, redirect_uri: str = "") -> dict:
        exchange = {
            "client_id": settings.github_client_id,
            "client_secret": settings.github_client_secret,
            "code": code,
            "redirect_uri": redirect_uri
            or flow.get("redirect_uri")
            or settings.github_redirect_uri,
        }
        if flow.get("code_verifier"):
            exchange["code_verifier"] = flow["code_verifier"]
        response = httpx.post(
            "https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data=exchange,
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        token = payload.get("access_token")
        if not token:
            error = str(payload.get("error") or "unknown_error")
            raise ValueError(f"GitHub OAuth token exchange failed: {error}")
        user = self._api("GET", "/user", token=token)
        email = user.get("email")
        if not email:
            emails = self._api("GET", "/user/emails", token=token)
            primary = next((item for item in emails if item.get("primary")), None)
            verified = next((item for item in emails if item.get("verified")), None)
            email = (primary or verified or {}).get("email")
        email = email or f"{user['login']}@users.noreply.github.com"
        return {
            "token": token,
            "external_id": str(user["id"]),
            "login": user["login"],
            "display_name": user.get("name") or user["login"],
            "email": email,
            "avatar_url": user.get("avatar_url", ""),
            "scope": payload.get("scope", ""),
            # Present only for GitHub Apps with expiring user tokens.
            "refresh_token": payload.get("refresh_token", ""),
            "expires_at": expires_at_from(payload),
        }

    def list_repositories(self) -> list[dict[str, Any]]:
        return self._api_all(
            "/user/repos?per_page=100&sort=updated&visibility=all&affiliation=owner,collaborator,organization_member"
        )

    def repository(self, slug: str) -> dict[str, Any]:
        return self._api("GET", f"/repos/{slug}")

    def recent_commits(self, slug: str, limit: int = 20) -> list[dict[str, Any]]:
        return self._api("GET", f"/repos/{slug}/commits?per_page={min(max(limit, 1), 100)}")

    def commit(self, slug: str, sha: str) -> dict[str, Any]:
        return self._api("GET", f"/repos/{slug}/commits/{sha}")

    def compare(self, slug: str, before: str, after: str) -> dict[str, Any]:
        return self._api("GET", f"/repos/{slug}/compare/{before}...{after}")

    def list_issues(self, slug: str) -> list[dict[str, Any]]:
        return [
            item
            for item in self._api_all(f"/repos/{slug}/issues?state=all&per_page=100")
            if "pull_request" not in item
        ]

    def issue_comments(self, slug: str, number: int) -> list[dict[str, Any]]:
        return self._api_all(f"/repos/{slug}/issues/{number}/comments?per_page=100")

    def list_pull_requests(self, slug: str) -> list[dict[str, Any]]:
        return self._api_all(f"/repos/{slug}/pulls?state=all&per_page=100")

    def pull_request_files(self, slug: str, number: int) -> list[dict[str, Any]]:
        return self._api("GET", f"/repos/{slug}/pulls/{number}/files?per_page=100")

    def pull_request_review_comments(self, slug: str, number: int) -> list[dict[str, Any]]:
        return self._api_all(f"/repos/{slug}/pulls/{number}/comments?per_page=100")

    def pull_request_reviews(self, slug: str, number: int) -> list[dict[str, Any]]:
        return self._api_all(f"/repos/{slug}/pulls/{number}/reviews?per_page=100")

    def clone(self, source: str, target: Path) -> None:
        _check_clone_source(source)
        token = self.token()
        parsed = urlparse(source)
        # The GitHub token belongs to github.com only. A source on any other
        # host (or a non-HTTPS scheme) must be cloned anonymously, so a caller
        # cannot aim the credential at a host that will echo it back.
        token_host = parsed.hostname if parsed.scheme == "https" else None
        if token_host == "github.com" and github_repository_slug(source):
            slug = parsed.path.strip("/").removesuffix(".git")
            full_name = self._canonical_repository_name(slug, token)
            if full_name:
                source = f"https://github.com/{full_name}.git"
        env = None
        askpass = None
        if token and token_host == "github.com":
            askpass = target.parent / ".runbook-askpass.sh"
            askpass.write_text(
                "#!/bin/sh\n"
                'case "$1" in\n'
                "  *Username*) echo x-access-token ;;\n"
                # Only the prompt for github.com itself, not a look-alike
                # such as github.com.evil.example: "...@github.com': ".
                '  *@github.com\\\'*) echo "$RUNBOOK_GITHUB_TOKEN" ;;\n'
                "  *) exit 1 ;;\n"
                "esac\n"
            )
            askpass.chmod(0o700)
            env = {
                **os.environ,
                "GIT_ASKPASS": str(askpass),
                "GIT_TERMINAL_PROMPT": "0",
                "RUNBOOK_GITHUB_TOKEN": token,
            }
        try:
            result = subprocess.run(
                [
                    "git",
                    # Ignore ambient helpers and refuse redirects, so the
                    # credential cannot follow a repository to another host.
                    "-c",
                    "credential.helper=",
                    "-c",
                    "http.followRedirects=false",
                    # Only https: no ext:: (runs commands), file:// (reads the
                    # server's disk) or ssh/git transports.
                    "-c",
                    "protocol.allow=never",
                    "-c",
                    "protocol.https.allow=always",
                    "clone",
                    "--depth",
                    "1",
                    "--",
                    source,
                    str(target),
                ],
                capture_output=True,
                text=True,
                timeout=180,
                env=env,
            )
        finally:
            if askpass:
                askpass.unlink(missing_ok=True)
        if result.returncode:
            stderr = result.stderr
            if token:
                stderr = stderr.replace(token, "[redacted]")
            raise ValueError(f"Repository clone failed: {stderr.strip()[-400:]}")

    @staticmethod
    def _canonical_repository_name(slug: str, token: str | None) -> str | None:
        try:
            # GitHub's REST API redirects renamed repositories to their ID endpoint.
            response = _send("GET", f"/repos/{slug}", token, follow_redirects=True)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            return None
        full_name = payload.get("full_name") if isinstance(payload, dict) else None
        if (
            isinstance(full_name, str)
            and full_name.count("/") == 1
            and github_repository_slug(full_name) == full_name.casefold()
        ):
            return full_name
        return None

    @staticmethod
    def slug(source: str) -> str | None:
        if "github.com" not in source:
            return None
        return urlparse(source).path.strip("/").removesuffix(".git")

    def _api(self, method: str, path: str, token: str | None = None):
        stored = token is None
        token = token or self.token()
        if not token:
            raise ValueError("GitHub is not connected")
        response = _send(method, path, token)
        if response.status_code == 401 and stored and self.secrets.workspace_id:
            # GitHub refused the saved grant: it expired, was revoked, or was
            # replaced by a newer authorization. Renew it if GitHub issued a
            # refresh token; otherwise stop showing GitHub as connected.
            renewed = self._renew()
            if not renewed:
                self.secrets.mark_expired("github")
                raise ValueError(RECONNECT_MESSAGE)
            response = _send(method, path, renewed)
        response.raise_for_status()
        return response.json()

    def _api_all(self, path: str, max_pages: int = 20) -> list[dict[str, Any]]:
        """Follow GitHub collection pages so organization inventories are complete."""
        output: list[dict[str, Any]] = []
        separator = "&" if "?" in path else "?"
        for page in range(1, max_pages + 1):
            batch = self._api("GET", f"{path}{separator}page={page}")
            if not isinstance(batch, list):
                break
            output.extend(batch)
            if len(batch) < 100:
                break
        return output

    def _signal_api(self, path: str):
        """One paced signal-polling read; never sleeps out a quota window.

        Uses the existing ``_api`` so delegated token renewal stays intact.
        Provider throttling surfaces as ``_SignalThrottle`` (durable backoff,
        same cursor); optional-producer 403/404 surfaces as
        ``_SignalProducerUnavailable``. Anything else propagates through the
        existing durable retry path.
        """
        base_key = f"github-signals:{self.secrets.workspace_id or ''}:{self.secrets.user_id or ''}"
        hourly = _SIGNAL_LIMITER.try_acquire(
            f"{base_key}:hour", _SIGNAL_HOURLY_REQUESTS, _SIGNAL_HOURLY_WINDOW
        )
        if hourly > 0:
            raise _SignalThrottle(math.ceil(hourly))
        burst = _SIGNAL_LIMITER.try_acquire(
            f"{base_key}:burst", _SIGNAL_BURST_REQUESTS, _SIGNAL_BURST_WINDOW
        )
        if burst > 0:
            # The hourly reservation above is conservatively consumed even
            # though this burst is deferred to the durable throttle path.
            raise _SignalThrottle(math.ceil(burst))
        try:
            return self._api("GET", path)
        except httpx.HTTPStatusError as exc:
            response = exc.response
            status = response.status_code if response is not None else 0
            if status == 429 or _is_provider_throttle(response):
                raise _SignalThrottle(_throttle_delay(response)) from exc
            if status in (403, 404):
                raise _SignalProducerUnavailable(
                    "forbidden" if status == 403 else "unavailable"
                ) from exc
            raise


RECONNECT_MESSAGE = (
    "GitHub no longer accepts MemoryWorks' saved access (it expired or was revoked). "
    "Reconnect GitHub on the Sources page."
)


def _hint_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _hint_text(value: Any, limit: int = 200) -> str:
    return str(value or "")[:limit]


def _webhook_hints(event_type: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Allowlisted normalization hints from a verified webhook payload.

    Hints carry producer/provider numeric ids, PR numbers, and branch/sha
    context only. Authoritative state always comes from delegated GETs during
    polling; hints select what to read and never supply terminal state,
    grants, or a project id. Unsupported actions/states yield no hints.
    """
    if not isinstance(payload, dict):
        return []
    if event_type == "check_run":
        run = payload.get("check_run") or {}
        if not isinstance(run, dict):
            return []
        run_id = _hint_int(run.get("id"))
        if run_id is None:
            return []
        suite = run.get("check_suite") or {}
        branch = _hint_text(
            (suite.get("head_branch") if isinstance(suite, dict) else "") or run.get("head_branch")
        )
        pull_requests = run.get("pull_requests") or []
        pr_number = None
        if isinstance(pull_requests, list):
            for entry in pull_requests:
                if isinstance(entry, dict):
                    pr_number = _hint_int(entry.get("number"))
                    if pr_number is not None:
                        break
        hint: dict[str, Any] = {"kind": "check", "id": run_id}
        if branch:
            hint["branch"] = branch
        sha = _hint_text(run.get("head_sha"), 40)
        if sha:
            hint["sha"] = sha
        if pr_number is not None:
            hint["pr_number"] = pr_number
        return [hint]
    if event_type == "workflow_run":
        run = payload.get("workflow_run") or {}
        if not isinstance(run, dict):
            return []
        run_id = _hint_int(run.get("id"))
        if run_id is None:
            return []
        hint = {"kind": "workflow", "id": run_id}
        branch = _hint_text(run.get("head_branch"))
        if branch:
            hint["branch"] = branch
        sha = _hint_text(run.get("head_sha"), 40)
        if sha:
            hint["sha"] = sha
        pull_requests = run.get("pull_requests") or []
        if isinstance(pull_requests, list):
            for entry in pull_requests:
                if isinstance(entry, dict):
                    pr_number = _hint_int(entry.get("number"))
                    if pr_number is not None:
                        hint["pr_number"] = pr_number
                        break
        return [hint]
    if event_type == "deployment_status":
        deployment = payload.get("deployment") or {}
        if not isinstance(deployment, dict):
            return []
        deployment_id = _hint_int(deployment.get("id"))
        if deployment_id is None:
            return []
        return [{"kind": "deployment", "id": deployment_id}]
    if event_type == "pull_request_review":
        pull_request = payload.get("pull_request") or {}
        if not isinstance(pull_request, dict):
            return []
        pr_number = _hint_int(pull_request.get("number"))
        if pr_number is None:
            return []
        return [{"kind": "pr", "number": pr_number}]
    return []


def _response_headers(response) -> dict[str, str]:
    try:
        items = response.headers or {}
    except Exception:
        return {}
    try:
        return {str(key).casefold(): str(value) for key, value in dict(items).items()}
    except Exception:
        return {}


def _is_provider_throttle(response) -> bool:
    """True for primary-limit 403 (remaining=0) and secondary-limit 403."""
    if response is None:
        return False
    try:
        status = int(response.status_code)
    except (TypeError, ValueError):
        return False
    if status != 403:
        return False
    headers = _response_headers(response)
    if str(headers.get("x-ratelimit-remaining", "")).strip() == "0":
        return True
    if headers.get("retry-after"):
        # A provider-directed backoff header means throttling, not forbidding.
        return True
    try:
        body = response.json()
    except Exception:
        return False
    message = ""
    if isinstance(body, dict):
        message = str(body.get("message") or "")
    return "secondary rate limit" in message.casefold()


def _throttle_delay(response) -> int:
    """Durable backoff seconds from provider headers; 60 when absent/invalid."""
    candidates: list[float] = []
    headers = _response_headers(response)
    retry_after = str(headers.get("retry-after", "")).strip()
    if retry_after:
        try:
            seconds = float(retry_after)
        except ValueError:
            seconds = -1.0
            try:
                delta = (parsedate_to_datetime(retry_after) - datetime.now(UTC)).total_seconds()
                seconds = float(delta)
            except (TypeError, ValueError, OverflowError):
                seconds = -1.0
        if math.isfinite(seconds) and seconds > 0:
            candidates.append(seconds)
    reset = str(headers.get("x-ratelimit-reset", "")).strip()
    if reset:
        try:
            delta = float(reset) - time.time()
        except ValueError:
            delta = -1.0
        if math.isfinite(delta) and delta > 0:
            candidates.append(delta)
    if not candidates:
        return 60
    return max(1, math.ceil(max(candidates)))


def _send(
    method: str, path: str, token: str | None, *, follow_redirects: bool = False
) -> httpx.Response:
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.request(
        method,
        f"https://api.github.com{path}",
        headers=headers,
        timeout=30,
        follow_redirects=follow_redirects,
    )


def _refresh_exchange(refresh_token: str) -> dict[str, Any]:
    response = httpx.post(
        "https://github.com/login/oauth/access_token",
        headers={"Accept": "application/json"},
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": settings.github_client_id,
            "client_secret": settings.github_client_secret,
        },
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def _check_clone_source(source: str) -> None:
    """Refuse sources that could make git run commands or reach internal hosts.

    Every remote import is cloned on the server. In production only public
    https URLs are allowed: an http/ssh URL or an address such as
    http://arcadedb:2480 would let a user probe the server's private network.
    """
    from app.connectors.url_security import validate_remote_connector_url

    if not source or source.lstrip().startswith("-"):
        raise ValueError("Repository source is not a URL")
    if settings.environment.casefold() != "production":
        return
    try:
        validate_remote_connector_url(source)
    except ValueError as exc:
        raise ValueError(f"Only public https repository URLs can be imported: {exc}") from exc
