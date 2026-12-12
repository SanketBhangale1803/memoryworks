from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

MemoryCandidate = tuple[str, str, str, float]

PROSE_SOURCE_TYPES = {
    "doc",
    "document",
    "github_issue",
    "github_commit",
    # Postmortems and incident reports are the memory a pre-change briefing
    # most needs; without this they were ingested but never promoted.
    "incident",
    "pull_request",
    "report",
    "slack",
    "slack_export",
    "text",
    "upload",
}
CODE_SUFFIXES = {
    ".css",
    ".go",
    ".html",
    ".java",
    ".js",
    ".jsx",
    ".php",
    ".py",
    ".rb",
    ".rs",
    ".sh",
    ".sql",
    ".svelte",
    ".ts",
    ".tsx",
    ".vue",
}
DOC_SUFFIXES = {".md", ".markdown", ".rst", ".txt"}
CONFIG_NAMES = {
    ".env.example",
    "cargo.toml",
    "docker-compose.yaml",
    "docker-compose.yml",
    "go.mod",
    "package.json",
    "pyproject.toml",
    "requirements.txt",
}

SERVICE_NAME_RE = re.compile(
    r"\b([a-z][a-z0-9]*(?:(?:[-_][a-z0-9]+)*[-_])?(?:"
    r"service|gateway|worker|engine|ledger|client|parser|api))\b",
    re.I,
)
ENDPOINT_RE = re.compile(
    r"\b(GET|POST|PUT|PATCH|DELETE|OPTIONS|HEAD)\s+" r"(/[A-Za-z0-9_{}:./?=&-]*)",
    re.I,
)
PY_ROUTE_RE = re.compile(
    r"@(?:app|router)\.(get|post|put|patch|delete|options|head)" r"\(\s*[\"']([^\"']+)[\"']",
    re.I,
)
JS_ROUTE_RE = re.compile(
    r"\b(?:app|router)\.(get|post|put|patch|delete|options|head)" r"\(\s*[\"']([^\"']+)[\"']",
    re.I,
)
PROSE_LABEL_RE = re.compile(
    r"^(decision|(?:company[ \t]+)?policy)(?:[ \t]+\(\d{4}-\d{2}-\d{2}\))?[ \t]*:[ \t]*",
    re.I,
)
NON_ASSERTION_RE = re.compile(
    r"^(?:hi|hello|hey|thanks|thank you|good morning|good afternoon|good evening)(?:\s|[,.!]|$)"
    r"|^(?!do\s+not\b)(?:(?:who|what|when|where|why|which|how)\s+)?"
    r"(?:is|are|was|were|can|could|do|does|did|should|would|will|ought to)\b"
    r"|^don['’]t\s+(?:i|we|you|he|she|it|they)\b"
    r"|^who\s+(?:owns|maintains|runs)\b"
    r"|^(?:some(?:one|thing|body)|some stuff|some things|more details)\b"
    r"|\b(?:i|we)\s+(?:think|believe|feel|guess|prefer|hope|suspect|wonder|suggest|recommend|might)\b"
    r"|^(?:do\s+not|don['’]t|never|always)\s+"
    r"(?:think|thought|believe[d]?|feel|felt|know|knew|wonder(?:ed)?|want(?:ed)?|"
    r"prefer(?:red)?|hop(?:e|ed)|had|got|was|were)\b"
    r"|\b(?:in (?:my|our) opinion|imho|imo|maybe|perhaps|probably|possibly|not sure|"
    r"to be determined|tbd|do something|figure (?:it|this|that) out)\b"
    r"|\b(?:is|are)\s+(?:the\s+)?(?:best|better than|great|awesome|terrible|amazing|nice|cool)\b",
    re.I,
)
IMPERATIVE_POLICY_RE = re.compile(
    r"^(?:(?:do\s+not|don['’]t|never|always)\s+"
    r"|only\s+(?!(?:then|now|after|when|if)\b)[^.!?]+?\s+may\s+)"
    r"(?!(?:i|we|you|he|she|it|they|not)\b)[a-z][\w-]*\s+\S",
    re.I,
)
PRESENT_FACT_RE = re.compile(
    r"^(?:we|(?:our|the)\s+[\w-]+(?:\s+[\w-]+){0,4})\s+(?:use|run|store|retain)s?\s+\S",
    re.I,
)
# A policy is a norm, not a description. "Required" and "must" also appear in
# ordinary prose ("the gate is required reading", "this commit added a check
# that tests must pass"), so the modal has to constrain an actor or an action.
POLICY_MUST_RE = re.compile(r"\bmust\s+(?!for\b|as\b)(?:not\s+)?[a-z][\w-]*", re.I)
POLICY_MAY_NOT_RE = re.compile(r"\bmay\s+not\s+[a-z][\w-]*", re.I)
POLICY_REQUIRED_TO_RE = re.compile(
    r"\b((?:[a-z][\w-]*\s+){0,4})(?:is|are)\s+required\s+to\s+[a-z]", re.I
)
POLICY_ALLOWED_RE = re.compile(
    r"\bprohibited\b|\bonly\s+allowed\b|\ballowed\s+only\b"
    r"|\bonly\b[^.!?]{0,60}\b(?:is|are)\s+allowed\b",
    re.I,
)
# People, roles, teams, and system components can carry an obligation. Tests
# and other artifacts are described by requirements, not subject to them.
POLICY_ACTOR_RE = re.compile(
    r"\b(?:agents?|admins?|administrators?|applications?|apps?|approvers?|"
    r"builds?|callers?|clients?|components?|connectors?|contributors?|"
    r"developers?|employees?|engineers?|maintainers?|managers?|members?|"
    r"operators?|owners?|people|personnel|reviewers?|services?|staff|"
    r"systems?|teams?|users?|workers?)\b",
    re.I,
)
# Narration names who did the change ("this commit adds", "we added"). Bare
# verbs are not enough: "Changes to billing must be approved" and "Docs must
# be updated" are policies.
POLICY_NARRATION_RE = re.compile(
    r"^(?:this|the)\s+(?:commit|pr|pull\s+request|patch|release)\b"
    r"|\b(?:we|it|this|that|i)\s+(?:now\s+|also\s+)?(?:added|adds|introduced|introduces|"
    r"updated|changed|removed|fixed|replaced|migrated)\b"
    r"|\b(?:was|were)\s+\w+ed\b",
    re.I,
)

