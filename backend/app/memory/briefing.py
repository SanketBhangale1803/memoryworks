"""Pre-action briefings: what this company knows before an agent changes anything.

Every other retrieval surface in MemoryWorks answers a *question*. This one answers
an *intent* — "I am about to do X to service Y" — which is a different shape of
request and needs a different shape of answer. A question wants the best passage;
an intent wants the constraints it is about to violate.

Three properties make this trustworthy enough to gate real work on:

* **Deterministic.** No model runs here. A briefing that changes its verdict
  between two identical calls is not a control, and an agent about to restart a
  production pool needs a control. Everything returned is a stored memory with an
  id a person can open.
* **Recall over precision.** Missing a prior incident is far more expensive than
  showing one extra. The kind-scoped pulls deliberately return the service's
  history even when the task text does not overlap with it.
* **Never silently empty.** When memory holds nothing, the verdict says so
  explicitly rather than returning a confident-looking empty brief, because
  "nothing found" and "nothing to worry about" are opposite instructions.
  And "nothing found" is only said when retrieval actually worked:
  ``failure_state`` reports ``none``, ``partial``, or ``retrieval_failed``,
  and a dead index sends the change to a person instead of reading as empty.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from app.ingestion.extractors import extract_services

# Verbs that change the world. Their presence in an intent does not make it
# forbidden — it makes it something a person should have agreed to first, which
# is exactly the boundary the WebMCP tool surface is built around.
CONSEQUENTIAL_VERBS: dict[str, str] = {
    "deploy": "deploying",
    "release": "releasing",
    "rollback": "rolling back",
    "roll back": "rolling back",
    "restart": "restarting",
    "reboot": "restarting",
    "scale": "changing capacity",
    "migrate": "running a migration",
    "migration": "running a migration",
    "drop": "dropping data",
    "delete": "deleting data",
    "truncate": "deleting data",
    "purge": "deleting data",
    "revoke": "revoking access",
    "rotate": "rotating credentials",
    "disable": "disabling a component",
    "shut down": "shutting a component down",
    "merge": "merging code",
    "push": "publishing code",
    "force": "forcing an override",
    "failover": "triggering a failover",
    "reindex": "reindexing",
    "backfill": "running a backfill",
    # Changing a limit is the specific move that caused the outage in most
    # capacity incidents, so the words for it belong here even though they sound
    # milder than "delete". Deliberately absent: "change" and "update", which
    # match almost any sentence and would make every verdict the same one.
    "raise": "raising a limit",
    "increase": "raising a limit",
    "bump": "raising a limit",
    "lower": "lowering a limit",
    "decrease": "lowering a limit",
    "enable": "turning something on",
    "turn off": "turning something off",
    "turn on": "turning something on",
}

# Kinds pulled for the service regardless of task wording. These are the layers
# that constrain a change rather than describe it.
CONSTRAINT_KINDS = ("decision", "policy", "convention")
HISTORY_KINDS = ("incident",)
STRUCTURE_KINDS = ("dependency", "ownership")
PROCEDURE_KINDS = ("procedure",)

VERDICTS = (
    "no_memory",
    "proceed",
    "proceed_with_context",
    "requires_approval",
)

_WORD_RE = re.compile(r"[^a-z0-9]+")

# A recorded rule that says changes need a person, whatever kind of memory it
# was filed as: "changes to it need a Risk reviewer" lives in an ownership
# page, "must be reviewed by the Ledger team" in a policy.
_REVIEW_RULE_RE = re.compile(
    r"\b(?:needs?|requires?|required|must\s+(?:be|get|have))\b[^.]{0,60}?"
    r"\b(?:approv\w*|review\w*|sign[- ]?off)",
    re.IGNORECASE,
)

# Service names are the join key between an intent and the memory graph, so they
# are worth extracting from free text rather than demanding as a parameter an
# agent may not have.
_SERVICE_HINT_RE = re.compile(
    r"\b(?:service|repo|repository|component|app|application)\s+([a-z0-9][a-z0-9._\-/]{1,63})\b",
    re.IGNORECASE,
)


def build(
    *,
    task: str,
    service: str,
    project_id: str,
    search: Callable[..., dict[str, Any]],
    list_by_kind: Callable[[str, str], list[dict[str, Any]]],
    precedents: Callable[[str], list[dict[str, Any]]],
    attempts: Callable[[str], list[dict[str, Any]]] | None = None,
    limit: int = 6,
) -> dict[str, Any]:
    """Assemble one briefing from already-authorized retrieval callables.

    The callables are injected rather than imported so this module never decides
    what a caller is allowed to see. `search` and `list_by_kind` are expected to
    be permission-trimmed by the time they get here; this function only chooses
    what to ask them for and how to read the result.
    """
    resolved_service = (service or _infer_service(task)).strip()
    intent = _consequential_intent(task)
    health = _Health()

    relevant = _search(search, task, project_id, limit=limit * 2, health=health)

    # The kind-scoped pulls only run when a component is named. Without one they
    # return every decision and incident in the workspace, and presenting another
    # team's postmortem as "this has gone wrong before" is worse than returning
    # less: the agent cannot tell the difference, and acts on it. With no service
    # the briefing falls back to relevance alone and says so in open_questions.
    scoped = bool(resolved_service)
    constraints = (
        _gather(list_by_kind, CONSTRAINT_KINDS, resolved_service, project_id, limit, health)
        if scoped
        else []
    )
    history = (
        _gather(list_by_kind, HISTORY_KINDS, resolved_service, project_id, limit, health)
        if scoped
        else []
    )
    structure = (
        _gather(list_by_kind, STRUCTURE_KINDS, resolved_service, project_id, limit, health)
        if scoped
        else []
    )
    procedures = (
        _gather(list_by_kind, PROCEDURE_KINDS, resolved_service, project_id, limit, health)
        if scoped
        else []
    )

    # The relevance pass matches wording, not ownership, so on its own it put a
    # payments postmortem in front of an agent tuning notification-worker
    # because both mention retries. With a named service, a hit has to be about
    # that service, about one it is recorded as depending on or serving, or not
    # about any particular service at all.
    if scoped:
        reach = _reach(resolved_service, structure)
        relevant = [unit for unit in relevant if _within(unit, reach)]

    # The task-relevant hits carry the strongest signal, so they lead the
    # must-read list; the kind pulls fill in what the wording missed.
    must_read = _dedupe(
        [*relevant[:limit], *constraints[:2], *history[:2]],
        limit=limit,
    )

    # The verdict reasons over everything found, before any of it is assigned to
    # a display group — a policy does not stop constraining a change because it
    # happened to rank high enough to lead the briefing.
    all_constraints = _dedupe(constraints, limit=limit)
    all_prior = _dedupe(history, limit=limit)
    approvals = _approval_reasons(
        intent,
        all_constraints,
        all_prior,
        resolved_service,
        rules=_dedupe([*constraints, *structure], limit=limit * 2),
    )
    known = bool(must_read or all_constraints or all_prior or structure or procedures)
    precedent_skills = _precedents(precedents, task, health)
    prior_attempts = _attempts(attempts, task, health)
    failure_state = health.state()
    if failure_state == "retrieval_failed":
        # Every memory pull failed, so "nothing is known" would be a statement
        # about a dead index, not about the company. The change goes to a person.
        approvals = [
            "Company memory could not be searched (retrieval failed), so nothing about "
            "this change is known. A person has to confirm before acting.",
            *approvals,
        ][:4]
    verdict = _verdict(
        known=known,
        approvals=approvals,
        constraints=all_constraints,
        prior=all_prior,
        retrieval_failed=failure_state == "retrieval_failed",
    )

    # Each memory then appears in exactly one group. Repeating a record under
    # both "read this first" and "decisions that constrain it" made one decision
    # look like two findings, and cost an agent tokens to discover it had read
    # the same row twice. must_read leads; the groups hold the remainder.
    lead = {str(unit.get("id")) for unit in must_read}
    shown_constraints = _without(all_constraints, lead)
    shown_prior = _without(all_prior, lead)
    shown_structure = _without(_dedupe(structure, limit=limit), lead)
    shown_procedures = _without(_dedupe(procedures, limit=limit), lead)

    return {
        "task": task,
        "service": resolved_service or None,
        "project_id": project_id or None,
        "verdict": verdict,
        "headline": _headline(verdict, resolved_service, all_prior, all_constraints, failure_state)
        + _attempts_note(prior_attempts),
        "consequential_action": intent or None,
        "must_read": [
            _cite(unit, "Directly matches what you are about to do") for unit in must_read
        ],
        "constraints": [
            _cite(unit, "A recorded decision or policy this change has to respect")
            for unit in shown_constraints
        ],
        "prior_incidents": [
            _cite(unit, "This has gone wrong before in a way that looks like this")
            for unit in shown_prior
        ],
        "blast_radius": [
            _cite(unit, "Connected component that a change here can reach")
            for unit in shown_structure
        ],
        "procedures": [
            _cite(unit, "An established procedure exists — follow it instead of improvising")
            for unit in shown_procedures
        ],
        "precedents": precedent_skills,
        # What other agents reported about similar work. These are reports, not
        # company memory: they carry no memory_id, are not in memory_count, and
        # do not move the verdict.
        "prior_attempts": prior_attempts,
        "requires_approval": approvals,
        # Safe actions read the full procedure and structure sets: advice must not
        # change because a record was promoted into the lead list.
        "safe_actions": _safe_actions(procedures, structure, resolved_service),
        "open_questions": _open_questions(known, resolved_service, intent, failure_state),
        "failure_state": failure_state,
        "memory_count": len(
            lead
            | {
                str(unit.get("id"))
                for unit in [
                    *shown_constraints,
                    *shown_prior,
                    *shown_structure,
                    *shown_procedures,
                ]
            }
        ),
    }


class _Health:
    """Counts the memory pulls a briefing tried and how many of them failed.

    Precedent and attempt lookups are tracked separately: they read the outcome
    ledger, not company memory, so their failure can make a briefing partial but
    never makes memory look unreachable.
    """

    def __init__(self) -> None:
        self.attempted = 0
        self.failed = 0
        self.ledger_failed = False

    def ran(self, ok: bool) -> None:
        self.attempted += 1
        if not ok:
            self.failed += 1

    def state(self) -> str:
        if self.failed and self.failed >= self.attempted:
            return "retrieval_failed"
        if self.failed or self.ledger_failed:
            return "partial"
        return "none"


def _search(
    search: Callable[..., dict[str, Any]],
    task: str,
    project_id: str,
    limit: int,
    health: _Health,
) -> list[dict[str, Any]]:
    if not _tokens(task):
        return []
    try:
        found = list(search(task, project_id=project_id, limit=limit).get("results") or [])
    except Exception:
        # A briefing missing its relevance pass is degraded but still useful; a
        # briefing that raises leaves the agent with nothing at all. The failure
        # is reported in failure_state rather than passing for an empty result.
        health.ran(False)
        return []
    health.ran(True)
    return found


def _gather(
    list_by_kind: Callable[[str, str], list[dict[str, Any]]],
    kinds: tuple[str, ...],
    service: str,
    project_id: str,
    limit: int,
    health: _Health,
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for kind in kinds:
        try:
            units = list_by_kind(kind, project_id)
        except Exception:
            health.ran(False)
            continue
        health.ran(True)
        found.extend(_for_service(units, service))
    found.sort(key=lambda unit: str(unit.get("updated_at") or ""), reverse=True)
    return found[: limit * 2]


def _for_service(units: list[dict[str, Any]], service: str) -> list[dict[str, Any]]:
    """Filter to one named service.

    The match is deliberately wider than the `scope.service` field, because a
    memory that names the service in its subject or body is about that service
    whether or not the extractor tagged it. It is just as deliberately strict
    about the empty case: returning every unrelated policy in the workspace
    would put another team's rules in front of an agent as though they bound
    this change, and a briefing that cites the wrong constraint is worse than
    one that admits it found none.
    """
    if not service:
        return units
    needle = service.casefold()
    return [
        unit
        for unit in units
        if needle in str((unit.get("scope") or {}).get("service") or "").casefold()
        or needle in str(unit.get("subject") or "").casefold()
        or needle in str(unit.get("content") or "").casefold()
    ]


def _reach(service: str, structure: list[dict[str, Any]]) -> set[str]:
    """The named service plus every service a recorded dependency links it to."""
    reach = {service.casefold()}
    for unit in structure:
        if unit.get("type") != "dependency":
            continue
        text = f"{unit.get('subject') or ''} {unit.get('content') or ''}"
        named = {name.casefold() for name in extract_services(text)}
        if reach & named:
            reach |= named
    return reach


def _within(unit: dict[str, Any], reach: set[str]) -> bool:
    scoped_to = str((unit.get("scope") or {}).get("service") or "").casefold()
    if not scoped_to or scoped_to in reach:
        return True
    text = f"{unit.get('subject') or ''} {unit.get('content') or ''}".casefold()
    return any(name in text for name in reach)


def _dedupe(units: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for unit in units:
        key = str(unit.get("id") or unit.get("subject") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(unit)
        if len(unique) >= limit:
            break
    return unique


def _without(units: list[dict[str, Any]], seen: set[str]) -> list[dict[str, Any]]:
    """Drop records already shown in a higher-priority group."""
    return [unit for unit in units if str(unit.get("id")) not in seen]


def _cite(unit: dict[str, Any], why: str) -> dict[str, Any]:
    return {
        "memory_id": unit.get("id"),
        "type": unit.get("type"),
        "subject": unit.get("subject"),
        "content": unit.get("content"),
        "service": (unit.get("scope") or {}).get("service") or None,
        "project_id": unit.get("project_id"),
        "project_name": unit.get("project_name") or None,
        "confidence": unit.get("confidence"),
        "sources": len(unit.get("source_ids") or []),
        "updated_at": unit.get("updated_at"),
        "why_it_matters": why,
    }


def _precedents(
    precedents: Callable[[str], list[dict[str, Any]]], task: str, health: _Health
) -> list[dict[str, Any]]:
    try:
        found = precedents(task)
    except Exception:
        health.ledger_failed = True
        return []
    return [
        {
            "skill_id": skill.get("id"),
            "name": skill.get("name"),
            "trigger": skill.get("trigger"),
            "approach": skill.get("approach") or "",
            "files": skill.get("files") or [],
            "successes": skill.get("successes"),
            "confidence": skill.get("confidence"),
        }
        for skill in found[:3]
    ]


def _attempts(
    attempts: Callable[[str], list[dict[str, Any]]] | None, task: str, health: _Health
) -> list[dict[str, Any]]:
    if attempts is None:
        return []
    try:
        return attempts(task)
    except Exception:
        health.ledger_failed = True
        return []


def _attempts_note(attempts: list[dict[str, Any]]) -> str:
    """Point at earlier attempts from the line an agent reads first."""
    if not attempts:
        return ""
    return (
        f" {len(attempts)} earlier report(s) on similar work are under prior_attempts; "
        "check how they ended before repeating them."
    )


# "drop" names a destructive act only when what is dropped is stored data:
# "drop the orders table" is, "drop irrelevant items from the list" is not.
_DROP_OBJECT_RE = re.compile(
    r"\bdrop(?:s|ped|ping)?\s+(?:\w+\s+){0,3}?"
    r"(?:tables?|columns?|databases?|db|indexe?s|index|collections?|schemas?|data|"
    r"records?|rows?|buckets?|topics?|queues?|keyspaces?|partitions?|volumes?)\b"
)


def _consequential_intent(task: str) -> str:
    lowered = task.casefold()
    for verb, described in CONSEQUENTIAL_VERBS.items():
        if verb == "drop":
            if _DROP_OBJECT_RE.search(lowered):
                return described
            continue
        # Whole words with their inflections: "pushdown", "lowercase" and
        # "forceful" are not pushing, lowering or forcing anything.
        stem = re.escape(verb[:-1] if verb.endswith("e") else verb)
        if re.search(rf"\b(?:{re.escape(verb)}(?:s|es|d|ed|ing)?|{stem}ing)\b", lowered):
            return described
    return ""


def _approval_reasons(
    intent: str,
    constraints: list[dict[str, Any]],
    prior: list[dict[str, Any]],
    service: str,
    rules: list[dict[str, Any]] | None = None,
) -> list[str]:
    reasons: list[str] = []
    if intent:
        reasons.append(f"This request involves {intent}. A person has to agree before it happens.")
    for unit in constraints[:3]:
        if unit.get("type") == "policy":
            reasons.append(
                f"Policy in memory constrains this: {str(unit.get('subject') or '')[:120]}"
            )
    for unit in rules or []:
        if unit.get("type") == "policy" and unit in constraints[:3]:
            continue
        if _REVIEW_RULE_RE.search(str(unit.get("content") or "")):
            reasons.append(
                f"A recorded rule requires a person to review this: {str(unit.get('content'))[:160]}"
            )
            break
    if prior and intent:
        where = f" on {service}" if service else ""
        reasons.append(
            f"{len(prior)} prior incident(s){where} started from a change like this — "
            "confirm the mitigation before acting."
        )
    return reasons[:4]


def _verdict(
    *,
    known: bool,
    approvals: list[str],
    constraints: list[dict[str, Any]],
    prior: list[dict[str, Any]],
    retrieval_failed: bool = False,
) -> str:
    if retrieval_failed:
        # Not "no_memory": nothing was learned about the company, so the only
        # safe reading is that a person decides.
        return "requires_approval"
    if not known:
        return "no_memory"
    if approvals:
        return "requires_approval"
    if constraints or prior:
        return "proceed_with_context"
    return "proceed"


def _headline(
    verdict: str,
    service: str,
    prior: list[dict[str, Any]],
    constraints: list[dict[str, Any]],
    failure_state: str = "none",
) -> str:
    where = f" for {service}" if service else ""
    if failure_state == "retrieval_failed":
        return (
            f"Company memory could not be searched{where} — retrieval failed, so this says "
            "nothing about what the company knows. Get a person's decision before changing "
            "anything, and retry the briefing."
        )
    if verdict == "no_memory" and failure_state == "partial":
        return (
            f"Company memory returned nothing{where}, but part of the search failed, so this "
            "may be incomplete. Confirm with a person before changing anything."
        )
    if verdict == "no_memory":
        return (
            f"Company memory holds nothing{where} about this yet. Treat this as unknown "
            "territory and confirm with a person before changing anything."
        )
    if verdict == "requires_approval":
        return (
            f"This changes production state{where}. Read the constraints below, then get an "
            "explicit human decision — MemoryWorks will not approve it for you."
        )
    if verdict == "proceed_with_context":
        return (
            f"Safe to investigate{where}, but {len(prior)} prior incident(s) and "
            f"{len(constraints)} recorded decision(s) apply. Read them before you act."
        )
    return f"No recorded constraints{where}. Proceed, and report the outcome back."


def _safe_actions(
    procedures: list[dict[str, Any]],
    structure: list[dict[str, Any]],
    service: str,
) -> list[str]:
    actions: list[str] = []
    for unit in procedures[:2]:
        actions.append(f"Follow the remembered procedure: {str(unit.get('subject') or '')[:120]}")
    if structure:
        actions.append(
            "Check the connected components listed under blast_radius before making a change."
        )
    if service:
        actions.append(f"Read the current service context for {service} with its owners.")
    actions.append("Gather read-only evidence first; nothing here authorizes a write.")
    return actions[:4]


def _open_questions(
    known: bool, service: str, intent: str, failure_state: str = "none"
) -> list[str]:
    questions: list[str] = []
    if failure_state != "none":
        questions.append(
            "Part or all of the memory search failed. Retry the briefing once retrieval "
            "is healthy before relying on what is missing from it."
        )
    elif not known:
        questions.append(
            "Nothing in company memory covers this. Who owns it, and should it be recorded?"
        )
    if not service:
        questions.append(
            "No service was identified. Name the service to get its incident history and owners."
        )
    if intent and known:
        questions.append("Has the owning team agreed to this change, and when was it last done?")
    return questions[:3]


def _infer_service(task: str) -> str:
    # Only an identifier-shaped name counts ("repo payments-api", "service
    # ledger_v2"). A plain word after "repo" or "app" is usually just the next
    # word of the sentence: "GitHub repo imports" made "imports" the service,
    # and the briefing then filed unrelated memories under it.
    for match in _SERVICE_HINT_RE.finditer(task):
        name = match.group(1).rstrip("./")
        if re.search(r"[-_./0-9]", name):
            return name
        # "service payments" names one on purpose; "repo imports" and "app is"
        # are the sentence running on.
        keyword = match.group(0).split()[0].casefold()
        if keyword in {"service", "component"} and name.casefold() not in _NOT_A_NAME:
            return name
    return ""


_NOT_A_NAME = frozenset(
    "is are was were be been has have had will would can could should must may "
    "and or but to of in on for with from by at as the a an that this it its "
    "which who when where so then than not no".split()
)


def _tokens(value: str) -> set[str]:
    return {token for token in _WORD_RE.split(value.casefold()) if len(token) > 2}
