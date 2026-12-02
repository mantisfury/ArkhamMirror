import { useEffect, useState } from 'react';
import { useAuth } from '../../context/AuthContext';
import { List, segment, useAction, useRead, useTeam } from './api';
import { Choose } from './Access';

interface DocumentRow {
  id: string; filename: string; status: string; page_count: number;
  chunk_count: number; processing_error?: string;
}
interface DocumentPage extends DocumentRow {
  text: string; truncated: boolean; page_number: number;
}
interface Hit { document_id: string; filename: string; page_number: number; snippet: string }
interface Note {
  id: string; author_id: string; author_name: string; body: string;
  revision: number; document_id: string | null; updated_at: string;
}
interface Job { job_id: string; status: string; error?: string; document_id?: string }
type Reader = { id: string; page: number };
type Open = (id: string, page?: number) => void;
type Area = 'Documents' | 'Search' | 'Notes' | 'Upload';
const size = 25;

export function Casework() {
  const { projects, status } = useTeam();
  const [id, setId] = useState('');
  const [removed, setRemoved] = useState(false);
  const selected = projects.find(p => p.id === id);
  // Never reselect a case after a revoke/regrant, even if the ID is unchanged.
  useEffect(() => {
    if (id && !selected) {
      setId('');
      setRemoved(true);
    }
  }, [id, selected]);
  return <>
    <section className="team-panel">
      <h1>Project casework</h1>
      {removed && <p role="status">The previous project is no longer available.</p>}
      {!projects.length ? <p>No active projects available. {status.owner
        ? 'Create a project in the owner workspace.'
        : 'Ask your administrator or supervising analyst for access.'}</p>
        : <>
          <Choose label="Open project" options={projects} value={selected?.id || ''}
            onChange={value => { setId(value); setRemoved(false); }} />
          <p>Selection applies only to this tab. Switching projects clears this view and any unsaved drafts.</p>
        </>}
    </section>
    {selected && <ProjectView key={selected.id} path={'projects/' + segment(selected.id)}
      writable={status.role !== 'viewer'} name={selected.name} />}
  </>;
}

function ProjectView({ path, writable, name }: { path: string; writable: boolean; name: string }) {
  const [area, setArea] = useState<Area>('Documents');
  const [reader, setReader] = useState<Reader>();
  const open: Open = (id, page = 1) => setReader({ id, page });
  const areas: Area[] = ['Documents', 'Search', 'Notes'];
  if (writable) areas.push('Upload');
  return <section className="team-panel">
    <div className="team-title">
      <h2>{name}</h2>
      {!writable && <span>Read-only access</span>}
    </div>
    <nav className="team-actions team-nav" aria-label="Project sections">
      {areas.map(a => <button key={a} aria-pressed={a === area}
        onClick={() => { setArea(a); setReader(undefined); }}>{a}</button>)}
    </nav>
    <div hidden={!!reader}>
      {area === 'Documents' && <Documents path={path} open={open} />}
      {area === 'Search' && <Search path={path} open={open} />}
      {area === 'Notes' && <Notes path={path} writable={writable} open={open} />}
      {area === 'Upload' && writable && <Upload path={path} open={open} />}
    </div>
    {reader && <>
      <button onClick={() => setReader(undefined)}>Back to {area.toLowerCase()}</button>
      <ReadPage key={reader.id} path={path} reader={reader} writable={writable} open={open} />
    </>}
  </section>;
}

function Pages({ page, count, move }: { page: number; count: number; move: (page: number) => void }) {
  if (count <= 1 && page <= 1) return null;
  return <div className="team-actions team-pages">
    <button disabled={page <= 1} onClick={() => move(page - 1)}>Previous page</button>
    <span>Page {page} of {count}</span>
    <button disabled={page >= count} onClick={() => move(page + 1)}>Next page</button>
  </div>;
}

function pageParams(page: number) {
  return `limit=${size}&offset=${(page - 1) * size}`;
}

function Documents({ path, open }: { path: string; open: Open }) {
  const [page, setPage] = useState(1);
  const { data, error } = useRead<List<DocumentRow>>(`${path}/documents?${pageParams(page)}`);
  if (!data) return <p role="status">{error || 'Loading documents…'}</p>;
  return <>
    <h3>Documents ({data.total})</h3>
    {!data.total && <p>This project has no documents.</p>}
    <ul className="team-list">
      {data.items.map(doc => <li key={doc.id}>
        <button onClick={() => open(doc.id)}>{doc.filename}</button>
        <span>{doc.status} · {doc.page_count} pages · {doc.chunk_count} passages</span>
        {doc.processing_error && <p>{doc.processing_error}</p>}
      </li>)}
    </ul>
    <Pages page={page} count={Math.ceil(data.total / size)} move={setPage} />
  </>;
}

function ReadPage({ path, reader, open, writable }: { path: string; reader: Reader; open: Open; writable: boolean }) {
  const { id, page } = reader;
  const { data, error } = useRead<DocumentPage>(`${path}/documents/${segment(id)}?page=${page}`);
  return <article>
    {!data ? <p role="status">{error || 'Loading page…'}</p> : <>
      <h3>{data.filename}</h3>
      {data.processing_error && <p role="alert">{data.processing_error}</p>}
      <Pages page={page} count={data.page_count} move={p => open(id, p)} />
      {data.truncated && <p role="status">This page is too long to display in full.</p>}
      <div className="team-page">{data.text || 'No extracted text for this page.'}</div>
    </>}
    <Notes path={path} documentId={id} open={open} writable={writable} />
  </article>;
}