# Personal documents describe one person, not company policy. A résumé or
# cover letter can mention a named project as a neutral fact; it cannot set a
# rule the company must follow or report an incident the company had. A chat
# export or incident thread can be first-person without being a personal
# document, so the weak body signals only apply to document-like sources.
PERSONAL_SOURCE_TYPES = {
    "doc",
    "document",
    "email",
    "email_export",
    "pdf",
    "repo_file",
    "text",
    "upload",
    "web_page",
}
PERSONAL_TITLE_RE = re.compile(
    r"\b(?:resume|résumé|curriculum\s+vitae|cv|cover[ _-]?letter|"
    r"personal\s+(?:statement|letter|history))\b",
    re.I,
)
PERSONAL_SALUTATION_RE = re.compile(r"^\s*(?:dear\b|to\s+whom\s+it\s+may\s+concern\b)", re.I | re.M)
PERSONAL_SIGN_OFF_RE = re.compile(
    r"^\s*(?:sincerely|best\s+regards|kind\s+regards|regards|respectfully|"
    r"yours\s+(?:sincerely|faithfully|truly)|thank\s+you\s+for\s+your\s+"
    r"(?:time|consideration))\b",
    re.I | re.M,
)
JOB_APPLICATION_RE = re.compile(
    r"\b(?:i(?:'m| am)\s+writing\s+to\s+apply|apply(?:ing)?\s+for\s+(?:the|a|an)?\s*"
    r"[a-z][\w -]{0,40}?\s+(?:role|position|job)|job\s+application|cover\s+letter|"
    r"hiring\s+(?:team|manager)|recruit(?:er|ment)|(?:work|professional)\s+experience|"
    r"curriculum\s+vitae|references\s+available)\b",
    re.I,
)
FIRST_PERSON_RE = re.compile(r"\b(?:i|me|my|mine|myself)\b", re.I)
FIRST_PERSON_NARRATION_RE = re.compile(
    r"(?:^|[.!?]\s+)(?:i|i['’](?:m|ve|d|ll)|my|me)\b"
    r"|\bi\s+(?:designed|built|led|created|wrote|developed|architected|launched|shipped|"
    r"migrated|implemented|introduced|added|fixed|reduced|improved|managed|owned|ran|"
    r"caused|made|saw|noticed|discovered|found|helped|tested|deployed|investigated|"
    r"resolved|handled|chose|picked|prefer|recommend|suggest|"
    r"am|was|have|had|understand|think|believe|feel|know|learned|worked|currently|also|"
    r"most)\b",
    re.I,
)
EVALUATIVE_FIRST_PERSON_RE = re.compile(
    r"\b(?:i\s+(?:am|feel|believe|think|understand|hope|love|enjoy|prefer|want|aspire)|"
    r"my\s+(?:passion|goal|dream|objective|experience|background)|most\s+proud|"
    r"passionate|excited)\b",
    re.I,
)
# A title-cased product ("AgentGate"), an acronym ("SAP"), or a named service
# ("checkout-api") is concrete enough to keep as a neutral personal fact.
PROJECT_NAME_RE = re.compile(
    r"\b(?:[A-Z][a-z0-9]*(?:[A-Z][a-z0-9]*)+|[A-Z]{2,}"
    r"|[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*"
    r"[-_](?:service|api|app|platform|engine|gateway|system|tool))\b"
)
# An incident is an event, not a sentence that happens to contain "policy" or
# "layer". A bare "error handling" is a topic; "an error occurred" is an event.
INCIDENT_EVENT_RE = re.compile(
    r"\b(?:fail(?:ed|s|ure|ures)?|outages?|"
    r"incidents?\b(?!\s+(?:response|process|policy|plan|management|commander|report|"
    r"review|postmortem|playbook|runbook|handling|preparedness|readiness))|"
    r"time(?:d?\s*out|outs?)|crash(?:ed|es)?|rolled?\s+back|rollbacks?|regressed|"
    r"regressions?|downtime|broke|broken|errored|took\s+down|brought\s+down)\b"
    r"|\b(?:returned|threw|emitted|logged|raised|produced|experienced|saw|had)\s+"
    r"(?:\w+\s+){0,2}errors?\b"
    r"|\berrors?\b(?=\s+(?:occurred|happened|spiked|surged|caused|took|forced|"
    r"broke|appeared|rose|increased|during|after|in\s+the))\b",
    re.I,
)


