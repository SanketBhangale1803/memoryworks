import json

from app.core.config import settings
from app.graph import activation, graph_ranker
from app.graph.attributes import transcript_keys
from app.graph.dialogue import dialogue_links
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.retrieval import semantic


def chunk(session, speaker, text):
    return {
        "id": f"chunk-{session}",
        "item_id": session,
        "text": f"2024-01-01\n{speaker}: {text}",
        "metadata_json": json.dumps({"session_date_time": "2024-01-01", "dia_ids": [session]}),
    }


def test_semantic_session_survives_activation_and_dialogue_cutoff(graph, monkeypatch):
    class LocalModel:
        model_name = "local-test"
        semantic = True

        def embed_query(self, text):
            return [1.0, 0.0]

    model = LocalModel()
    monkeypatch.setattr(semantic, "get_semantic_provider", lambda: model)
    monkeypatch.setattr(graph_ranker, "get_semantic_provider", lambda: model)
    monkeypatch.setattr(settings, "hcag_activation", "on")
    monkeypatch.setattr(activation, "_hot_set", activation.HotSet(100_000))
    adapter = HCAGAdapter(graph)
    project = IngestionService(graph, adapter).create_project("Journal")
    records = [
        chunk("travel", "Rae", "I spent a fortnight in Oslo."),
        chunk("other", "Rae", "I bought a vacation guide."),
    ]
    for record, vector in zip(records, ([1.0, 0.0], [0.0, 1.0]), strict=True):
        record.update(
            embedding=vector, embedding_model=model.model_name, source_title=record["item_id"]
        )
    monkeypatch.setattr(graph, "list_nodes", lambda *args, **kw: records)
    monkeypatch.setattr(graph, "neighbour_items", lambda *args, **kw: [])
    monkeypatch.setattr(
        graph,
        "activation_chunks_for_items",
        lambda p, ids: [r for r in records if r["item_id"] in ids],
    )
    candidates, trace = activation.activate(graph, project, "Where did Rae vacation?")
    assert trace.sources[0] == ("travel", 1.0)
    assert len(candidates) == 2
    assert all("activation_rank" not in record for record in records)
    hits = adapter.retrieve_context(project, "Where did Rae vacation?")
    hit = next(h for h in hits if h.chunk_id == "chunk-travel")
    assert hit.metadata["score_components"]["semantic_support"] > 0
    assert not hit.metadata["score_components"].get("dialogue")


def test_semantic_support_is_bounded_and_excludes_other_models_and_documents(monkeypatch):
    class LocalModel:
        model_name = "local-test"
        semantic = True

        def embed_query(self, text):
            return [1.0, 0.0]

    model = LocalModel()
    monkeypatch.setattr(graph_ranker, "get_semantic_provider", lambda: model)
    records = [
        dict(
            chunk(str(i), "Ari", "Annual report"),
            embedding=[1.0, 0.0],
            embedding_model=model.model_name,
            source_title=str(i),
            activation_rank=i + 1 if i < 5 else None,
        )
        for i in range(6)
    ]

    def boosted():
        hits = graph_ranker.rank_records(
            records, "Annual report", None, 6, rerank=False, corpus=(6, {})
        )
        return [h.chunk_id for h in hits if h.metadata["score_components"].get("semantic_support")]

    assert len(boosted()) == 5
    for r in records[1:]:
        r["embedding_model"] = "old"
    assert boosted() == ["chunk-0"]
    model.semantic = False
    assert not boosted()
    model.semantic = True
    records[0]["metadata_json"] = "{}"
    assert not boosted()


