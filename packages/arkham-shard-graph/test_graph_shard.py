"""Build and explore a small graph through the public shard methods."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree import ElementTree

import pytest

from arkham_shard_graph import GraphShard


@pytest.mark.asyncio
async def test_graph_shard(monkeypatch):
    shard = GraphShard()
    await shard.initialize(SimpleNamespace(get_service=lambda _: None))
    try:
        project = "test-project"
        ids = ["a", "b", "c"]
        entities = [
            {"id": key, "label": key.upper(), "entity_type": "PERSON"} for key in ids
        ]
        pairs = {
            ("a", "b"): {"count": 2, "document_ids": ["doc1", "doc2"]},
            ("b", "c"): {"count": 1, "document_ids": ["doc3"]},
        }
        monkeypatch.setattr(shard.builder, "_get_entities", AsyncMock(return_value=entities))
        monkeypatch.setattr(shard.builder, "_get_co_occurrences", AsyncMock(return_value=pairs))
        graph = await shard.build_graph(project, min_co_occurrence=1)
        assert {n.entity_id for n in graph.nodes} == set(ids)
        stats = await shard.calculate_statistics(project)
        assert (stats.node_count, stats.edge_count, stats.connected_components) == (3, 2, 1)
        for metric in ("degree", "pagerank"):
            results = await shard.calculate_centrality(project, metric=metric, limit=5)
            assert results[0].entity_id == "b"
        path = await shard.find_path(project, source="a", target="c")
        assert path.path == ids
        communities, _ = await shard.detect_communities(project, min_size=2)
        assert communities
        neighbors = await shard.get_neighbors(entity_id="b", project_id=project, depth=1, limit=5)
        assert neighbors["neighbor_count"] == 2
        data = json.loads(await shard.export_graph(project, format="json"))
        assert len(data["nodes"]) == 3
        for format_name in ("graphml", "gexf"):
            document = ElementTree.fromstring(await shard.export_graph(project, format=format_name))
            assert len(document.findall(".//{*}edge")) == 2
    finally:
        await shard.shutdown()
