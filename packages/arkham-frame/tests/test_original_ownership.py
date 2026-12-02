"""Exercise original-file authorization with actual PostgreSQL rows and files."""
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
from arkham_frame.services.database import DatabaseService
from arkham_frame.services.documents import DocumentError, DocumentService
from arkham_frame.services.projects import ProjectService
from arkham_frame.services.storage import FileNotFoundError, StorageService


@pytest.mark.asyncio
async def test_scoped_originals_survive_restart_and_require_current_records(release_db_url, tmp_path, monkeypatch):
    config = {"storage.base_path": str(tmp_path)}
    db = DatabaseService(SimpleNamespace(
        database_url=release_db_url.set(drivername="postgresql").render_as_string(hide_password=False)
    ))
    before = get_current_tenant_id()
    a, b = uuid4(), uuid4()
    await db.initialize()
    try:
        storage = StorageService(config, db=db)
        await storage.initialize()
        docs = DocumentService(db, storage=storage)
        projects = ProjectService(db)
        await docs.initialize()
        await projects.initialize()
        set_current_tenant_id(a)
        project = await projects.create_project("April")
        first = await docs.create_document("report.txt", b"first", project_id=project.id)
        disappearing = await projects.create_project("May")
        store = storage.store

        async def remove_project_during_write(*args, **kwargs):
            key = await store(*args, **kwargs)
            await db.execute("DELETE FROM arkham_frame.projects WHERE id=:id", {"id": disappearing.id})
            return key

        with monkeypatch.context() as patch:
            patch.setattr(storage, "store", remove_project_during_write)
            with pytest.raises(DocumentError, match="project"):
                await docs.create_document("late.txt", b"late", project_id=disappearing.id)
        assert not list(tmp_path.rglob("late.txt"))

        set_current_tenant_id(b)
        with pytest.raises(DocumentError, match="project"):
            await docs.create_document("wrong.txt", b"wrong", project_id=project.id)
        assert not list(tmp_path.rglob("wrong.txt"))
        second = await docs.create_document("report.txt", b"second")
        await storage.shutdown()

        storage = StorageService(config, db=db)
        await storage.initialize()
        docs = DocumentService(db, storage=storage)
        for owner, own, other, expected in [(a, first, second, b"first"), (b, second, first, b"second")]:
            set_current_tenant_id(owner)
            assert (await storage.retrieve(own.storage_id))[0] == expected
            info = await storage.get_file_info(own.storage_id)
            assert Path(info.path).parts[:2] == ("documents", str(owner))
            assert [row.storage_id for row in await storage.list_files("documents")] == [own.storage_id]
            assert await docs.get_document(other.id) is None
            assert not await docs.delete_document(other.id)
            assert not await storage.exists(other.storage_id)
            assert not await storage.delete(other.storage_id)
            with pytest.raises(FileNotFoundError):
                await storage.retrieve(other.storage_id)

        set_current_tenant_id(None)
        assert await storage.get_file_info(first.storage_id) is None
        set_current_tenant_id(a)
        await db.execute("UPDATE arkham_frame.documents SET tenant_id=NULL WHERE id=:id", {"id": first.id})
        assert await storage.get_file_info(first.storage_id) is None
        set_current_tenant_id(b)
        target = tmp_path / (await storage.get_file_info(second.storage_id)).path
        assert await docs.delete_document(second.id)
        assert not target.exists()
        assert [f.read_bytes() for f in tmp_path.rglob("report.txt")] == [b"first"]
    finally:
        set_current_tenant_id(before)
        await db.shutdown()
