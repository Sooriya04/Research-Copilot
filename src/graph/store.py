import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, Union
import aiosqlite
import networkx as nx

from src.graph.schema import (
    GraphNode,
    NodeType,
    PaperNode,
    Relation,
    ResearchEdge,
    parse_graph_node,
)

logger = logging.getLogger(__name__)

_GLOBAL_STORES: Dict[str, "ResearchGraphStore"] = {}


def get_research_graph_store(db_path: str = "./data/research_copilot.db") -> "ResearchGraphStore":
    """Return a process-wide shared singleton ResearchGraphStore for the specified db_path."""
    norm_path = os.path.abspath(db_path)
    if norm_path not in _GLOBAL_STORES:
        _GLOBAL_STORES[norm_path] = ResearchGraphStore(db_path=db_path)
    return _GLOBAL_STORES[norm_path]


class ResearchGraphStore:
    """In-memory NetworkX DiGraph store with persistent async SQLite storage."""

    def __init__(self, db_path: str = "./data/research_copilot.db"):
        self.db_path = db_path
        self.graph: nx.DiGraph = nx.DiGraph()
        self._initialized = False

    async def _ensure_initialized(self) -> None:
        """Ensure database tables are created and graph is loaded into memory."""
        if not self._initialized:
            await self._init_db()
            await self.load_from_db()
            self._initialized = True

    async def _init_db(self) -> None:
        """Create graph_nodes and graph_edges tables if they don't exist."""
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        async with aiosqlite.connect(self.db_path, timeout=10.0) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA busy_timeout=5000;")
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS graph_nodes (
                    id TEXT PRIMARY KEY,
                    node_type TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS graph_edges (
                    source_id TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    weight REAL DEFAULT 1.0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (source_id, target_id, relation)
                );
                """
            )
            await db.commit()

    async def add_node(self, node: GraphNode, _db: Optional[Any] = None) -> None:
        """Add node to NetworkX graph with model fields as attributes and persist to SQLite.

        Pass an open aiosqlite connection as ``_db`` to avoid opening a new connection
        per call when batch-inserting (e.g., during paper ingestion).
        """
        await self._ensure_initialized()

        node_dict = node.model_dump(mode="json")
        node_type = node.node_type.value if hasattr(node.node_type, "value") else str(node.node_type)

        # Add to in-memory graph
        self.graph.add_node(node.id, **node_dict, node_obj=node)

        stmt = (
            "INSERT OR REPLACE INTO graph_nodes (id, node_type, data_json, created_at)"
            " VALUES (?, ?, ?, CURRENT_TIMESTAMP)"
        )
        params = (node.id, node_type, json.dumps(node_dict))

        if _db is not None:
            # Caller manages the connection / commit
            await _db.execute(stmt, params)
        else:
            async with aiosqlite.connect(self.db_path, timeout=10.0) as db:
                await db.execute(stmt, params)
                await db.commit()

    async def add_edge(self, edge: ResearchEdge, _db: Optional[Any] = None) -> None:
        """Add directed edge to NetworkX graph and persist to SQLite.

        Pass an open aiosqlite connection as ``_db`` to avoid opening a new connection
        per call when batch-inserting.
        """
        await self._ensure_initialized()

        rel_str = edge.relation.value if hasattr(edge.relation, "value") else str(edge.relation)

        # Add to in-memory graph
        self.graph.add_edge(
            edge.source_id,
            edge.target_id,
            relation=rel_str,
            weight=edge.weight,
            edge_obj=edge,
        )

        stmt = (
            "INSERT OR REPLACE INTO graph_edges (source_id, target_id, relation, weight, created_at)"
            " VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)"
        )
        params = (edge.source_id, edge.target_id, rel_str, edge.weight)

        if _db is not None:
            await _db.execute(stmt, params)
        else:
            async with aiosqlite.connect(self.db_path, timeout=10.0) as db:
                await db.execute(stmt, params)
                await db.commit()

    async def get_node(self, node_id: str) -> Optional[GraphNode]:
        """Return typed node from in-memory graph first, falling back to SQLite."""
        await self._ensure_initialized()

        if node_id in self.graph:
            node_data = dict(self.graph.nodes[node_id])
            if "node_obj" in node_data and node_data["node_obj"] is not None:
                return node_data["node_obj"]
            node_type = node_data.get("node_type")
            if node_type:
                clean_data = {k: v for k, v in node_data.items() if k not in ("node_obj",)}
                node_obj = parse_graph_node(node_type, clean_data)
                self.graph.nodes[node_id]["node_obj"] = node_obj
                return node_obj

        # Fallback to SQLite
        async with aiosqlite.connect(self.db_path, timeout=10.0) as db:
            async with db.execute("SELECT node_type, data_json FROM graph_nodes WHERE id = ?", (node_id,)) as cursor:
                row = await cursor.fetchone()
                if row:
                    node_type, data_json = row
                    data = json.loads(data_json)
                    node_obj = parse_graph_node(node_type, data)
                    self.graph.add_node(node_id, **data, node_obj=node_obj)
                    return node_obj

        return None

    def find_existing_paper_node(
        self,
        doi: Optional[str] = None,
        arxiv_id: Optional[str] = None,
        openalex_id: Optional[str] = None,
        title: Optional[str] = None,
        raw_id: Optional[str] = None,
    ) -> Optional[str]:
        """Find an existing PaperNode in the graph matching by normalized DOI, arXiv ID, OpenAlex ID, or title."""
        import re

        def _norm_doi(d: Optional[str]) -> str:
            if not d:
                return ""
            s = str(d).strip().lower()
            m = re.search(r"10\.\d{4,9}/[-._;()/:a-z0-9]+", s)
            return m.group(0).rstrip(".;,") if m else ""

        def _norm_arxiv(a: Optional[str]) -> str:
            if not a:
                return ""
            s = str(a).strip().lower()
            m = re.search(r"(\d{4}\.\d{4,5})", s)
            return m.group(1) if m else ""

        def _norm_openalex(o: Optional[str]) -> str:
            if not o:
                return ""
            s = str(o).strip().lower()
            m = re.search(r"(w\d+)", s)
            return m.group(1) if m else ""

        def _norm_title(t: Optional[str]) -> str:
            if not t:
                return ""
            return re.sub(r"[^a-z0-9]", "", str(t).lower())

        target_doi = _norm_doi(doi) or _norm_doi(raw_id)
        target_arxiv = _norm_arxiv(arxiv_id) or _norm_arxiv(raw_id)
        target_openalex = _norm_openalex(openalex_id) or _norm_openalex(raw_id)
        target_title = _norm_title(title)

        for nid in self.graph.nodes:
            ndata = self.graph.nodes.get(nid, {})
            ntype = str(ndata.get("node_type", "")).lower()
            if ntype != "paper":
                continue

            # 1. Match by DOI
            node_doi = _norm_doi(ndata.get("doi")) or _norm_doi(nid)
            if target_doi and node_doi and target_doi == node_doi:
                return nid

            # 2. Match by arXiv ID
            node_arxiv = _norm_arxiv(ndata.get("arxiv_id")) or _norm_arxiv(nid)
            if target_arxiv and node_arxiv and target_arxiv == node_arxiv:
                return nid

            # 3. Match by OpenAlex ID
            node_openalex = _norm_openalex(ndata.get("openalex_id")) or _norm_openalex(nid)
            if target_openalex and node_openalex and target_openalex == node_openalex:
                return nid

            # 4. Match by normalized Title (at least 15 chars)
            node_title = _norm_title(ndata.get("title"))
            if target_title and node_title and len(target_title) >= 15 and len(node_title) >= 15:
                if target_title == node_title:
                    return nid
                shorter, longer = (target_title, node_title) if len(target_title) < len(node_title) else (node_title, target_title)
                if len(shorter) >= 20 and shorter in longer:
                    return nid

        return None

    async def get_neighbors(self, node_id: str, relation: Optional[Union[str, Relation]] = None) -> List[GraphNode]:
        """Return neighboring target nodes, optionally filtered by edge relation."""
        await self._ensure_initialized()

        if node_id not in self.graph:
            return []

        rel_filter = relation.value if hasattr(relation, "value") else relation
        neighbors: List[GraphNode] = []

        for target_id in self.graph.successors(node_id):
            edge_data = self.graph.get_edge_data(node_id, target_id, default={})
            edge_rel = edge_data.get("relation")
            if rel_filter is None or edge_rel == rel_filter:
                node = await self.get_node(target_id)
                if node:
                    neighbors.append(node)

        return neighbors

    async def find_papers_using(self, method_id: str, dataset_id: str) -> List[PaperNode]:
        """Find all PaperNodes connected to both the given MethodNode and DatasetNode."""
        await self._ensure_initialized()

        papers_using_method: set[str] = set()
        papers_using_dataset: set[str] = set()

        # Check predecessors of method_id (papers pointing to method)
        if method_id in self.graph:
            for pred_id in self.graph.predecessors(method_id):
                edge_data = self.graph.get_edge_data(pred_id, method_id, default={})
                rel = edge_data.get("relation")
                if rel in (Relation.USES_METHOD.value, "uses_method", None):
                    papers_using_method.add(pred_id)

        # Check predecessors of dataset_id (papers pointing to dataset)
        if dataset_id in self.graph:
            for pred_id in self.graph.predecessors(dataset_id):
                edge_data = self.graph.get_edge_data(pred_id, dataset_id, default={})
                rel = edge_data.get("relation")
                if rel in (Relation.EVALUATES_ON.value, "evaluates_on", None):
                    papers_using_dataset.add(pred_id)

        # Intersection of paper IDs
        common_paper_ids = papers_using_method.intersection(papers_using_dataset)
        result: List[PaperNode] = []

        for pid in common_paper_ids:
            node = await self.get_node(pid)
            if isinstance(node, PaperNode):
                result.append(node)

        return result

    async def load_from_db(self) -> None:
        """On startup, load all nodes and edges from SQLite into NetworkX graph."""
        async with aiosqlite.connect(self.db_path, timeout=10.0) as db:
            # Load nodes
            async with db.execute("SELECT id, node_type, data_json FROM graph_nodes") as cursor:
                async for row in cursor:
                    node_id, node_type, data_json = row
                    try:
                        data = json.loads(data_json)
                        node_obj = parse_graph_node(node_type, data)
                        self.graph.add_node(node_id, **data, node_obj=node_obj)
                    except Exception as e:
                        logger.warning("Failed loading graph node %s: %s", node_id, e)

            # Load edges
            async with db.execute("SELECT source_id, target_id, relation, weight FROM graph_edges") as cursor:
                async for row in cursor:
                    source_id, target_id, relation, weight = row
                    try:
                        rel_enum = Relation(relation) if relation in Relation._value2member_map_ else relation
                        edge_obj = ResearchEdge(
                            source_id=source_id,
                            target_id=target_id,
                            relation=rel_enum,
                            weight=weight or 1.0,
                        )
                        self.graph.add_edge(
                            source_id,
                            target_id,
                            relation=relation,
                            weight=weight or 1.0,
                            edge_obj=edge_obj,
                        )
                    except Exception as e:
                        logger.warning("Failed loading graph edge %s->%s: %s", source_id, target_id, e)

        logger.info("Loaded graph from DB: %d nodes, %d edges", self.graph.number_of_nodes(), self.graph.number_of_edges())

    async def get_all_nodes_by_type(self, node_type: Union[NodeType, str]) -> List[GraphNode]:
        """Return all nodes of a given type."""
        await self._ensure_initialized()
        
        target_type = node_type.value if hasattr(node_type, "value") else str(node_type)
        results: List[GraphNode] = []

        for node_id in self.graph.nodes:
            node_data = self.graph.nodes[node_id]
            nt = node_data.get("node_type")
            if nt == target_type:
                node = await self.get_node(node_id)
                if node:
                    results.append(node)

        return results

    async def get_all_edges(self) -> List[ResearchEdge]:
        """Return all edges from the in-memory graph."""
        await self._ensure_initialized()
        edges: List[ResearchEdge] = []
        for u, v, data in self.graph.edges(data=True):
            edge_obj = data.get("edge_obj")
            if edge_obj:
                edges.append(edge_obj)
            else:
                rel = data.get("relation", "relates_to")
                rel_enum = Relation(rel) if rel in Relation._value2member_map_ else rel
                edges.append(
                    ResearchEdge(
                        source_id=u,
                        target_id=v,
                        relation=rel_enum,
                        weight=data.get("weight", 1.0),
                    )
                )
        return edges

    def get_scoped_edges(self, allowed_node_ids: set) -> List[ResearchEdge]:
        """Return edges whose both endpoints are in ``allowed_node_ids``.

        This is significantly faster than get_all_edges() when working with
        workspace-scoped sub-graphs because it avoids iterating the entire
        global edge list.  Operates on the already-loaded in-memory graph so
        no await is needed.
        """
        edges: List[ResearchEdge] = []
        for nid in allowed_node_ids:
            if nid not in self.graph:
                continue
            # Outgoing edges from this node to other allowed nodes
            for succ_id in self.graph.successors(nid):
                if succ_id not in allowed_node_ids:
                    continue
                data = self.graph.get_edge_data(nid, succ_id, default={})
                edge_obj = data.get("edge_obj")
                if edge_obj:
                    edges.append(edge_obj)
                else:
                    rel = data.get("relation", "relates_to")
                    rel_enum = (
                        Relation(rel) if rel in Relation._value2member_map_ else rel
                    )
                    edges.append(
                        ResearchEdge(
                            source_id=nid,
                            target_id=succ_id,
                            relation=rel_enum,
                            weight=data.get("weight", 1.0),
                        )
                    )
        return edges

    @asynccontextmanager
    async def batch_write(self):
        """Async context manager that opens a single SQLite connection for multiple add_node/add_edge calls.

        Usage::

            async with store.batch_write() as db:
                await store.add_node(node, _db=db)
                await store.add_edge(edge, _db=db)
            # commit happens automatically on __aexit__
        """
        async with aiosqlite.connect(self.db_path, timeout=10.0) as db:
            try:
                yield db
            finally:
                await db.commit()

    async def get_node_neighborhood(self, node_id: str) -> Dict[str, Any]:
        """Return the focus node, in-edges, out-edges, and direct neighbor nodes."""
        await self._ensure_initialized()
        if node_id not in self.graph:
            return {"node": None, "neighbors": [], "edges": []}

        target_node = await self.get_node(node_id)
        neighbor_nodes: Dict[str, Any] = {}
        sub_edges: List[Dict[str, Any]] = []

        # Outgoing edges
        for succ_id in self.graph.successors(node_id):
            edge_data = self.graph.get_edge_data(node_id, succ_id, default={})
            rel = edge_data.get("relation", "relates_to")
            sub_edges.append({
                "source": node_id,
                "target": succ_id,
                "relation": rel,
                "weight": edge_data.get("weight", 1.0),
                "direction": "outgoing",
            })
            if succ_id not in neighbor_nodes:
                n_obj = await self.get_node(succ_id)
                if n_obj:
                    neighbor_nodes[succ_id] = n_obj

        # Incoming edges
        for pred_id in self.graph.predecessors(node_id):
            edge_data = self.graph.get_edge_data(pred_id, node_id, default={})
            rel = edge_data.get("relation", "relates_to")
            sub_edges.append({
                "source": pred_id,
                "target": node_id,
                "relation": rel,
                "weight": edge_data.get("weight", 1.0),
                "direction": "incoming",
            })
            if pred_id not in neighbor_nodes:
                n_obj = await self.get_node(pred_id)
                if n_obj:
                    neighbor_nodes[pred_id] = n_obj

        return {
            "node": target_node,
            "neighbors": list(neighbor_nodes.values()),
            "edges": sub_edges,
        }

    async def remove_node(self, node_id: str) -> bool:
        """Remove a node and its incident edges from in-memory graph and SQLite database."""
        await self._ensure_initialized()
        if node_id in self.graph:
            self.graph.remove_node(node_id)
        async with aiosqlite.connect(self.db_path, timeout=10.0) as db:
            await db.execute("DELETE FROM graph_edges WHERE source_id = ? OR target_id = ?", (node_id, node_id))
            await db.execute("DELETE FROM graph_nodes WHERE id = ?", (node_id,))
            await db.commit()
        logger.info("Removed node %s and incident edges from ResearchGraphStore.", node_id)
        return True

    async def clear(self) -> None:
        """Clear all in-memory graph nodes/edges and truncate persistent SQLite tables."""
        await self._ensure_initialized()
        self.graph.clear()
        async with aiosqlite.connect(self.db_path, timeout=10.0) as db:
            await db.execute("DELETE FROM graph_edges")
            await db.execute("DELETE FROM graph_nodes")
            await db.commit()
        logger.info("Cleared ResearchGraphStore nodes and edges.")