function Search({ path, open }: { path: string; open: Open }) {
  const [input, setInput] = useState('');
  const [query, setQuery] = useState('');
  const [page, setPage] = useState(1);
  const { data, error, refresh } = useRead<List<Hit>>(
    query ? `${path}/search?${pageParams(page)}&q=${segment(query)}` : null
  );
  return <>
    <form className="team-actions" onSubmit={event => {
      event.preventDefault();
      setQuery(input.trim());
      setPage(1);
      refresh();
    }}>
      <label>Find a phrase
        <input type="search" autoComplete="off" spellCheck={false} maxLength={200} value={input} onChange={e => setInput(e.target.value)} />
      </label>
      <button className="team-primary" disabled={!input.trim()}>Search pages</button>
    </form>
    <p>Matches the exact phrase within each saved page, regardless of capitalization. Only processed, indexed documents are searched.</p>
    {query && (!data ? <p role="status">{error || 'Searching…'}</p> : <>
      <h3>{data.total} matching pages for “{query}”</h3>
      <ul className="team-list">
        {data.items.map(hit => <li key={hit.document_id + '/' + hit.page_number}>
          <div>
            <button onClick={() => open(hit.document_id, hit.page_number)}>{hit.filename} · Page {hit.page_number}</button>
            <p className="team-text">{hit.snippet}</p>
          </div>
        </li>)}
      </ul>
      <Pages page={page} count={Math.ceil(data.total / size)} move={setPage} />
    </>)}
  </>;
}

function Notes({ path, documentId, writable, open }: {
  path: string; documentId?: string; writable: boolean; open: Open;
}) {
  const { user } = useAuth();
  const [page, setPage] = useState(1);
  const [draft, setDraft] = useState('');
  const [editing, setEditing] = useState<Note>();
  const url = path + '/notes';
  const filter = documentId ? '&document_id=' + segment(documentId) : '';
  const { data, error, refresh } = useRead<List<Note>>(`${url}?${pageParams(page)}${filter}`);
  const action = useAction();
  const clear = () => { setEditing(undefined); setDraft(''); };
  function save() {
    const done = () => { clear(); setPage(1); refresh(); };
    if (editing) {
      void action.run(url + '/' + segment(editing.id), 'PATCH', { body: draft, revision: editing.revision }, done);
    } else {
      void action.run(url, 'POST', { body: draft, document_id: documentId }, done);
    }
  }
  return <>
    <h3>{documentId ? 'Document notes' : 'Project notes'}</h3>
    {writable && <>
      <label>{editing ? 'Edit your note' : 'New note'}
        <textarea aria-label={editing ? 'Edit your note' : 'New note'} autoComplete="off" spellCheck={false} rows={3} value={draft} maxLength={8000} disabled={action.busy}
          onChange={e => setDraft(e.target.value)} />
      </label>
      <p>Everyone with access to this project can read the note.</p>
      <div className="team-actions">
        <button className="team-primary" disabled={!draft.trim() || action.busy} onClick={save}>Save note</button>
        {(draft || editing) && <button disabled={action.busy} onClick={clear}>Discard draft</button>}
        {action.error && <><span role="alert">{action.error}</span><button onClick={refresh}>Reload notes</button></>}
      </div>
    </>}
    {!data ? <p role="status">{error || 'Loading notes…'}</p> : <>
      {!data.total && <p>No notes yet.</p>}
      <ul className="team-list">
        {data.items.map(note => <li key={note.id}>
          <div>
            <strong>{note.author_name}</strong> · {new Date(note.updated_at).toLocaleString()}
            <p className="team-text">{note.body}</p>
            <div className="team-actions">
              {!documentId && note.document_id && <button onClick={() => open(note.document_id!)}>Open linked document</button>}
              {writable && user?.id === note.author_id && <button disabled={!!draft || !!editing || action.busy}
                onClick={() => { setEditing(note); setDraft(note.body); }}>Edit note</button>}
            </div>
          </div>
        </li>)}
      </ul>
      <Pages page={page} count={Math.ceil(data.total / size)} move={setPage} />
    </>}
  </>;
}

function Upload({ path, open }: { path: string; open: Open }) {
  const action = useAction();
  const [file, setFile] = useState<File>();
  const [job, setJob] = useState<Job>();
  const { data, refresh, error } = useRead<Job>(job ? path + '/jobs/' + segment(job.job_id) : null);
  const current = data || job;
  const pending = !!current && !['completed', 'failed', 'dead'].includes(current.status);
  const busy = action.busy || pending;
  const valid = file && file.size > 0 && file.size <= 5 * 1024 * 1024 && /\.(txt|md)$/i.test(file.name);
  useEffect(() => {
    if (!pending || error) return;
    const timer = setTimeout(refresh, 3000);
    return () => clearTimeout(timer);
  }, [pending, error, refresh]);
  function upload() {
    if (!valid) return;
    const body = new FormData();
    body.append('file', file);
    void action.run<Job>(path + '/upload', 'POST', body, setJob);
  }
  return <>
    <h3>Upload a text document</h3>
    <p>UTF-8 .txt or .md files up to 5 MiB. Everyone with project access can read the saved text.</p>
    <div className="team-actions">
      <input aria-label="File to upload" type="file" accept=".txt,.md" disabled={busy}
        onChange={e => { setJob(undefined); setFile(e.target.files?.[0]); }} />
      <button className="team-primary" disabled={!valid || busy || !!job} onClick={upload}>Upload to project</button>
    </div>
    {file && !valid && <p role="alert">Choose a nonempty .txt or .md file up to 5 MiB.</p>}
    {(action.error || error) && <p role="alert">{action.error || error}</p>}
    {error && <button onClick={refresh}>Check upload again</button>}
    {current && <p role="status">Upload {current.status}. {current.error}</p>}
    {current?.status === 'completed' && current.document_id &&
      <button onClick={() => open(current.document_id!)}>Open uploaded document</button>}
  </>;
}
