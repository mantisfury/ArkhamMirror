"""Exercise matrix ownership and child relationships with synthetic case data."""
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from arkham_frame.middleware.tenant import set_current_tenant_id
from arkham_frame.services.database import DatabaseService
from arkham_shard_ach.matrix import MatrixManager
from arkham_shard_ach.models import (
    ACHMatrix, ConsistencyRating, Evidence, FailureMode, FailureModeType, Hypothesis,
    PremortemAnalysis, Rating, ScenarioDriver, ScenarioIndicator, ScenarioNode, ScenarioTree,
)
from arkham_shard_ach.shard import ACHShard


@pytest.fixture
def ach():
    supplied = os.environ.get("ARKHAM_TEST_DATABASE_URL")
    if not supplied:
        pytest.skip("Set ARKHAM_TEST_DATABASE_URL for the PostgreSQL case-ownership check")
    base = make_url(supplied).set(drivername="postgresql+psycopg2")
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    name = "arkham_ach_test_" + uuid4().hex
    engine = create_engine(base.set(database=name))
    with admin.connect() as conn:
        conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
    try:
        shard = ACHShard()
        shard._db = DatabaseService.__new__(DatabaseService)
        shard._db._engine = engine
        shard._db._connected = True
        yield shard
    finally:
        set_current_tenant_id(None)
        engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE "{name}"')
        admin.dispose()


@pytest.mark.asyncio
async def test_matrix_cache_and_children_follow_the_parent_organization(ach):
    await ach._create_schema()
    first, second = uuid4(), uuid4()
    set_current_tenant_id(first)
    manager = MatrixManager(ach)
    matrix = ACHMatrix(id="m1", title="Training plan")
    matrix.hypotheses.append(Hypothesis(id="h1", matrix_id="m1", title="Hypothesis"))
    matrix.evidence.append(Evidence(id="e1", matrix_id="m1", description="Evidence"))
    matrix.ratings.append(Rating(matrix_id="m1", evidence_id="e1", hypothesis_id="h1",
                                 rating=ConsistencyRating.CONSISTENT))
    await ach._save_matrix(matrix)
    assert (await manager.get_matrix_async("m1")).evidence[0].id == "e1"
    assert [m.id for m in manager.list_matrices()] == ["m1"]
    tree = ScenarioTree(id="t1", matrix_id="m1", title="Scenario",
                        nodes=[ScenarioNode(id="n1", tree_id="t1", parent_id=None, title="Node",
                                            indicators=[ScenarioIndicator("i1", "n1", "Sign")])],
                        drivers=[ScenarioDriver("d1", "t1", "Driver")])
    await ach.save_scenario_tree(tree)
    premortem = PremortemAnalysis("p1", "m1", "h1", "Hypothesis", "Scenario",
        failure_modes=[FailureMode("f1", "p1", next(iter(FailureModeType)), "Reason")])
    await ach.save_premortem(premortem)
    assert (await ach.get_scenario_tree("t1")).nodes[0].indicators[0].id == "i1"
    assert (await ach.get_premortem("p1")).failure_modes[0].id == "f1"

    set_current_tenant_id(second)
    assert not manager.list_matrices()
    assert await manager.get_matrix_async("m1") is None
    assert not await ach._load_all_matrices()
    assert not await ach.get_premortems("m1")
    assert not await ach.get_scenario_trees("m1")
    assert await ach.get_scenario_tree("t1") is None
    assert await ach.get_premortem("p1") is None
    assert not await ach.delete_scenario_tree("t1")
    assert not await ach.delete_premortem("p1")
    assert not await ach._delete_matrix_from_db("m1")
    with pytest.raises(ValueError):
        await ach._save_matrix(matrix)
    with pytest.raises(ValueError):
        await ach._save_rating(matrix.ratings[0])
    with pytest.raises(ValueError):
        await ach._save_scenario_node(tree.nodes[0])

    await ach._save_matrix(ACHMatrix(id="m2", title="Other case"))
    with pytest.raises(ValueError):
        await ach._save_hypothesis(Hypothesis(id="h1", matrix_id="m2", title="Duplicate identifier"))
    with pytest.raises(ValueError):
        await ach._save_evidence(Evidence(id="e1", matrix_id="m2", description="Duplicate identifier"))
    assert [m.id for m in await manager.list_matrices_async()] == ["m2"]

    set_current_tenant_id(None)
    with pytest.raises(RuntimeError):
        await ach._save_matrix(ACHMatrix(id="m3", title="Unassigned"))
    with pytest.raises(RuntimeError):
        manager.list_matrices()

    set_current_tenant_id(first)
    fresh = await ach._load_matrix("m1")
    assert fresh.hypotheses[0].title == "Hypothesis"
    assert fresh.evidence[0].description == "Evidence"
    assert len(fresh.ratings) == 1
    fresh.title = "Edited"
    await ach._save_matrix(fresh)
    assert (await ach._load_matrix(fresh.id)).title == "Edited"
    assert await ach.delete_premortem("p1")
    assert await ach.delete_scenario_tree("t1")
    assert await ach._delete_matrix_from_db("m1")
    assert await ach._load_matrix("m1") is None
    assert await manager.get_matrix_async("m1") is None
    assert not manager.list_matrices()