def test_named_speaker_and_cross_session_entity_outweigh_a_name_alone():
    records = [
        chunk("one", "Rae", "My mentor Jules moved to Lisbon."),
        chunk("two", "Jules", "My new institute opens in June."),
        chunk("three", "Eve", "I saw the old library in Lisbon."),
        chunk("four", "Eve", "Thank you Rae!"),
        chunk("five", "Eve", "I need a mentor."),
    ]
    scores, names = dialogue_links(records, "Who is Rae's mentor?")
    assert {"jules", "lisbon"} <= set(names)
    assert scores["chunk-one"] > scores["chunk-five"]
    assert scores["chunk-two"] > 0 and scores["chunk-three"] > 0
    assert not scores.get("chunk-four")


def test_category_expansion_is_directional_and_scoped_to_the_speaker():
    records = [
        chunk("one", "Ari", "I take pottery classes."),
        chunk("two", "Ari", "I play the guitar."),
        chunk("three", "Kai", "I play the flute."),
    ]
    assert "speaker:ari:hobby" in transcript_keys(records[0]["text"])
    scores, keys = dialogue_links(records, "What are Ari's hobbies?")
    assert set(scores) == {"chunk-one"}
    assert "speaker:ari:hobby" in keys
    scores, keys = dialogue_links(records, "Which instruments does Ari play?")
    assert scores["chunk-two"] > scores["chunk-three"]
    assert "speaker:ari:instrument" in keys
    scores, _ = dialogue_links(records, "Who owns a guitar?")
    assert set(scores) == {"chunk-two"}


def test_repeated_entity_survives_pivot_cap_across_dates_in_one_upload():
    seed = chunk("first", "Jo", "My mentor met Ari, Ben, Cal and Zoe.")
    linked = chunk("next", "Zoe", "I lead the robotics workshop.")
    linked["item_id"] = seed["item_id"]
    linked["metadata_json"] = linked["metadata_json"].replace("2024-01-01", "2024-01-02")
    linked["text"] = linked["text"].replace("2024-01-01", "2024-01-02")
    scores, keys = dialogue_links([seed, linked], "Who did Jo's mentor meet?")
    assert len(keys) <= 3 and "zoe" in keys
    assert scores["chunk-first"] > scores["chunk-next"] > 0


def test_list_keeps_firsthand_examples_across_sessions_ahead_of_questions(graph, monkeypatch):
    monkeypatch.setattr(settings, "hcag_activation", "on")
    adapter = HCAGAdapter(graph)
    service = IngestionService(graph, adapter)
    project = service.create_project("Rehearsal notes")
    turns = [
        *(f"Ari: Did I tell you about the instruments in room {n}?" for n in range(6)),
        "Ari: My clarinet needs a repair.",
        "Ari: I play the violin.",
        "Lee: I play the flute.",
    ]
    for index, turn in enumerate(turns, 1):
        date = f"2025-03-{index:02d}"
        service.ingest_item(
            project,
            "document",
            date,
            f"{date}\n{turn}",
            metadata={"transcript": {"date_time": date, "dia_ids": [str(index)]}},
        )
    hits = adapter.retrieve_context(project, "Which instruments has Ari played?")
    assert {"7", "8"} <= {hit.metadata["dia_ids"][0] for hit in hits[:5]}


def test_list_does_not_follow_a_greeting_into_every_session():
    records = [
        chunk("one", "Ari", "Lee, I play the violin. How about you?"),
        chunk("two", "Lee", "I moved downtown."),
        chunk("three", "Ari", "Do you play the flute?"),
        chunk("four", "Ari", "Many people visit the park."),
    ]
    scores, keys = dialogue_links(records, "How many instruments does Ari play?")
    assert set(scores) == {"chunk-one"}
    assert "lee" not in keys
    assert "speaker:ari:instrument" in keys


