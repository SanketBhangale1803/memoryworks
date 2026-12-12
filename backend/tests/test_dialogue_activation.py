import json

from app.core.config import settings
from app.graph import activation
from app.graph.dialogue import dialogue_links
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService


def chunk(session, speaker, text):
    return {
        "id": f"chunk-{session}",
        "item_id": session,
        "text": f"2024-01-01\n{speaker}: {text}",
        "metadata_json": json.dumps({"session_date_time": "2024-01-01", "dia_ids": [session]}),
    }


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
