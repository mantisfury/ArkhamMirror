from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from PIL import Image

from arkham_frame.file_limits import confined_file, tenant_media_directory
from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
from arkham_shard_media_forensics import api
from arkham_shard_media_forensics.shard import MediaForensicsShard


@pytest.mark.asyncio
async def test_owned_uploads_and_analyses_require_matching_organization(tmp_path, monkeypatch):
    shard = MediaForensicsShard()
    shard._frame = SimpleNamespace(get_service=lambda key: SimpleNamespace(base_path=tmp_path))
    owner, other = uuid4(), uuid4()
    old = get_current_tenant_id()
    try:
        set_current_tenant_id(owner)
        directory = tenant_media_directory(shard._frame, owner)
        directory.mkdir(parents=True)
        image = directory / "fixture.png"
        Image.new("RGB", (2, 2)).save(image)
        sibling_dir = tenant_media_directory(shard._frame, other)
        sibling_dir.mkdir(parents=True)
        sibling = sibling_dir / "private.png"
        Image.new("RGB", (2, 2), color="red").save(sibling)
        assert confined_file(directory, "fixture.png") == image
        shard.analyze_file = AsyncMock(return_value={"id": "mine"})
        monkeypatch.setattr(api, "get_shard", lambda request: shard)
        assert await api.analyze_file_path(None, str(image), False) == {"id": "mine"}
        with pytest.raises(HTTPException) as err:
            await api.analyze_file_path(None, str(sibling), False)
        assert err.value.status_code == 404
        assert shard.analyze_file.await_count == 1

        async def lookup(query, params):
            assert "AND tenant_id = :tenant" in query
            return {"id": "mine", "file_path": str(image)} if params["tenant"] == str(owner) else None

        shard._db = SimpleNamespace(fetch_one=lookup)
        response = await api.serve_analysis_image(None, "mine")
        assert response.headers["cache-control"] == "private, no-store"
        with pytest.raises(FileNotFoundError):
            await shard.analysis_file({"file_path": str(sibling)})
        set_current_tenant_id(other)
        assert await shard.get_analysis("mine") is None
        assert await shard.get_analysis_by_document("doc") is None
    finally:
        set_current_tenant_id(old)


@pytest.mark.asyncio
async def test_media_upload_retains_only_its_owned_original(tmp_path, monkeypatch):
    import io
    import os

    from starlette.datastructures import Headers, UploadFile
    from arkham_frame.services.database import DatabaseService

    url = os.environ.get("ARKHAM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Disposable PostgreSQL database required")
    db = DatabaseService(SimpleNamespace(database_url=url))
    await db.initialize()
    storage = SimpleNamespace(base_path=tmp_path)
    shard = MediaForensicsShard()
    shard._db = db
    shard._frame = SimpleNamespace(get_service=lambda key: storage if key == "storage" else db)
    monkeypatch.setattr(api, "get_shard", lambda request: shard)
    previous = get_current_tenant_id()
    owner = uuid4()
    try:
        set_current_tenant_id(owner)
        await shard._create_schema()
        stream = io.BytesIO()
        Image.new("RGB", (3, 3), color="blue").save(stream, format="PNG")
        original = stream.getvalue()
        stream.seek(0)
        uploaded = UploadFile(stream, filename="image.png", headers=Headers({"content-type": "image/png"}))
        result = await api.upload_and_analyze(None, uploaded, False)
        saved = await shard.get_analysis(result["analysis_id"])
        assert saved and str(saved["tenant_id"]) == str(owner)
        response = await api.serve_analysis_image(None, result["analysis_id"])
        assert b"".join([block async for block in response.body_iterator]) == original
        from arkham_shard_media_forensics.services.perceptual_hash import PerceptualHashService

        assert (await shard.get_stats())["total_analyses"] == 1
        await db.execute("UPDATE arkham_media_analyses SET phash = 'a01f' WHERE id = :id", {"id": result["analysis_id"]})
        hashes = PerceptualHashService(shard._frame)
        assert len(await hashes.find_similar("a01f", tenant_id=owner)) == 1
        other = uuid4()
        set_current_tenant_id(other)
        assert (await shard.get_stats())["total_analyses"] == 0
        assert await hashes.find_similar("a01f", tenant_id=other) == []
        assert await shard.get_analysis(result["analysis_id"]) is None
    finally:
        set_current_tenant_id(previous)
        await db.execute("DELETE FROM arkham_media_analyses WHERE tenant_id = :id", {"id": str(owner)})
        await db.shutdown()
