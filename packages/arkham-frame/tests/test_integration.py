"""
Integration tests for worker-shard wiring.

Tests real file processing through workers:
- ExtractWorker: PDF/DOCX text extraction
- NERWorker: Entity extraction
- EmbedWorker: Text embeddings
- LightWorker: Text normalization

Usage:
    # Quick test (no file processing)
    python tests/test_integration.py

    # Full test with real files
    python tests/test_integration.py --full

    # Test specific worker
    python tests/test_integration.py --worker extract
    python tests/test_integration.py --worker ner
    python tests/test_integration.py --worker embed
    python tests/test_integration.py --worker light
"""

import asyncio
import pytest
import json
import os
import sys
import tempfile
from pathlib import Path

# Test configuration
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/arkham")


async def get_db_pool():
    """Get async PostgreSQL connection pool."""
    import asyncpg
    try:
        pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
        return pool
    except Exception as e:
        print(f"PostgreSQL connection failed: {e}")
        print("Make sure PostgreSQL is running")
        return None


async def cleanup_test_jobs(pool, prefix="integration-test"):
    """Clean up test jobs from database."""
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM arkham_jobs.jobs WHERE id LIKE $1",
            f"{prefix}-%"
        )


async def wait_for_job_completion(pool, job_id: str, timeout: float = 30.0) -> dict:
    """Wait for job to complete and return result."""
    elapsed = 0.0
    interval = 0.2

    while elapsed < timeout:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status, result, last_error AS error FROM arkham_jobs.jobs WHERE id = $1",
                job_id
            )
            if row and row["status"] in ["completed", "failed", "dead"]:
                return {
                    "status": row["status"],
                    "result": row["result"] or "{}",
                    "error": row["error"],
                }
        await asyncio.sleep(interval)
        elapsed += interval

    return {"status": "timeout"}