def extract_atomic_memories(
    title: str,
    content: str,
    source_type: str,
    metadata: dict[str, Any],
) -> list[MemoryCandidate]:
    """Extract only source-backed statements that are safe to promote.

    Repository code is interpreted structurally. It is never split into
    arbitrary "sentences", which previously promoted CSS, JSX, validation
    errors, and incomplete expressions into company policy.
    """

    path = str(metadata.get("path") or title)
    name = Path(path).name.casefold()
    suffix = Path(path).suffix.casefold()
    source_type = source_type.casefold()
    candidates: list[MemoryCandidate] = []

    if source_type == "repository_metadata":
        candidates.extend(_repository_metadata(content))
    elif source_type == "repo_file":
        if suffix in DOC_SUFFIXES:
            candidates.extend(_markdown_structure(content))
            candidates.extend(
                _prose_candidates(
                    content,
                    personal=_is_personal_document(title, content, source_type),
                )
            )
        elif name in CONFIG_NAMES or suffix in {".json", ".toml", ".yaml", ".yml"}:
            candidates.extend(_configuration_candidates(name, content))
        elif suffix in CODE_SUFFIXES:
            candidates.extend(_code_candidates(path, content))
    elif source_type in PROSE_SOURCE_TYPES:
        candidates.extend(_markdown_structure(content))
        candidates.extend(
            _prose_candidates(
                content,
                personal=_is_personal_document(title, content, source_type),
            )
        )

    return _deduplicate(candidates)[:40]