def test_recommendations_find_personal_experience_without_keyword_overlap():
    records = [
        chunk("first", "Jo", "I love playing the violin."),
        chunk("other", "Sam", "I prefer playing the cello."),
        chunk("last", "Jo", "I usually travel by bus."),
    ]
    scores, keys = dialogue_links(records, "Would Jo enjoy a guitar?")
    assert scores["chunk-first"] > scores["chunk-other"]
    assert scores["chunk-first"] > scores["chunk-last"]
    assert "speaker:jo:instrument" in keys
    scores, keys = dialogue_links(records, "What might Jo enjoy?")
    assert set(scores) == {"chunk-first", "chunk-last"}
    assert not keys
    assert dialogue_links(records, "Does Jo own a guitar?") == ({}, [])
    assert dialogue_links(records, "What might Jo and Sam enjoy?") == ({}, [])


def test_inference_uses_known_attributes_and_avoids_sentence_starters_as_links():
    records = [
        chunk("concert", "Jo", "Recently I joined a choir in Bergen."),
        chunk("trip", "Kai", "We toured Bergen."),
        chunk("noise", "Kai", "Recently I ordered some lamps."),
    ]
    scores, keys = dialogue_links(records, "Would Jo consider a musical activity?")
    assert "speaker:jo:music" in keys and "bergen" in keys
    assert "recently" not in keys
    assert scores["chunk-concert"] > scores["chunk-trip"] > 0
    assert "chunk-noise" not in scores
    # A factual query still requires the named instance.
    assert dialogue_links(records, "Did Jo direct a musical?") == ({}, [])


def test_inference_restores_a_silent_e_without_indexing_the_derived_word():
    record = chunk("lesson", "Ari", "I play the flute.")
    scores, keys = dialogue_links([record], "Would Ari want to be a flutist?")
    assert set(scores) == {"chunk-lesson"}
    assert "speaker:ari:instrument" in keys
    assert "flutist" not in record["text"]


def test_only_matching_dated_turn_gets_a_temporal_boost():
    records = [
        chunk("plain", "Rae", "I passed the exam.\nRae: Snow fell yesterday (7 May 2023)."),
        chunk("dated", "Rae", "I passed the exam yesterday (7 May 2023)."),
        chunk("other", "Kai", "I passed the exam yesterday (7 May 2023)."),
        chunk("unrelated", "Rae", "Snow fell yesterday (7 May 2023)."),
    ]
    scores, _ = dialogue_links(records, "When did Rae pass the exam?")
    assert scores["chunk-dated"] > scores["chunk-plain"] > scores["chunk-other"]
    assert "chunk-unrelated" not in scores
    scores, _ = dialogue_links(records, "Did Rae pass the exam?")
    assert scores["chunk-dated"] == scores["chunk-plain"]


def test_when_query_ranks_the_grounded_event_first(graph, monkeypatch):
    monkeypatch.setattr(settings, "hcag_activation", "on")
    adapter = HCAGAdapter(graph)
    service = IngestionService(graph, adapter)
    project = service.create_project("Workshop")
    for index, suffix in enumerate(["", " yesterday", " with friends"], start=1):
        date = f"2024-01-0{index}"
        service.ingest_item(
            project,
            "document",
            date,
            f"{date}\nJo: I finished the sculpture{suffix}.",
            metadata={"transcript": {"date_time": date, "dia_ids": [str(index)]}},
        )
    hits = adapter.retrieve_context(project, "When did Jo finish the sculpture?")
    assert hits[0].metadata["dia_ids"] == ["2"]
    assert "yesterday (1 January 2024)" in hits[0].text


