import { authenticatedFetch, initializeCaseSelection, currentCaseSelection, rememberCaseSelection } from '../utils/api';
/**
 * ProjectContext - Active project management
 *
 * Tracks the currently active project and provides methods to change it.
 * Each tab maintains its own case selection.
 */

import { createContext, useContext, useState, useEffect, useLayoutEffect, useCallback, ReactNode } from 'react';
import { useAuth } from './AuthContext';
import { useShell } from './ShellContext';
import { useFetch } from '../hooks/useFetch';

export interface Project {
  id: string;
  name: string;
  description?: string;
  status?: string;
  settings?: Record<string, unknown>;
  created_at?: string;
  updated_at?: string;
}

interface ActiveProjectResponse {
  active: boolean;
  project_id: string | null;
  project: Project | null;
  collections: {
    documents: string;
    chunks: string;
    entities: string;
  };
}

interface ProjectsListResponse {
  items: Project[];
  total: number;
}

interface ProjectContextValue {
  // Active project state
  activeProject: Project | null;
  activeProjectId: string | null;
  isActive: boolean;
  collections: { documents: string; chunks: string; entities: string } | null;

  // All projects for selection
  projects: Project[];
  projectsLoading: boolean;
  projectsError: Error | null;

  // Loading state
  ready: boolean;
  loading: boolean;
  error: Error | null;

  // Actions
  setActiveProject: (projectId: string | null) => Promise<boolean>;
  refreshProjects: () => void;
  refreshActiveProject: () => void;
}

const ProjectContext = createContext<ProjectContextValue | null>(null);

export function ProjectProvider({ children }: { children: ReactNode }) {
  const { user } = useAuth();
  return <UserProjects key={user?.id ?? 'anonymous'}>{children}</UserProjects>;
}

function UserProjects({ children }: { children: ReactNode }) {
  const { isAuthenticated, user } = useAuth();
  useLayoutEffect(() => initializeCaseSelection(user?.id ?? null), [user?.id]);
  const { shards } = useShell();
  const enabled = isAuthenticated && shards.some(s => s.name === 'projects');
  const [settingProject, setSettingProject] = useState(false);
  const [setError, setSetError] = useState<Error | null>(null);

  // Fetch active project state
  const {
    data: activeData,
    loading: activeLoading,
    error: activeError,
    refetch: refreshActiveProject,
  } = useFetch<ActiveProjectResponse>(enabled ? '/api/projects/active' : null);

  // Fetch all projects for the selector
  const {
    data: projectsData,
    loading: projectsLoading,
    error: projectsError,
    refetch: refreshProjects,
  } = useFetch<ProjectsListResponse>(enabled ? '/api/projects/options' : null);

  // On first use after upgrading, retain the installation's old default.
  useLayoutEffect(() => {
    if (enabled && user && activeData && currentCaseSelection() === null) {
      rememberCaseSelection(user.id, activeData.project_id);
    }
  }, [activeData, enabled, user]);

  // Cases can still be renamed, archived, or deleted elsewhere.
  useEffect(() => {
    if (!enabled) return;
    const refresh = () => {
      refreshActiveProject();
      refreshProjects();
    };
    window.addEventListener('focus', refresh);
    return () => window.removeEventListener('focus', refresh);
  }, [enabled, refreshActiveProject, refreshProjects]);

  // Set active project
  const setActiveProject = useCallback(async (projectId: string | null): Promise<boolean> => {
    if (!user) return false;
    setSettingProject(true);
    setSetError(null);

    try {
      const response = await authenticatedFetch('/api/projects/active', {
        method: 'PUT',
        headers: {
          'Content-Type': 'application/json',
          'X-Arkham-Project': currentCaseSelection() ?? 'global',
        },
        body: JSON.stringify({ project_id: projectId }),
      });

      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}));
        throw new Error(errorData.detail || `Failed to set active project: ${response.status}`);
      }

      const selected: ActiveProjectResponse = await response.json();
      if (selected.project_id !== projectId) throw new Error("Could not confirm the selected case.");
      rememberCaseSelection(user.id, selected.project_id);
      // Refresh active project state
      refreshActiveProject();
      return true;
    } catch (err) {
      const error = err instanceof Error ? err : new Error('Unknown error');
      setSetError(error);
      console.error('Failed to set active project:', error);
      return false;
    } finally {
      setSettingProject(false);
    }
  }, [refreshActiveProject, user]);

  return (
    <ProjectContext.Provider
      value={{
        // Active project state
        activeProject: activeData?.project || null,
        activeProjectId: activeData?.project_id || null,
        isActive: activeData?.active || false,
        collections: activeData?.collections || null,

        // All projects
        projects: projectsData?.items || [],
        projectsLoading,
        projectsError,

        // Combined loading/error
        ready: enabled && !!activeData && !activeError && !settingProject && !setError,
        loading: activeLoading || settingProject,
        error: activeError || setError,

        // Actions
        setActiveProject,
        refreshProjects,
        refreshActiveProject,
      }}
    >
      {children}
    </ProjectContext.Provider>
  );
}

export function useProject() {
  const context = useContext(ProjectContext);
  if (!context) {
    throw new Error('useProject must be used within ProjectProvider');
  }
  return context;
}