def _repository_metadata(content: str) -> list[MemoryCandidate]:
    values: dict[str, str] = {}
    for line in content.splitlines():
        key, separator, value = line.partition(":")
        if separator and value.strip():
            values[key.strip().casefold()] = value.strip()
    repository = values.get("repository") or values.get("name") or "repository"
    output: list[MemoryCandidate] = []
    if description := values.get("description"):
        output.append(("fact", repository, f"{repository}: {description}", 0.92))
    if language := values.get("primary language"):
        output.append(
            ("fact", f"{repository} technology", f"{repository} primarily uses {language}.", 0.96)
        )
    if branch := values.get("default branch"):
        output.append(
            (
                "config",
                f"{repository} default branch",
                f"{repository}'s default branch is {branch}.",
                0.98,
            )
        )
    if owner := values.get("owner"):
        output.append(("ownership", repository, f"{repository} is owned by {owner}.", 0.96))
    if sha := values.get("latest commit sha"):
        message = values.get("latest commit message", "")
        statement = f"The latest indexed commit for {repository} is {sha}"
        if message:
            statement += f" ({message})"
        output.append(("fact", f"{repository} latest commit", statement + ".", 0.98))
    return output


def _markdown_structure(content: str) -> list[MemoryCandidate]:
    output: list[MemoryCandidate] = []
    for raw in content.splitlines():
        line = raw.strip()
        if not line:
            continue
        prose = line.lstrip("-*#> \t")
        endpoint = (
            ENDPOINT_RE.search(line.replace("`", ""))
            if not PROSE_LABEL_RE.match(prose)
            and not IMPERATIVE_POLICY_RE.match(prose)
            and _is_assertion(prose)
            else None
        )
        if endpoint:
            method, path = endpoint.groups()
            detail = _after_dash(line)
            statement = f"{method.upper()} {path} is an API endpoint"
            if detail:
                statement += f" for {detail.rstrip('.')}."
            else:
                statement += "."
            output.append(("fact", f"{method.upper()} {path}", statement, 0.96))
        if line.startswith("|") and line.endswith("|"):
            cells = [cell.strip().strip("`") for cell in line.strip("|").split("|")]
            if (
                len(cells) >= 3
                and cells[0]
                and not set(cells[0]) <= {"-", ":"}
                and cells[0].casefold() not in {"service", "module", "name"}
                and SERVICE_NAME_RE.fullmatch(cells[0])
            ):
                statement = (
                    f"{cells[0]} is implemented in {cells[1]} and is responsible for "
                    f"{cells[2].rstrip('.')}."
                )
                output.append(("fact", cells[0].casefold(), statement, 0.96))
    return output


def _configuration_candidates(name: str, content: str) -> list[MemoryCandidate]:
    output: list[MemoryCandidate] = []
    if name == "package.json":
        try:
            payload = json.loads(content)
        except json.JSONDecodeError:
            return []
        for section in ("dependencies", "devDependencies"):
            for dependency, version in sorted((payload.get(section) or {}).items()):
                output.append(
                    (
                        "dependency",
                        dependency.casefold(),
                        f"The project depends on {dependency} ({version}).",
                        0.98,
                    )
                )
        scripts = payload.get("scripts") or {}
        for script_name in ("build", "dev", "start", "test"):
            if command := scripts.get(script_name):
                output.append(
                    (
                        "procedure",
                        f"npm {script_name}",
                        f"The npm {script_name} script runs `{command}`.",
                        0.96,
                    )
                )
        return output
    if name == "requirements.txt":
        for raw in content.splitlines():
            line = raw.strip()
            if not line or line.startswith(("#", "-", "git+")):
                continue
            dependency = re.split(r"[<>=!~;\[]", line, maxsplit=1)[0].strip()
            if dependency:
                output.append(
                    (
                        "dependency",
                        dependency.casefold(),
                        f"The Python service depends on {line}.",
                        0.98,
                    )
                )
        return output
    if name == ".env.example":
        for raw in content.splitlines():
            match = re.match(r"^\s*([A-Z][A-Z0-9_]{2,})\s*=", raw)
            if match:
                variable = match.group(1)
                output.append(
                    (
                        "config",
                        variable.casefold(),
                        f"{variable} is a supported configuration variable.",
                        0.96,
                    )
                )
        return output
    return _compose_dependencies(content) if name.startswith(("compose", "docker-compose")) else []