async def enqueue_job(pool, pool_name: str, job_id: str, payload: dict, priority: int = 1):
    """Enqueue a job to a worker pool."""
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO arkham_jobs.jobs (id, pool, payload, priority, status)
            VALUES ($1, $2, $3, $4, 'pending')
            ON CONFLICT (id) DO UPDATE SET
                status = 'pending',
                payload = EXCLUDED.payload,
                priority = EXCLUDED.priority
        """, job_id, pool_name, json.dumps(payload), priority)

    print(f"  Enqueued job {job_id} to {pool_name}")


# =============================================================================
# Test: LightWorker
# =============================================================================

async def probe_light_worker(pool) -> bool:
    """Test LightWorker text processing."""
    print("\n--- Testing LightWorker (cpu-light) ---")

    job_id = "integration-test-light-1"

    # Test 'process' task (all-in-one) which returns normalized_text
    await enqueue_job(pool, "cpu-light", job_id, {
        "task": "process",
        "text": "  Hello   World!  This\thas\tweird   spacing.  ",
    })

    result = await wait_for_job_completion(pool, job_id, timeout=10)

    if result.get("status") == "completed":
        result_data = json.loads(result.get("result", "{}"))
        normalized = result_data.get("normalized_text", "")
        language = result_data.get("language", "unknown")
        quality = result_data.get("quality_score", 0)

        print(f"  Input:  '  Hello   World!  This\\thas\\tweird   spacing.  '")
        print(f"  Output: '{normalized}'")
        print(f"  Language: {language}, Quality: {quality}")

        if "Hello World!" in normalized and "weird spacing" in normalized:
            print("  PASS: Text normalized correctly")
            return True
        else:
            print(f"  FAIL: Unexpected normalized output")
            return False
    else:
        print(f"  FAIL: Job status = {result.get('status')}")
        if result.get("error"):
            print(f"  Error: {result.get('error')}")
        return False


# =============================================================================
# Test: NERWorker
# =============================================================================

async def probe_ner_worker(pool) -> bool:
    """Test NERWorker entity extraction."""
    print("\n--- Testing NERWorker (cpu-ner) ---")

    job_id = "integration-test-ner-1"

    test_text = "John Smith met with Apple CEO Tim Cook in New York on January 15, 2024."

    await enqueue_job(pool, "cpu-ner", job_id, {
        "text": test_text,
        "doc_id": "test-doc-1",
    })

    result = await wait_for_job_completion(pool, job_id, timeout=30)

    if result.get("status") == "completed":
        result_data = json.loads(result.get("result", "{}"))
        entities = result_data.get("entities", [])
        entity_count = result_data.get("entity_count", 0)

        print(f"  Input: '{test_text}'")
        print(f"  Found {entity_count} entities:")

        for ent in entities[:5]:
            print(f"    - {ent.get('text')}: {ent.get('label')}")

        # Check for expected entities
        entity_texts = [e.get("text") for e in entities]
        expected = ["John Smith", "Apple", "Tim Cook", "New York"]
        found = sum(1 for e in expected if any(e in t for t in entity_texts))

        if found >= 2:
            print(f"  PASS: Found {found}/4 expected entities")
            return True
        else:
            print(f"  FAIL: Only found {found}/4 expected entities")
            return False
    else:
        print(f"  FAIL: Job status = {result.get('status')}")
        if result.get("error"):
            print(f"  Error: {result.get('error')}")
        return False


# =============================================================================
# Test: EmbedWorker
# =============================================================================

async def probe_embed_worker(pool) -> bool:
    """Test EmbedWorker embedding generation."""
    print("\n--- Testing EmbedWorker (gpu-embed) ---")

    job_id = "integration-test-embed-1"

    await enqueue_job(pool, "gpu-embed", job_id, {
        "text": "This is a test sentence for embedding generation.",
    })

    result = await wait_for_job_completion(pool, job_id, timeout=60)

    if result.get("status") == "completed":
        result_data = json.loads(result.get("result", "{}"))
        embedding = result_data.get("embedding", [])
        dimensions = result_data.get("dimensions", 0)
        model = result_data.get("model", "unknown")

        print(f"  Model: {model}")
        print(f"  Dimensions: {dimensions}")
        print(f"  Embedding preview: [{embedding[0]:.4f}, {embedding[1]:.4f}, ...]")

        if dimensions > 0 and len(embedding) == dimensions:
            print(f"  PASS: Generated {dimensions}-dim embedding")
            return True
        else:
            print(f"  FAIL: Invalid embedding dimensions")
            return False
    else:
        print(f"  FAIL: Job status = {result.get('status')}")
        if result.get("error"):
            print(f"  Error: {result.get('error')}")
        return False


# =============================================================================
# Test: ExtractWorker
# =============================================================================

async def probe_extract_worker(pool) -> bool:
    """Test ExtractWorker text extraction."""
    print("\n--- Testing ExtractWorker (cpu-extract) ---")

    # Create a simple test text file
    with tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False) as f:
        f.write("This is a test document.\n")
        f.write("It has multiple lines.\n")
        f.write("The ExtractWorker should read this text.")
        test_file = f.name

    try:
        job_id = "integration-test-extract-1"

        await enqueue_job(pool, "cpu-extract", job_id, {
            "file_path": test_file,
        })

        result = await wait_for_job_completion(pool, job_id, timeout=30)

        if result.get("status") == "completed":
            result_data = json.loads(result.get("result", "{}"))
            text = result_data.get("text", "")
            success = result_data.get("success", False)

            print(f"  File: {test_file}")
            print(f"  Extracted {len(text)} characters")
            print(f"  Preview: '{text[:50]}...'")

            if success and "test document" in text:
                print("  PASS: Text extracted correctly")
                return True
            else:
                print("  FAIL: Extraction failed or text mismatch")
                return False
        else:
            print(f"  FAIL: Job status = {result.get('status')}")
            if result.get("error"):
                print(f"  Error: {result.get('error')}")
            return False
    finally:
        # Cleanup
        os.unlink(test_file)


# =============================================================================
# Main
# =============================================================================

def get_worker_classes():
    from arkham_frame.workers import LightWorker
    from arkham_shard_parse.workers.ner_worker import NERWorker
    from arkham_shard_embed.workers.embed_worker import EmbedWorker
    from arkham_shard_ingest.workers.extract_worker import ExtractWorker

    return {"light": LightWorker, "ner": NERWorker, "embed": EmbedWorker, "extract": ExtractWorker}


async def run_tests(workers: list[str] = None, with_workers: bool = False):
    """Run integration tests."""
    print("=" * 60)
    print("SHATTERED Worker Integration Tests")
    print("=" * 60)

    # Connect to PostgreSQL
    pool = await get_db_pool()
    if not pool:
        return False

    # Cleanup old test data
    print("\nCleaning up old test data...")
    await cleanup_test_jobs(pool)

    # If running with workers, spawn them
    worker_tasks = []
    if with_workers:
        print("\nSpawning workers...")
        worker_classes = get_worker_classes()

        for name, cls in worker_classes.items():
            if workers and name not in workers:
                continue
            worker = cls(database_url=DATABASE_URL, worker_id=f"test-{name}-worker")
            worker.idle_timeout = 60.0
            task = asyncio.create_task(worker.run())
            worker_tasks.append((worker, task))
            print(f"  Started {name} worker")

        # Give workers time to register
        await asyncio.sleep(1.0)

    # Run tests
    results = {}

    test_map = {
        "light": probe_light_worker,
        "ner": probe_ner_worker,
        "embed": probe_embed_worker,
        "extract": probe_extract_worker,
    }

    for name, test_fn in test_map.items():
        if workers and name not in workers:
            continue

        try:
            results[name] = await test_fn(pool)
        except Exception as e:
            print(f"\n--- Testing {name}Worker ---")
            print(f"  ERROR: {e}")
            results[name] = False

    # Shutdown workers
    if worker_tasks:
        print("\nShutting down workers...")
        for worker, task in worker_tasks:
            worker._shutdown_event.set()
        await asyncio.gather(*[t for _, t in worker_tasks], return_exceptions=True)

    # Cleanup
    await cleanup_test_jobs(pool)
    await pool.close()

    # Summary
    print("\n" + "=" * 60)
    print("RESULTS")
    print("=" * 60)

    passed = sum(1 for v in results.values() if v)
    total = len(results)

    for name, result in results.items():
        status = "PASS" if result else "FAIL"
        print(f"  {name:10} {status}")

    print(f"\n  {passed}/{total} tests passed")
    print("=" * 60)

    return passed == total


@pytest.mark.asyncio
@pytest.mark.parametrize("name,probe", [
    ("light", probe_light_worker), ("ner", probe_ner_worker),
    ("embed", probe_embed_worker), ("extract", probe_extract_worker),
])
async def test_worker_queue_roundtrip(name, probe, db_pool, worker_database_url, monkeypatch):
    """Use the real worker and queue without model downloads in automated tests."""
    from types import SimpleNamespace

    cls = get_worker_classes()[name]
    if name == "ner":
        def nlp(text):
            entities = [
                SimpleNamespace(text=t, label_="PERSON", start_char=text.index(t),
                                end_char=text.index(t) + len(t))
                for t in ("John Smith", "Tim Cook")
            ]
            return SimpleNamespace(ents=entities)
        monkeypatch.setattr(cls, "_get_nlp", staticmethod(lambda: nlp))
    elif name == "embed":
        def encode(text, **kwargs):
            return SimpleNamespace(tolist=lambda: [float(len(text)), 1.0])
        monkeypatch.setattr(cls, "_get_model", staticmethod(
            lambda: (SimpleNamespace(encode=encode), "test-model", 2)
        ))

    worker = cls(database_url=worker_database_url, worker_id=f"test-{name}")
    task = asyncio.create_task(worker.run())
    try:
        assert await probe(db_pool)
    finally:
        worker._shutdown_event.set()
        await asyncio.wait_for(task, timeout=15)


def main():
    """Main entry point."""
    import argparse

    parser = argparse.ArgumentParser(description="Worker integration tests")
    parser.add_argument(
        "--worker",
        choices=["light", "ner", "embed", "extract"],
        help="Test specific worker only",
    )
    parser.add_argument(
        "--with-workers",
        action="store_true",
        help="Spawn workers automatically (for CI)",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Run full test suite with all workers",
    )

    args = parser.parse_args()

    workers = [args.worker] if args.worker else None
    with_workers = args.with_workers or args.full

    success = asyncio.run(run_tests(workers=workers, with_workers=with_workers))
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
