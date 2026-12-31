"""SQLite graph storage used when GRAPH_STORE=local."""

import json
import os
import sqlite3
import threading
import uuid
from types import SimpleNamespace

def obj(**values):
    return SimpleNamespace(**values)


def _page(items, limit, cursor):
    offset = int(cursor or 0)
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("invalid graph page")
    data = items[offset:offset + limit]
    headers = {}
    if offset + len(data) < len(items):
        headers["zep-next-cursor"] = str(offset + len(data))
    return obj(data=data, headers=headers)


class LocalGraphStore:
    def __init__(self, path=None):
        self.path = path or os.path.join(os.path.dirname(__file__), "../../uploads/graphs.sqlite3")
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS graphs(id TEXT PRIMARY KEY, name TEXT, ontology TEXT);
            CREATE TABLE IF NOT EXISTS nodes(id TEXT PRIMARY KEY, graph_id TEXT, name TEXT, labels TEXT, summary TEXT, attributes TEXT);
            CREATE TABLE IF NOT EXISTS edges(id TEXT PRIMARY KEY, graph_id TEXT, name TEXT, fact TEXT, source TEXT, target TEXT, attributes TEXT);
            CREATE TABLE IF NOT EXISTS episodes(id TEXT PRIMARY KEY, graph_id TEXT, text TEXT, processed INTEGER);
        """)
        self.db.commit()

    def close(self):
        self.db.close()

    def create_graph(self, graph_id, name):
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO graphs VALUES(?,?,?)", (graph_id, name, "{}")); self.db.commit()

    def set_ontology(self, graph_id, ontology):
        with self.lock:
            self.db.execute("UPDATE graphs SET ontology=? WHERE id=?", (json.dumps(ontology), graph_id)); self.db.commit()

    def add_entities(self, graph_id, entities, edges):
        with self.lock:
            self._add_entities(graph_id, entities, edges)

    def _add_entities(self, graph_id, entities, edges):
        by_name = {}
        for entity in entities:
            name = str(entity.get("name", "")).strip()
            if not name: continue
            row = self.db.execute("SELECT id FROM nodes WHERE graph_id=? AND lower(name)=lower(?)", (graph_id, name)).fetchone()
            node_id = row["id"] if row else str(uuid.uuid4())
            labels = list(dict.fromkeys(["Entity", entity.get("type", "Node")]))
            self.db.execute("INSERT OR REPLACE INTO nodes VALUES(?,?,?,?,?,?)", (node_id, graph_id, name, json.dumps(labels), entity.get("summary", ""), json.dumps(entity.get("attributes", {}))))
            by_name[name.lower()] = node_id
        for edge in edges:
            def node_id(name):
                key = str(name).lower()
                if key not in by_name:
                    row = self.db.execute(
                        "SELECT id FROM nodes WHERE graph_id=? AND lower(name)=?",
                        (graph_id, key),
                    ).fetchone()
                    by_name[key] = row["id"] if row else None
                return by_name[key]

            source = node_id(edge.get("source", ""))
            target = node_id(edge.get("target", ""))
            if source and target:
                self.db.execute("INSERT INTO edges VALUES(?,?,?,?,?,?,?)", (str(uuid.uuid4()), graph_id, edge.get("type", "related_to"), edge.get("fact", ""), source, target, json.dumps(edge.get("attributes", {}))))
        self.db.commit()

    def _node(self, row):
        return obj(uuid_=row["id"], uuid=row["id"], name=row["name"], labels=json.loads(row["labels"]), summary=row["summary"], attributes=json.loads(row["attributes"]))

    def _edge(self, row):
        return obj(uuid_=row["id"], uuid=row["id"], name=row["name"], fact=row["fact"], source_node_uuid=row["source"], target_node_uuid=row["target"], attributes=json.loads(row["attributes"]))

    def list_nodes(self, graph_id):
        with self.lock:
            return [self._node(r) for r in self.db.execute("SELECT * FROM nodes WHERE graph_id=?", (graph_id,))]

    def list_edges(self, graph_id):
        with self.lock:
            return [self._edge(r) for r in self.db.execute("SELECT * FROM edges WHERE graph_id=?", (graph_id,))]

    def search(self, graph_id, query, scope="edges", limit=10):
        with self.lock:
            terms = set(query.lower().split())
            def score(text): return sum(text.lower().count(term) for term in terms)
            nodes = self.list_nodes(graph_id)
            edges = self.list_edges(graph_id)
            nodes.sort(key=lambda n: score(n.name + " " + n.summary), reverse=True)
            edges.sort(key=lambda e: score(e.name + " " + e.fact), reverse=True)
            nodes = [n for n in nodes if score(n.name + " " + n.summary)][:limit] if scope == "nodes" else []
            edges = [e for e in edges if score(e.name + " " + e.fact)][:limit] if scope != "nodes" else []
            return obj(nodes=nodes, edges=edges)

    def _ask(self, prompt, text):
        from .llm_client import LLMClient, LLMResponseError
        try:
            result = LLMClient().chat_json([{"role": "user", "content": prompt + text}], max_tokens=4096)
        except LLMResponseError as error:
            lines = text.splitlines()
            if error.finish_reason != "length" or len(lines) < 2:
                raise
            # a higher cap would outlast the client's 600 s timeout on a local model
            half = len(lines) // 2
            parts = [self._ask(prompt, "\n".join(part)) for part in (lines[:half], lines[half:])]
            return [found for part in parts for found in part[0]], [found for part in parts for found in part[1]]
        return tuple(result[key] if isinstance(result.get(key), list) else [] for key in ("entities", "edges"))

    def extract(self, graph_id, text):
        ontology = json.loads(self.db.execute("SELECT ontology FROM graphs WHERE id=?", (graph_id,)).fetchone()[0] or "{}")
        schema = {"entities": [{"name": "", "type": "", "summary": "", "attributes": {}}], "edges": [{"source": "", "target": "", "type": "", "fact": "", "attributes": {}}]}
        prompt = ("Extract every named entity and supported relation from the text. Use only entity types and edge types in the ontology. "
                  "Return JSON matching the schema. Do not invent names or facts.\nOntology: " + json.dumps(ontology, ensure_ascii=False) +
                  "\nSchema: " + json.dumps(schema) + "\nText:\n")
        extracted_entities, extracted_edges = self._ask(prompt, text)
        entity_types = {item["name"] for item in ontology.get("entity_types", [])
                        if isinstance(item, dict) and isinstance(item.get("name"), str)}
        edge_types = {item["name"] for item in ontology.get("edge_types", [])
                      if isinstance(item, dict) and isinstance(item.get("name"), str)}
        entities = [item for item in extracted_entities if isinstance(item, dict)
                    and isinstance(item.get("type"), str) and item["type"] in entity_types]
        edges = [item for item in extracted_edges if isinstance(item, dict)
                 and isinstance(item.get("type"), str) and item["type"] in edge_types
                 and item.get("source") and item.get("target")]
        self.add_entities(graph_id, entities, edges)


class LocalZepClient:
    """Small Zep-shaped adapter for the methods MiroFish calls."""
    def __init__(self, path=None):
        self.store = LocalGraphStore(path)
        self.graph = _Graph(self.store)
        self.batch = _Batch(self.store)


class _Graph:
    def __init__(self, store):
        self.store = store
        self.node = _Node(store)
        self.edge = _Edge(store)
        self.episode = _Episode(store)
    def create(self, graph_id, name, **kwargs): self.store.create_graph(graph_id, name)
    def get(self, graph_id): return obj(graph_id=graph_id)
    def delete(self, graph_id):
        for table in ("nodes", "edges", "episodes"): self.store.db.execute(f"DELETE FROM {table} WHERE graph_id=?", (graph_id,))
        self.store.db.execute("DELETE FROM graphs WHERE id=?", (graph_id,)); self.store.db.commit()
    def set_ontology(self, graph_ids, entities, edges=None):
        ontology = {"entity_types": [{"name": k} for k in entities], "edge_types": [{"name": k} for k in (edges or {})]}
        for graph_id in graph_ids: self.store.set_ontology(graph_id, ontology)
    def search(self, graph_id, query, limit=10, scope="edges", **kwargs): return self.store.search(graph_id, query, scope, limit)
    def add(self, graph_id, data, **kwargs):
        episode_id = str(uuid.uuid4()); self.store.db.execute("INSERT INTO episodes VALUES(?,?,?,1)", (episode_id, graph_id, data)); self.store.db.commit(); self.store.extract(graph_id, data); return obj(uuid_=episode_id, uuid=episode_id)


class _Node:
    def __init__(self, store):
        self.store = store
        self.with_raw_response = obj(get_by_graph_id=self._page)
    def _page(self, graph_id, limit=100, cursor=None, **kwargs): return _page(self.store.list_nodes(graph_id), limit, cursor)
    def get(self, uuid_, **kwargs):
        row = self.store.db.execute("SELECT * FROM nodes WHERE id=?", (uuid_,)).fetchone()
        if not row: raise LookupError(uuid_)
        return self.store._node(row)
    def get_edges(self, node_uuid, **kwargs):
        row = self.store.db.execute("SELECT graph_id FROM nodes WHERE id=?", (node_uuid,)).fetchone()
        return self.store.list_edges(row["graph_id"]) if row else []


class _Edge:
    def __init__(self, store): self.store, self.with_raw_response = store, None; self.with_raw_response = obj(get_by_graph_id=self._page)
    def _page(self, graph_id, limit=100, cursor=None, **kwargs): return _page(self.store.list_edges(graph_id), limit, cursor)


class _Episode:
    def __init__(self, store): self.store = store
    def get(self, uuid_, **kwargs):
        row = self.store.db.execute("SELECT * FROM episodes WHERE id=?", (uuid_,)).fetchone()
        if not row: raise LookupError(uuid_)
        return obj(processed=bool(row["processed"]))


class _Batch:
    def __init__(self, store): self.store = store; self.items = {}
    def create(self, metadata=None):
        batch_id = str(uuid.uuid4()); self.items[batch_id] = {"metadata": metadata or {}, "rows": [], "status": "draft"}; return obj(batch_id=batch_id)
    def add(self, batch_id, items):
        batch = self.items[batch_id]; out = []
        for item in items:
            episode_id = str(uuid.uuid4()); batch["rows"].append((item.graph_id, item.data, episode_id)); out.append(obj(episode_uuid=episode_id, sequence_index=len(batch["rows"])-1))
        return out
    def process(self, batch_id):
        rows = self.items[batch_id]["rows"]
        for graph_id, text, episode_id in rows:
            self.store.db.execute("INSERT INTO episodes VALUES(?,?,?,1)", (episode_id, graph_id, text))
        self.store.db.commit()
        if rows:
            self.store.extract(rows[0][0], "\n".join(text for _, text, _ in rows))
        self.items[batch_id]["status"] = "succeeded"
    def get(self, batch_id, **kwargs): return obj(status=self.items.get(batch_id, {"status": "draft"})["status"])
    def list(self, **kwargs): return obj(batches=[], next_cursor=None)
    def list_items(self, batch_id, **kwargs):
        items = [obj(sequence_index=index, episode_uuid=episode_id, source_uuid=episode_id, status="succeeded")
                 for index, (_, _, episode_id) in enumerate(self.items[batch_id]["rows"])]
        return obj(items=items, next_cursor=None)