def _compose_dependencies(content: str) -> list[MemoryCandidate]:
    output: list[MemoryCandidate] = []
    current = ""
    in_services = False
    in_depends = False
    for raw in content.splitlines():
        if re.match(r"^services:\s*$", raw):
            in_services = True
            continue
        service = re.match(r"^\s{2}([A-Za-z][\w-]+):\s*$", raw) if in_services else None
        if service:
            current = service.group(1)
            output.append(
                ("fact", current.casefold(), f"{current} is a Docker Compose service.", 0.98)
            )
            in_depends = False
            continue
        if current and re.match(r"^\s{4}depends_on:\s*$", raw):
            in_depends = True
            continue
        dependency = re.match(r"^\s{6}(?:-\s*)?([A-Za-z][\w-]+)(?::.*)?$", raw)
        if in_depends and dependency:
            target = dependency.group(1)
            output.append(
                (
                    "dependency",
                    current.casefold(),
                    f"{current} depends on {target}.",
                    0.98,
                )
            )
        elif raw.strip() and len(raw) - len(raw.lstrip()) <= 4:
            in_depends = False
    return output


def _code_candidates(path: str, content: str) -> list[MemoryCandidate]:
    output: list[MemoryCandidate] = []
    for method, route in [*PY_ROUTE_RE.findall(content), *JS_ROUTE_RE.findall(content)]:
        output.append(
            (
                "fact",
                f"{method.upper()} {route}",
                f"{method.upper()} {route} is implemented in {path}.",
                0.98,
            )
        )
    declared_services = re.findall(
        r"""(?im)^\s*(?:SERVICE_NAME|APP_NAME|WORKER_NAME)\s*(?::[^=]+)?=\s*
        ["']([^"']+)["']""",
        content,
        re.X,
    )
    for service in sorted(set(declared_services)):
        if not SERVICE_NAME_RE.fullmatch(service):
            continue
        output.append(
            (
                "fact",
                service.casefold(),
                f"{service} is declared by {path}.",
                0.94,
            )
        )
    if path.casefold().endswith(".py"):
        output.extend(_python_docstrings(path, content))
    return output


def _is_test_path(path: str) -> bool:
    """True for test files, whose docstrings describe the tests, not the system."""
    parts = Path(path).parts
    name = parts[-1].casefold() if parts else ""
    return "tests" in parts[:-1] or name.startswith("test_") or name.endswith("_test.py")


def _restates_name(first: str, name: str) -> bool:
    """True when a docstring only repeats the symbol name, e.g. "The decision."."""
    words = re.sub(r"[^a-z0-9]+", " ", first.casefold()).strip()
    words = re.sub(r"^(?:the|a|an)\s+", "", words)
    compact = words.replace(" ", "")
    targets = {name.casefold(), name.rsplit(".", 1)[-1].casefold()}
    return any(compact == target.replace(" ", "") for target in targets)


def _python_docstrings(path: str, content: str) -> list[MemoryCandidate]:
    if _is_test_path(path):
        return []
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return []
    output: list[MemoryCandidate] = []

    def emit(node: ast.AST, kind: str, name: str) -> None:
        doc = ast.get_docstring(node, clean=True)
        if not doc:
            return
        first = " ".join(doc.split()).split(". ", 1)[0].rstrip(".")
        if not 18 <= len(first) <= 300 or _looks_like_code(first) or _restates_name(first, name):
            return
        output.append(
            (
                "fact",
                f"{Path(path).name}:{name}".casefold(),
                f"{kind} `{name}` ({path}): {first}.",
                0.86,
            )
        )

    module_doc = ast.get_docstring(tree, clean=True)
    if module_doc:
        for candidate in _prose_candidates(module_doc):
            output.append((candidate[0], candidate[1], candidate[2], min(candidate[3], 0.9)))
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            emit(node, "Class", node.name)
            for child in node.body:
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                    emit(child, "Method", f"{node.name}.{child.name}")
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            emit(node, "Function", node.name)
    return output


# A line that opens its own block: a blank line, list item, quote, heading,
# table row, or code fence. Anything else continues the line above it.
_BLOCK_START_RE = re.compile(r"^\s*(?:$|[-*+>#|]|\d+[.)]\s|```|~~~)")


