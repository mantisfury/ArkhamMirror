import { useState } from 'react';
import { Link } from 'react-router-dom';
import { useAuth } from '../../context/AuthContext';
import { Project, segment, useAction, useRead, useTeam } from './api';

interface User { id: string; email: string; role: string; display_name: string | null }
interface Assignment { analyst_id: string; project_id: string }
interface Supervision { analyst_id: string; viewer_id: string }
type Delegation = Assignment & Supervision;
interface Directory {
  users: User[];
  assignments: Assignment[];
  supervisors: Supervision[];
  delegations: Delegation[];
}

function person(user: User): Project {
  return { id: user.id, name: user.display_name ? `${user.display_name} (${user.email})` : user.email };
}

interface ChooseProps {
  label: string; options: Project[]; value: string; onChange: (id: string) => void;
}

export function Choose({ label, options, value, onChange }: ChooseProps) {
  return <label>{label}
    <select aria-label={label} autoComplete="off" value={value} onChange={e => onChange(e.target.value)}>
      <option value="">Choose an option</option>
      {options.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
    </select>
  </label>;
}

export function Access() {
  const { status } = useTeam();
  const { user } = useAuth();
  const { data, error } = useRead<Directory>('access');
  const [analyst, setAnalyst] = useState('');
  if (!data) return <p role="status">{error || 'Loading access records…'}</p>;
  const admin = status.role === 'admin';
  const analysts = data.users.filter(u => u.role === 'analyst').map(person);
  const id = admin ? analysts.find(u => u.id === analyst)?.id : user?.id;
  return <>
    <section className="team-panel">
      <h1>{admin ? 'Analyst assignments' : 'Viewer delegations'}</h1>
      {status.owner && <p><Link to="/settings/users">Manage user accounts</Link> or <Link to="/projects">manage projects</Link> in the owner workspace.</p>}
      {admin ? <>
        <p>Assign projects and viewers to an analyst. Only that analyst can delegate a project to a viewer.</p>
        {analysts.length
          ? <Choose label="Analyst" options={analysts} value={id || ''} onChange={setAnalyst} />
          : <p>There are no active analysts. Ask the installation owner to add an analyst account.</p>}
      </> : <p>Share individual projects with the viewers you supervise. Viewers can read documents, search and read notes.</p>}
    </section>
    {id && <Grants key={id} directory={data} analyst={id} admin={admin} />}
  </>;
}

function Grants({ directory, analyst, admin }: { directory: Directory; analyst: string; admin: boolean }) {
  const { projects, refresh } = useTeam();
  const action = useAction();
  const [confirm, setConfirm] = useState('');
  const [project, setProject] = useState('');
  const [viewer, setViewer] = useState('');
  const own = (row: { analyst_id: string }) => row.analyst_id === analyst;
  const assigned = directory.assignments.filter(own);
  const supervised = directory.supervisors.filter(own);
  const delegated = directory.delegations.filter(own);
  const viewers = directory.users.filter(u => u.role === 'viewer').map(person);
  const viewerName = (id: string) => viewers.find(u => u.id === id)?.name || 'Unavailable viewer';
  const projectName = (id: string) => projects.find(p => p.id === id)?.name || 'Unavailable project';
  const projectChoices = projects.filter(p => admin
    ? !assigned.some(a => a.project_id === p.id)
    : !delegated.some(d => d.viewer_id === viewer && d.project_id === p.id));
  const viewerChoices = viewers.filter(u => admin
    ? !directory.supervisors.some(s => s.viewer_id === u.id)
    : supervised.some(s => s.viewer_id === u.id));
  const selectedViewer = viewerChoices.find(v => v.id === viewer)?.id || '';
  const selectedProject = projectChoices.find(p => p.id === project)?.id || '';

  const path = (kind: string, ...ids: string[]) => [kind, analyst, ...ids].map(segment).join('/');
  const update = (url: string, method: 'POST' | 'DELETE') => action.run(url, method, undefined, () => {
    setConfirm('');
    setViewer('');
    setProject('');
    refresh();
  });

  function grant(url: string, label: string, description: string) {
    return <li key={url}>
      <span>{label}</span>
      {confirm !== url
        ? <button disabled={action.busy} onClick={() => setConfirm(url)}>Revoke</button>
        : <div className="team-actions">
          <span>{description}</span>
          <button disabled={action.busy} onClick={() => update(url, 'DELETE')}>Confirm revoke</button>
          <button onClick={() => setConfirm('')}>Cancel</button>
        </div>}
    </li>;
  }

  const viewerChoice = <Choose label="Viewer" options={viewerChoices} value={selectedViewer}
    onChange={id => { setViewer(id); if (!admin) setProject(''); }} />;
  const projectChoice = <Choose label="Project" options={projectChoices} value={selectedProject} onChange={setProject} />;
  return <>
    {action.error && <p role="alert">{action.error}</p>}
    {admin && <div className="team-columns">
      <section className="team-panel">
        <h2>Assigned projects</h2>
        <div className="team-actions">
          {projectChoice}
          <button className="team-primary" disabled={action.busy || !selectedProject}
            onClick={() => update(path('assignments', selectedProject), 'POST')}>Assign project</button>
        </div>
        <ul className="team-list">
          {assigned.map(a => grant(path('assignments', a.project_id), projectName(a.project_id),
            'This also removes viewer delegations for this assignment.'))}
        </ul>
      </section>
      <section className="team-panel">
        <h2>Supervised viewers</h2>
        <div className="team-actions">
          {viewerChoice}
          <button className="team-primary" disabled={action.busy || !selectedViewer}
            onClick={() => update(path('supervisors', selectedViewer), 'POST')}>Assign viewer</button>
        </div>
        <p>Each viewer has one supervisor. To move a viewer, revoke their existing supervision first.</p>
        <ul className="team-list">
          {supervised.map(v => grant(path('supervisors', v.viewer_id), viewerName(v.viewer_id),
            'This also removes all of this viewer’s delegations.'))}
        </ul>
      </section>
    </div>}
    <section className="team-panel">
      <h2>Delegated projects</h2>
      {!admin && (viewerChoices.length && projects.length ? <div className="team-actions">
        {viewerChoice}
        {projectChoice}
        <button className="team-primary" disabled={action.busy || !selectedViewer || !selectedProject}
          onClick={() => update(path('delegations', selectedViewer, selectedProject), 'POST')}>Delegate project</button>
      </div> : <p>Ask an administrator to assign you a project and a viewer before delegating access.</p>)}
      {!delegated.length && <p>No projects delegated.</p>}
      <ul className="team-list">
        {delegated.map(d => grant(path('delegations', d.viewer_id, d.project_id),
          `${viewerName(d.viewer_id)} · ${projectName(d.project_id)}`,
          'The viewer will lose access to this project.'))}
      </ul>
    </section>
  </>;
}