def test_entity_expansion_is_one_bounded_hop_and_does_not_mutate_cached_turns(monkeypatch):
    seed = chunk("first", "Alex", "My mentor grew up in Bergen.")
    linked = chunk("next", "Jess", "We left Bergen for Madrid.")

    class Store:
        def __init__(self):
            self.calls = []

        def activate_sources(self, project, vector, terms, *, limit, **kwargs):
            assert project == "p"
            self.calls.append(terms)
            if len(self.calls) == 1:
                return [("first", 1.0)]
            assert terms == ["bergen"] and limit <= 6
            return [("next", 0.5)]

        def neighbour_items(self, *args, **kwargs):
            return []

        def activation_chunks_for_items(self, project, ids):
            return [record for record in [seed, linked] if record["item_id"] in ids]

        def nearest_chunks(self, *args, **kwargs):
            return []

    monkeypatch.setattr(activation, "SOURCE_LIMIT", 1)
    monkeypatch.setattr(activation, "_hot_set", activation.HotSet(100_000))
    store = Store()
    records, trace = activation.activate(store, "p", "Where did Alex's mentor live?")
    assert len(store.calls) == 2
    assert trace.neighbours == ["next"]
    assert [record["id"] for record in records] == ["chunk-first", "chunk-next"]
    assert all(record["dialogue_score"] > 0 for record in records)
    assert "dialogue_score" not in seed and "dialogue_score" not in linked


def test_retrieval_keeps_linked_session_and_drops_name_only_match(graph, monkeypatch):
    monkeypatch.setattr(settings, "hcag_activation", "on")
    adapter = HCAGAdapter(graph)
    service = IngestionService(graph, adapter)
    project = service.create_project("Field trip")
    for index, turn in enumerate(
        [
            "Alex: My mentor grew up in Bergen.",
            "Jess: We visited Bergen in autumn.",
            "Alex: My bicycle is blue.",
        ],
        start=1,
    ):
        date = f"2024-02-0{index}"
        service.ingest_item(
            project,
            "document",
            date,
            f"{date}\n{turn}",
            metadata={"transcript": {"date_time": date, "dia_ids": [str(index)]}},
        )
    hits = adapter.retrieve_context(project, "Where did Alex's mentor grow up?")
    assert [item.metadata["dia_ids"] for item in hits] == [["1"], ["2"]]


def test_attribute_queries_connect_sessions_even_without_the_category_word(graph, monkeypatch):
    monkeypatch.setattr(settings, "hcag_activation", "on")
    adapter = HCAGAdapter(graph)
    service = IngestionService(graph, adapter)
    project = service.create_project("Household notes")
    turns = [
        "Ada: My dog Pippin needs another walk.",
        "Ada: I adopted a cat called Rosie.",
        "Ada: My parrot likes to sing.",
        "Rin: My hamster is sleeping.",
        "Ada: I enrolled in a counseling program.",
        "Ada: We ordered a laptop and a monitor.",
        *(f"Rin: The dog in room {number} went outside." for number in range(10)),
    ]
    for index, turn in enumerate(turns, start=1):
        date = f"2025-02-{index:02d}"
        service.ingest_item(
            project,
            "document",
            date,
            f"{date}\n{turn}",
            metadata={"transcript": {"date_time": date, "dia_ids": [str(index)]}},
        )
    hits = adapter.retrieve_context(project, "How many pets does Ada have?")
    assert {item.metadata["dia_ids"][0] for item in hits[:3]} == {"1", "2", "3"}
    assert all("pet" not in item.text for item in hits)
    career = adapter.retrieve_context(project, "What is Ada's career path?")
    assert "counseling program" in career[0].text
    equipment = adapter.retrieve_context(project, "What equipment did Ada order?")
    assert "laptop" in equipment[0].text
    chunks = graph.list_nodes(project, "KnowledgeChunk")
    assert "speaker:ada:pet" in chunks[0]["search_terms"]
    assert "speaker:ada:pet" not in chunks[3]["search_terms"]

    # Force a saturated first pass and remove vector recall. The indexed
    # speaker/attribute probe must recover the other sessions on its own.
    monkeypatch.setattr(activation, "SOURCE_LIMIT", 1)
    monkeypatch.setattr(graph, "nearest_chunks", lambda *args, **kwargs: [])
    candidates, trace = activation.activate(graph, project, "How many pets does Ada have?")
    assert trace.widened
    assert len(trace.neighbours) <= activation.NEIGHBOUR_LIMIT
    assert {chunk["id"] for chunk in chunks[:3]} <= {c["id"] for c in candidates}