def _unwrap(content: str) -> str:
    """Rejoin sentences that hard wrapping split across lines.

    Docstrings, commit messages and Markdown wrap prose at ~80 columns. Split
    at every newline, "an answer whose / process died must not hold imports
    back." became the policy "process died must not hold imports back." —
    a fragment that briefings then cited as a rule needing approval.
    """
    lines: list[str] = []
    fenced = False
    for line in content.splitlines():
        stripped = line.strip()
        fence = stripped.startswith(("```", "~~~"))
        joinable = (
            lines
            and not fenced
            and not fence
            and not _BLOCK_START_RE.match(line)
            and lines[-1].strip()
            and not re.match(r"^\s*(?:#|\||```|~~~)", lines[-1])
            and not lines[-1].rstrip().endswith(":")
        )
        if joinable:
            lines[-1] = f"{lines[-1].rstrip()} {stripped}"
        else:
            lines.append(line)
        if fence:
            fenced = not fenced
    return "\n".join(lines)


def _prose_candidates(content: str, *, personal: bool = False) -> list[MemoryCandidate]:
    output: list[MemoryCandidate] = []
    for raw in re.split(r"(?<=[.!?])\s+|\n+", _unwrap(content)):
        text = re.sub(r"^[-*#>\s]+", "", raw).strip().strip("`")
        label = PROSE_LABEL_RE.match(text)
        statement = text[label.end() :] if label else text
        imperative_policy = IMPERATIVE_POLICY_RE.match(statement)
        first_person = _is_first_person_narration(statement)
        lower = statement.casefold()
        if (
            (len(text) < 18 and not imperative_policy)
            or len(text) > 600
            or len(statement) < 12
            or text.endswith(":")
            or text.startswith("|")
            or (not (label or imperative_policy) and ENDPOINT_RE.search(text))
            or re.search(r"\b(demo|fixture|placeholder|example only|sample data)\b", lower)
            or not _is_assertion(statement, labeled=bool(label))
            or _looks_like_code(statement)
        ):
            continue
        kind, confidence = "", 0.0
        if label:
            if label[1].casefold() == "decision":
                kind, confidence = "decision", 0.92
            elif not first_person:
                kind, confidence = "policy", 0.9
        elif imperative_policy and not first_person:
            kind, confidence = "policy", 0.9
        elif re.search(r"\b(decided|decision|we will|should|must use|use .+ instead)\b", lower):
            kind, confidence = "decision", 0.92
        elif _is_normative_policy(statement) and not first_person:
            kind, confidence = "policy", 0.9
        elif not first_person and re.search(
            r"\b(owner|owns|owned by|maintained by|responsible for)\b", lower
        ):
            kind, confidence = "ownership", 0.9
        elif not first_person and re.search(
            r"\b(depends on|connects to|uses kafka|uses redis)\b", lower
        ):
            kind, confidence = "dependency", 0.88
        elif (
            not first_person
            and re.search(r"\b(run|install|deploy|start|configure)\b", lower)
            and "`" in raw
        ):
            kind, confidence = "procedure", 0.84
        elif _is_incident_event(statement) and not first_person:
            kind, confidence = "incident", 0.86
        elif re.search(
            r"\b(prototype|application|app|service|tool)\b.{0,100}"
            r"\b(turns|provides|manages|handles|creates|generates)\b",
            lower,
        ):
            kind, confidence = "fact", 0.88
        elif PRESENT_FACT_RE.match(statement) or re.search(
            r"\b(is|are|uses|built with|powered by|defaults to|listens on)\b", lower
        ):
            kind, confidence = "fact", 0.82
        if kind and (not personal or _keep_personal_candidate(kind, statement)):
            output.append((kind, _subject(text), text, confidence))
    return output


def _is_personal_document(title: str, content: str, source_type: str = "") -> bool:
    """True when a prose source is one person's résumé, letter, or narration.

    Cheap signals only: the title, a salutation or sign-off, job-application
    phrases, and first-person density. A postmortem that happens to say "I"
    is still an engineering record because it names an event.
    """
    heading = title or ""
    body = content or ""
    if PERSONAL_TITLE_RE.search(heading):
        return True
    # A chat thread or issue can be first-person without being someone's
    # résumé; only document-like sources get the weaker body signals.
    if source_type and source_type.casefold() not in PERSONAL_SOURCE_TYPES:
        return False
    salutation = bool(PERSONAL_SALUTATION_RE.search(body))
    sign_off = bool(PERSONAL_SIGN_OFF_RE.search(body))
    applications = len(JOB_APPLICATION_RE.findall(body))
    first_person = len(FIRST_PERSON_RE.findall(body))
    words = len(re.findall(r"[A-Za-z][A-Za-z'’\-]*", body))
    density = first_person / words if words else 0.0
    if (salutation or sign_off) and (applications or first_person >= 2):
        return True
    if applications >= 2 and first_person >= 2:
        return True
    return first_person >= 4 and density >= 0.05 and not INCIDENT_EVENT_RE.search(body)


