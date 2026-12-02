"""Case-scoped documents, phrase search and collaborative notes.

These routes do not use the operator's active project or any global shard lists.
"""
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from ..auth.models import User
from ..auth.team import audit_team, check_team_project, require_team_reader, require_team_writer

router = APIRouter(prefix="/api/team/projects/{project_id}", tags=["team casework"])
Reader = Annotated[User, Depends(require_team_reader)]
Writer = Annotated[User, Depends(require_team_writer)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=1_000_000)]
MAX_PAGE_CHARS = 200_000
MAX_UPLOAD_BYTES = 5 * 1024 * 1024


def create_schema(conn):
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS arkham_frame.team_notes (
            id TEXT PRIMARY KEY,
            tenant_id UUID NOT NULL,
            project_id TEXT NOT NULL REFERENCES arkham_frame.projects(id) ON DELETE CASCADE,
            document_id TEXT REFERENCES arkham_frame.documents(id) ON DELETE CASCADE,
            author_id UUID NOT NULL,
            body TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """))
    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS team_notes_project
        ON arkham_frame.team_notes (tenant_id, project_id, created_at DESC)
    """))


def _frame():
    from ..main import get_frame
    return get_frame()


def _db():
    return _frame().get_service("database")._engine


def _scope(project_id: str, user: User, **extra):
    return {"project": project_id, "tenant": str(user.tenant_id), **extra}


def _page(conn, query: str, params: dict):
    # All fragments here are static. User-supplied fields are bound values.
    total = conn.scalar(text(f"SELECT count(*) FROM ({query}) filtered"), params)
    items = conn.execute(text(f"{query} LIMIT :limit OFFSET :offset"), params).mappings()
    return {"total": total, "items": [dict(row) for row in items]}


_DOC_SCOPE = "d.tenant_id=:tenant AND d.project_id=:project AND d.status NOT IN ('merged','deleted')"
_DOC_FIELDS = """
    d.id, d.filename, d.status, d.page_count, d.chunk_count, d.created_at,
    CASE WHEN d.status='failed' THEN 'Processing failed. Contact the installation owner.'
         WHEN d.error IS NOT NULL THEN 'Some document metadata may be incomplete.'
    END AS processing_error
"""


@router.get("/documents")
def documents(project_id: str, user: Reader, limit: Limit = 25, offset: Offset = 0):
    with _db().connect() as conn:
        return _page(conn, f"""
            SELECT {_DOC_FIELDS} FROM arkham_frame.documents d
            WHERE {_DOC_SCOPE} ORDER BY d.created_at DESC, d.id
        """, _scope(project_id, user, limit=limit, offset=offset))


@router.get("/documents/{document_id}")
def document(
    project_id: str, document_id: str, user: Reader, page: int = Query(1, ge=1, le=1_000_000),
):
    with _db().connect() as conn:
        row = conn.execute(text(f"""
            SELECT {_DOC_FIELDS}, :page AS page_number,
                   left(coalesce(p.text, ''), :chars) AS text,
                   coalesce(length(p.text) > :chars, false) AS truncated
            FROM arkham_frame.documents d
            LEFT JOIN arkham_frame.pages p ON p.document_id=d.id AND p.page_number=:page
            WHERE {_DOC_SCOPE} AND d.id=:doc AND :page <= greatest(d.page_count, 1)
        """), _scope(project_id, user, doc=document_id, page=page, chars=MAX_PAGE_CHARS)).mappings().first()
    if not row:
        raise HTTPException(404, "Document page unavailable")
    return dict(row)


@router.get("/search")
def search(
    project_id: str, user: Reader, q: str = Query(min_length=1, max_length=200),
    limit: Limit = 25, offset: Offset = 0,
):
    q = q.strip()
    if not q or "\x00" in q:
        raise HTTPException(422, "Enter text to search for")
    with _db().connect() as conn:
        return _page(conn, f"""
            SELECT d.id AS document_id, d.filename, p.page_number,
                   substr(p.text, greatest(strpos(lower(p.text),lower(:q))-80, 1),
                          length(:q)+160) AS snippet
            FROM arkham_frame.documents d JOIN arkham_frame.pages p ON p.document_id=d.id
            WHERE {_DOC_SCOPE} AND d.status IN ('processed','completed','parsed','embedded')
              AND d.chunk_count > 0 AND strpos(lower(p.text),lower(:q)) > 0
            ORDER BY d.filename, d.id, p.page_number
        """, _scope(project_id, user, q=q, limit=limit, offset=offset))


class NoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=8000)

    @field_validator("body")
    @classmethod
    def check_body(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("Enter note text")
        return value.strip()


class NewNote(NoteBody):
    document_id: str | None = Field(default=None, min_length=1, max_length=128)


class EditNote(NoteBody):
    revision: int = Field(ge=1)


# A document can be moved out of a project. Its notes stay with the original
# project and are hidden while the document is elsewhere.
_NOTES = f"""
    SELECT n.id, n.document_id, n.author_id, n.body, n.created_at, n.updated_at, n.revision,
           coalesce(nullif(u.display_name, ''), 'Project member') AS author_name
    FROM arkham_frame.team_notes n
    LEFT JOIN arkham_auth.users u ON u.id=n.author_id AND u.tenant_id=n.tenant_id
    WHERE n.tenant_id=:tenant AND n.project_id=:project
      AND (n.document_id IS NULL OR EXISTS (
          SELECT 1 FROM arkham_frame.documents d WHERE d.id=n.document_id AND {_DOC_SCOPE}
      ))
"""


def _lock_document(conn, params):
    if params["doc"] is not None and not conn.scalar(text(f"""
        SELECT d.id FROM arkham_frame.documents d WHERE {_DOC_SCOPE} AND d.id=:doc FOR SHARE
    """), params):
        raise HTTPException(404, "Document unavailable")


@router.get("/notes")
def notes(
    project_id: str, user: Reader, document_id: str | None = None,
    limit: Limit = 25, offset: Offset = 0,
):
    query = _NOTES + (" AND n.document_id=:doc" if document_id is not None else "")
    with _db().connect() as conn:
        return _page(conn, query + " ORDER BY n.created_at DESC, n.id",
                     _scope(project_id, user, doc=document_id, limit=limit, offset=offset))


@router.post("/notes", status_code=201)
def add_note(project_id: str, note: NewNote, user: Writer):
    params = _scope(project_id, user, id=str(uuid4()), body=note.body,
                    doc=note.document_id, author=str(user.id))
    with _db().begin() as conn:
        check_team_project(conn, user, project_id, write=True)
        _lock_document(conn, params)
        conn.execute(text("""
            INSERT INTO arkham_frame.team_notes (id, tenant_id, project_id, document_id, author_id, body)
            VALUES (:id, :tenant, :project, :doc, :author, :body)
        """), params)
        audit_team(conn, user, "note.created", project_id, params["id"])
        return dict(conn.execute(text(_NOTES + " AND n.id=:id"), params).mappings().one())


@router.patch("/notes/{note_id}")
def edit_note(project_id: str, note_id: str, note: EditNote, user: Writer):
    params = _scope(project_id, user, id=note_id, body=note.body, revision=note.revision,
                    author=str(user.id))
    with _db().begin() as conn:
        check_team_project(conn, user, project_id, write=True)
        row = conn.execute(text(_NOTES + " AND n.id=:id AND n.author_id=:author"), params).mappings().first()
        if not row:
            raise HTTPException(404, "Note unavailable")
        _lock_document(conn, {**params, "doc": row["document_id"]})
        changed = conn.execute(text("""
            UPDATE arkham_frame.team_notes SET revision=revision+1, updated_at=now(), body=:body
            WHERE id=:id AND tenant_id=:tenant AND project_id=:project
              AND author_id=:author AND revision=:revision
        """), params)
        if changed.rowcount != 1:
            raise HTTPException(409, "Note changed. Refresh before editing.")
        audit_team(conn, user, "note.edited", project_id, note_id)
        return dict(conn.execute(text(_NOTES + " AND n.id=:id"), params).mappings().one())


async def _read_upload(request: Request) -> tuple[str, bytes]:
    """Bound the entire body, including multipart headers, before parsing it."""
    import re

    limit = MAX_UPLOAD_BYTES + 16_384
    if request.headers.get("content-type", "").partition(";")[0].lower() != "multipart/form-data":
        raise HTTPException(415, "Expected a multipart file")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "Team uploads are limited to 5 MiB")
        body.extend(chunk)

    async def receive():
        return {"type": "http.request", "body": bytes(body), "more_body": False}

    async with Request(request.scope, receive).form(max_files=1, max_fields=0) as form:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise HTTPException(422, "Submit one file")
        name = file.filename or ""
        if (
            len(name.encode("utf-8")) > 180
            or not re.fullmatch(r"\w[\w .()-]*\.(?i:txt|md)", name)
            or ".." in name
        ):
            raise HTTPException(422, "Use a simple file name ending in .txt or .md")
        content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Team uploads are limited to 5 MiB")
    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(422, "Expected UTF-8 text")
    if not decoded.strip() or re.search(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]", decoded):
        raise HTTPException(422, "Expected readable plain text")
    return name, content


