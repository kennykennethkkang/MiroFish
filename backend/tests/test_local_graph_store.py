from app.utils.local_graph_store import LocalGraphStore
from app.utils.local_graph_store import LocalZepClient
from concurrent.futures import ThreadPoolExecutor

import httpx
import openai
import pytest

from app.utils.llm_client import LLMClient, LLMResponseError


def test_local_graph_store_persists_graph_and_searches(tmp_path):
    store = LocalGraphStore(str(tmp_path / "graphs.sqlite3"))
    store.create_graph("g1", "Test graph")
    store.set_ontology("g1", {"entity_types": [{"name": "Person"}], "edge_types": []})
    store.add_entities("g1", [{"name": "Ada Lovelace", "type": "Person", "summary": "Designs a card app"}], [])
    store.close()

    reopened = LocalGraphStore(str(tmp_path / "graphs.sqlite3"))
    nodes = reopened.list_nodes("g1")
    assert nodes[0].name == "Ada Lovelace"
    assert reopened.search("g1", "card app", scope="nodes").nodes[0].name == "Ada Lovelace"
    reopened.close()


def test_local_batch_items_match_zep_contract(tmp_path):
    client = LocalZepClient(str(tmp_path / "batch.sqlite3"))
    client.graph.create(graph_id="g1", name="Test graph")
    client.store.extract = lambda graph_id, text: None
    batch = client.batch.create()
    added = client.batch.add(batch.batch_id, [
        type("Item", (), {"graph_id": "g1", "data": "chunk one"})(),
        type("Item", (), {"graph_id": "g1", "data": "chunk two"})(),
    ])
    client.batch.process(batch.batch_id)

    result = client.batch.list_items(batch_id=batch.batch_id)
    assert [item.sequence_index for item in result.items] == [0, 1]
    assert [item.episode_uuid for item in result.items] == [item.episode_uuid for item in added]
    assert all(item.status == "succeeded" for item in result.items)
    client.store.close()


def test_local_search_is_safe_for_parallel_profile_reads(tmp_path):
    store = LocalGraphStore(str(tmp_path / "parallel.sqlite3"))
    store.create_graph("g1", "Test graph")
    store.add_entities("g1", [{"name": f"Person {i}", "type": "Person", "summary": "card collector"} for i in range(20)], [])
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda scope: store.search("g1", "card collector", scope=scope), ["nodes", "edges"] * 20))
    assert all(result is not None for result in results)
    store.close()


def test_local_graph_pages_nodes_and_edges(tmp_path):
    client = LocalZepClient(str(tmp_path / "pages.sqlite3"))
    client.graph.create(graph_id="g1", name="Test graph")
    client.store.add_entities("g1", [
        {"name": "Ada", "type": "Person"},
        {"name": "Grace", "type": "Person"},
        {"name": "Linus", "type": "Person"},
    ], [
        {"source": "Ada", "target": "Grace", "type": "KNOWS"},
        {"source": "Grace", "target": "Linus", "type": "KNOWS"},
    ])

    nodes = client.graph.node.with_raw_response.get_by_graph_id("g1", limit=2)
    assert len(nodes.data) == 2
    assert nodes.headers["zep-next-cursor"] == "2"
    nodes2 = client.graph.node.with_raw_response.get_by_graph_id("g1", limit=2, cursor="2")
    assert [node.name for node in nodes2.data] == ["Linus"]
    assert not nodes2.headers

    edges = client.graph.edge.with_raw_response.get_by_graph_id("g1", limit=1)
    assert len(edges.data) == 1
    assert edges.headers["zep-next-cursor"] == "1"
    client.store.close()


def test_local_extraction_keeps_only_ontology_types(tmp_path, monkeypatch):
    from app.utils.llm_client import LLMClient

    store = LocalGraphStore(str(tmp_path / "ontology.sqlite3"))
    store.create_graph("g1", "Test graph")
    store.set_ontology("g1", {
        "entity_types": [{"name": "Person"}],
        "edge_types": [{"name": "OWNS"}],
    })
    monkeypatch.setattr(LLMClient, "chat_json", lambda *args, **kwargs: {
        "entities": [
            {"name": "Ada", "type": "Person"},
            {"name": "Grace", "type": "Person"},
            {"name": "Unknown", "type": "Alien"},
        ],
        "edges": [
            {"source": "Ada", "target": "Grace", "type": "OWNS", "fact": "Ada owns it"},
            {"source": "Ada", "target": "Grace", "type": "", "fact": "Other relation"},
        ],
    })

    store.extract("g1", "Ada owns the card.")

    assert [node.name for node in store.list_nodes("g1")] == ["Ada", "Grace"]
    assert [edge.name for edge in store.list_edges("g1")] == ["OWNS"]
    store.close()


def test_truncated_extraction_splits_the_text(tmp_path, monkeypatch):
    store = LocalGraphStore(str(tmp_path / "split.sqlite3"))
    store.create_graph("g1", "Test graph")
    store.set_ontology("g1", {"entity_types": [{"name": "Person"}], "edge_types": [{"name": "KNOWS"}]})
    people = ["Ada", "Grace", "Linus"]

    def chat_json(self, messages, **kwargs):
        text = messages[0]["content"].split("\nText:\n")[1]
        found = [name for name in people if name in text]
        if len(found) > 1:
            raise LLMResponseError("truncated", finish_reason="length")
        return {"entities": [{"name": name, "type": "Person"} for name in found],
                "edges": [{"source": "Ada", "target": "Linus", "type": "KNOWS"}] if "Ada" in found else []}

    monkeypatch.setattr(LLMClient, "chat_json", chat_json)
    store.extract("g1", "Ada knows him\nGrace\nLinus")

    assert [node.name for node in store.list_nodes("g1")] == people
    assert len(store.list_edges("g1")) == 1
    store.close()


@pytest.mark.parametrize("error, message", [
    (LLMResponseError("unusable answer", finish_reason="length"), "unusable answer"),
    (LLMResponseError("unusable answer", finish_reason="stop"), "unusable answer"),
    (openai.APITimeoutError(httpx.Request("POST", "http://localhost")), "timed out"),
])
def test_failed_extraction_fails_the_build(tmp_path, monkeypatch, error, message):
    from app.services import graph_builder

    client = LocalZepClient(str(tmp_path / "failed.sqlite3"))
    client.graph.create(graph_id="g1", name="Test graph")
    monkeypatch.setattr(graph_builder, "get_zep_client", lambda api_key: client)

    def chat_json(*args, **kwargs):
        raise error

    monkeypatch.setattr(LLMClient, "chat_json", chat_json)
    builder = graph_builder.GraphBuilderService(api_key="test")

    with pytest.raises(RuntimeError, match=message):
        builder.add_text_batches("g1", ["chunk one", "chunk two"])
    assert client.store.list_nodes("g1") == []
    client.store.close()