def _is_first_person_narration(text: str) -> bool:
    """True for "I designed", "I am most proud", "I understand" narration."""
    return bool(FIRST_PERSON_NARRATION_RE.search(text))


def _is_incident_event(text: str) -> bool:
    """An incident needs an event word, not just "policy" or "layer" prose."""
    return bool(INCIDENT_EVENT_RE.search(text))


def _keep_personal_candidate(kind: str, statement: str) -> bool:
    """Personal documents contribute at most neutral facts about named projects."""
    if kind != "fact" or not PROJECT_NAME_RE.search(statement):
        return False
    return not (
        _is_first_person_narration(statement) and EVALUATIVE_FIRST_PERSON_RE.search(statement)
    )


def _is_normative_policy(text: str) -> bool:
    """True only when the modal constrains an actor or action, not narration."""
    if POLICY_NARRATION_RE.search(text):
        return False
    if POLICY_MUST_RE.search(text) or POLICY_MAY_NOT_RE.search(text):
        return True
    if POLICY_ALLOWED_RE.search(text):
        return True
    required_to = POLICY_REQUIRED_TO_RE.search(text)
    return bool(required_to and POLICY_ACTOR_RE.search(required_to.group(1)))


def _is_assertion(text: str, *, labeled: bool = False) -> bool:
    if not labeled and re.match(r"^we should\b", text, re.I):
        return False
    return not text.rstrip("`*\"')").endswith("?") and not NON_ASSERTION_RE.search(text)


def _looks_like_code(text: str) -> bool:
    lowered = text.casefold()
    if re.match(
        r"^(?:if|elif|else|for|while|return|raise|def|class|const|let|var|function|"
        r"import|from|export|set[A-Z_]|await|async|print\s*\(|yield|lambda|"
        r"[.#][\w-]+\s*\{)",
        text,
    ):
        return True
    if any(marker in text for marker in ("=>", "</", "/>", "className=", "self.", "});", "])")):
        return True
    if text.count("{") != text.count("}") or text.count("(") != text.count(")"):
        return True
    if re.match(r"^[\w-]+\s*:\s*[^:]+;?$", text):
        return True
    # A call with arguments in the middle of prose is pasted code, not a rule:
    # "logger.error(...)", "client.get(url)", "foo(timeout=10_000)". The name
    # must touch its opening bracket so ordinary prose like "service (beta)"
    # is not mistaken for a call. Backticked code ("call `refresh_index()`"),
    # URLs ("?id=deploy") and plurals ("requester(s)") are prose conventions,
    # so they are removed before these two checks.
    bare = re.sub(r"`[^`]*`|https?://\S+", " ", text)
    if re.search(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\((?!e?s\))[^()]*\)", bare):
        return True
    # Assignments and keyword arguments ("failed = ...", "timeout=10_000")
    # turn code identifiers such as "failed" into phantom incidents.
    if re.search(r"(?<![=!<>])=(?!=)", bare):
        return True
    if lowered.startswith(("http ", "write_json(", "seterror(", "valueerror(")):
        return True
    return bool(re.search(r"[;{}]\s*$", text))


def _subject(text: str) -> str:
    subject = re.split(
        r"\b(?:is|are|uses|should|must|depends|failed|was|will)\b",
        text,
        maxsplit=1,
        flags=re.I,
    )[0].strip(" :-`\"'")
    return (subject or "source statement").casefold()[:120]


def _after_dash(line: str) -> str:
    parts = re.split(r"\s+[—-]\s+", line, maxsplit=1)
    return re.sub(r"\[[^\]]+\]\([^)]*\)", "", parts[1]).strip() if len(parts) == 2 else ""


def _deduplicate(candidates: list[MemoryCandidate]) -> list[MemoryCandidate]:
    output: list[MemoryCandidate] = []
    seen: set[tuple[str, str]] = set()
    for kind, subject, content, confidence in candidates:
        key = (kind, " ".join(content.casefold().split()))
        if key in seen:
            continue
        seen.add(key)
        output.append((kind, subject, content, confidence))
    return output