def _job_status(conn, params):
    # Expose only this submitter's jobs in the authorized project. Never include
    # worker errors (which can contain paths), staged bytes or the raw result.
    row = conn.execute(text(f"""
        SELECT j.id AS job_id, j.status, d.id AS document_id
        FROM arkham_ingest.jobs j
        LEFT JOIN arkham_frame.documents d
          ON d.metadata->>'ingest_job_id'=j.id AND {_DOC_SCOPE}
        WHERE j.id=:job AND j.project_id=:project AND j.tenant_id=:tenant
          AND j.metadata->>'team_submitter'=:author
    """), params).mappings().first()
    if not row or (row["status"] == "completed" and not row["document_id"]):
        raise HTTPException(404, "Job unavailable")
    failed = row["status"] in ("failed", "dead")
    return {**row, "error": "Processing failed. Contact the installation owner." if failed else None}


@router.get("/jobs/{job_id}")
def job_status(project_id: str, job_id: str, user: Reader):
    with _db().connect() as conn:
        return _job_status(conn, _scope(project_id, user, job=job_id, author=str(user.id)))


def _accept(ingest, user, project_id, name, content):
    from hashlib import sha256

    params = _scope(project_id, user, author=str(user.id), job=str(uuid4()),
                    filename=name, size=len(content), checksum=sha256(content).hexdigest())
    # Use an application-generated text path regardless of the display name.
    path = ingest.intake_manager.storage_path / (params["job"] + ".txt")
    staged = False
    try:
        with _db().begin() as conn:
            # The user may have lost access during upload. Recheck under lock
            # in the same transaction that creates the durable job and audit.
            check_team_project(conn, user, project_id, write=True)
            with path.open("xb") as dest:
                staged = True
                dest.write(content)
            row = conn.execute(text("""
                INSERT INTO arkham_ingest.jobs
                    (id, tenant_id, project_id, filename, file_category, mime_type,
                     original_path, file_size, checksum, status, worker_route, metadata)
                VALUES (:job, :tenant, :project, :filename, 'document', 'text/plain',
                        :path, :size, :checksum, 'pending', '["cpu-extract"]',
                        jsonb_build_object('team_submitter', CAST(:author AS text)))
                RETURNING *
            """), {**params, "path": str(path)}).mappings().one()
            job = ingest._row_to_job(row)
            audit_team(conn, user, "document.submitted", project_id, job.id)
    except Exception:
        if staged:
            path.unlink(missing_ok=True)
        raise

    return job


def _submitted_status(user, project_id, job_id):
    with _db().connect() as conn:
        check_team_project(conn, user, project_id)
        return _job_status(conn, _scope(project_id, user, job=job_id, author=str(user.id)))


@router.post("/upload", status_code=202)
async def upload(project_id: str, request: Request, user: Writer):
    """File-only upload. Team submissions use the local plain text worker."""
    frame = _frame()
    ingest = frame.shards.get("ingest")
    if not ingest or not ingest.job_dispatcher or not frame.shards.get("parse"):
        raise HTTPException(503, "Local document processing is unavailable")
    name, content = await _read_upload(request)
    if len(content) > ingest.intake_manager.max_file_size:
        raise HTTPException(413, "File exceeds the installation limit")

    job = await run_in_threadpool(_accept, ingest, user, project_id, name, content)
    # Accepted work can finish in this exact organization/project like a job
    # recovered after a restart. It never consults global project selection.
    ingest.intake_manager._jobs[job.id] = job
    await ingest.job_dispatcher.dispatch(job)
    return await run_in_threadpool(_submitted_status, user, project_id, job.id)
