"""Verify ranking and export across a complete ACH workflow."""

import json

from arkham_shard_ach.models import ConsistencyRating
from arkham_shard_ach.matrix import MatrixManager
from arkham_shard_ach.scoring import ACHScorer
from arkham_shard_ach.export import MatrixExporter


def test_basic_workflow():
    """Test basic ACH workflow."""

    # Create matrix manager
    manager = MatrixManager()

    # Create matrix
    matrix = manager.create_matrix(
        title="Test Analysis",
        description="Testing ACH functionality",
    )

    # Add hypotheses
    h1 = manager.add_hypothesis(
        matrix_id=matrix.id,
        title="Hypothesis A",
        description="First explanation",
    )

    h2 = manager.add_hypothesis(
        matrix_id=matrix.id,
        title="Hypothesis B",
        description="Second explanation",
    )

    # Add evidence
    e1 = manager.add_evidence(
        matrix_id=matrix.id,
        description="Evidence supports A",
        source="Test source",
        credibility=0.9,
        relevance=0.9,
    )

    e2 = manager.add_evidence(
        matrix_id=matrix.id,
        description="Evidence against A",
        source="Test source 2",
        credibility=0.8,
        relevance=0.8,
    )

    # Set ratings
    manager.set_rating(
        matrix_id=matrix.id,
        evidence_id=e1.id,
        hypothesis_id=h1.id,
        rating=ConsistencyRating.HIGHLY_CONSISTENT,
        reasoning="Strongly supports H1",
    )

    manager.set_rating(
        matrix_id=matrix.id,
        evidence_id=e1.id,
        hypothesis_id=h2.id,
        rating=ConsistencyRating.NEUTRAL,
        reasoning="Not relevant to H2",
    )

    manager.set_rating(
        matrix_id=matrix.id,
        evidence_id=e2.id,
        hypothesis_id=h1.id,
        rating=ConsistencyRating.INCONSISTENT,
        reasoning="Contradicts H1",
    )

    manager.set_rating(
        matrix_id=matrix.id,
        evidence_id=e2.id,
        hypothesis_id=h2.id,
        rating=ConsistencyRating.CONSISTENT,
        reasoning="Supports H2",
    )

    # Calculate scores
    scorer = ACHScorer()
    scores = scorer.calculate_scores(matrix)
    assert [score.hypothesis_id for score in sorted(scores, key=lambda score: score.rank)] == [
        h2.id, h1.id,
    ]
    exporter = MatrixExporter()
    data = json.loads(exporter.export(matrix, "json").content)
    assert len(data["ratings"]) == 4
    for format_name in ("csv", "html", "markdown"):
        text = exporter.export(matrix, format_name).content
        assert "Evidence against A" in text
        assert "Hypothesis B" in text
