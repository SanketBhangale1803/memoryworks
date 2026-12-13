from app.audit import AuditService
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.retrieval import RetrievalService


def _project(graph):
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    project_id = ingestion.create_project("Unseen questions")
    ingestion.ingest_item(
        project_id,
        "repo_file",
        "config/database.js",
        "MongoDB stores account records. Mongoose opens the connection using MONGODB_URI.",
    )
    ingestion.ingest_item(
        project_id,
        "repo_file",
        "services/media.js",
        "Uploaded images are persisted in GridFS and their object IDs are stored with each post.",
    )
    ingestion.ingest_item(
        project_id,
        "repo_file",
        "auth/passport.js",
        "Passport Local authenticates users with a server-side session cookie.",
    )
    return hcag, project_id


def test_unrecognized_question_is_answered_without_an_intent_handler(graph):
    hcag, project_id = _project(graph)

    result = RetrievalService(hcag).ask(
        project_id,
        "Which persistence technology holds account records, and where is that configured?",
    )

    assert result["answer_kind"] == "general"
    assert "MongoDB" in result["answer"]
    assert "MONGODB_URI" in result["answer"]
    assert {item["source_title"] for item in result["evidence"]} == {"config/database.js"}
    assert result["retrieval_trace"]["universal_query_plan"]["retrieval_queries"]


def test_multi_part_unknown_question_activates_multiple_context_facets(graph):
    hcag, project_id = _project(graph)

    result = RetrievalService(hcag).ask(
        project_id,
        "Describe how images are persisted, plus how users are authenticated.",
    )

    assert "GridFS" in result["answer"]
    assert "Passport Local" in result["answer"]
    assert {item["source_title"] for item in result["evidence"]} == {
        "services/media.js",
        "auth/passport.js",
    }
    assert "authentication" in result["retrieval_trace"]["universal_query_plan"]["facets"]


def test_unknown_question_still_abstains_when_the_subject_is_absent(graph):
    hcag, project_id = _project(graph)

    result = RetrievalService(hcag).ask(
        project_id, "Which billing vendor processes international card refunds?"
    )

    assert result["answer"] == "I do not have enough company memory to answer this confidently."
    assert result["confidence"] <= 0.25
    assert result["evidence"] == []


def test_missing_local_answer_automatically_activates_authorized_workspace_context(graph):
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    frontend = ingestion.create_project("Storefront")
    platform = ingestion.create_project("Data platform")
    ingestion.ingest_item(
        frontend,
        "repo_file",
        "README.md",
        "The storefront renders the customer account experience.",
    )
    ingestion.ingest_item(
        platform,
        "repo_file",
        "docs/audit-exports.md",
        "Company audit exports are retained in the compliance-archive S3 bucket for seven years.",
    )
    retrieval = RetrievalService(hcag)

    result = retrieval.ask(
        frontend,
        "Where are company audit exports retained?",
        workspace_project_ids=[frontend, platform],
    )

    assert "compliance-archive S3 bucket" in result["answer"]
    assert {item["project_id"] for item in result["evidence"]} == {platform}
    assert result["retrieval_trace"]["scope_mode"] == "workspace"

    local_only = retrieval.ask(
        frontend,
        "Where are audit exports retained in this repo?",
        workspace_project_ids=[frontend, platform],
    )
    assert local_only["answer"] == "I do not have enough company memory to answer this confidently."


def _evidence(title: str, text: str, chunk: str):
    from app.graph.base import GraphEvidence

    return GraphEvidence(
        chunk_id=chunk,
        text=text,
        source_type="repo_file",
        source_title=title,
        source_url="",
        score=60.0,
    )


def test_a_name_no_source_mentions_is_reported_not_answered():
    from app.retrieval.universal import universal_evidence_answer

    evidence = [
        _evidence(
            "orchestration/PLAN.md",
            "Default-branch failures cluster across SHAs; production polling uses the "
            "workflow name.",
            "c1",
        )
    ]
    result = universal_evidence_answer(
        "What is the Kubernetes cluster name used in production?", evidence
    )

    assert result["answer"].startswith("Nothing in the searched sources mentions Kubernetes.")
    assert result["sufficient"] is False
    assert "Launch risks" not in result["answer"]


def test_a_named_subject_the_sources_mention_still_answers():
    from app.retrieval.universal import universal_evidence_answer

    evidence = [
        _evidence(
            "deploy/README.md",
            "The Kubernetes cluster used in production is named prod-east.",
            "c1",
        )
    ]
    result = universal_evidence_answer(
        "What is the Kubernetes cluster name used in production?", evidence
    )

    assert result["sufficient"] is True
    assert "prod-east" in result["answer"]
    assert result["answer"].startswith("**Answer from current company memory**")


def test_named_terms_skip_the_first_word_and_keep_identifiers():
    from app.retrieval.universal import named_terms

    assert named_terms("What does HCAG_ACTIVATION do?") == ["HCAG_ACTIVATION"]
    assert named_terms("Who owns Payments? And what does Stripe do?") == ["Payments", "Stripe"]
    assert named_terms("Where is the rate limiter?") == []


def test_short_names_the_sources_mention_are_found():
    from app.retrieval.universal import universal_evidence_answer

    evidence = [
        _evidence(
            "Launch channel decision",
            "The launch update must be posted to Slack after QA signs off and mention M42.",
            "c1",
        )
    ]
    result = universal_evidence_answer(
        "Post a Slack launch update about QA and migration M42.", evidence
    )

    assert not result["answer"].startswith("Nothing in the searched sources")


def test_an_instruction_naming_where_to_act_is_not_refused():
    from app.retrieval.universal import universal_evidence_answer

    evidence = [
        _evidence("Launch source", "The launch update must mention that QA approved R42.", "c1")
    ]
    result = universal_evidence_answer("Post a Slack update for release R42.", evidence)

    assert not result["answer"].startswith("Nothing in the searched sources")
