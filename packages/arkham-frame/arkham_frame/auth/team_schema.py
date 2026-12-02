"""Installed transactionally on explicit activation, after project storage exists."""

from sqlalchemy import text


def create_schema(conn):
    # Both parents of a delegation must still exist. Recreating either
    # parent later does not bring back the deleted delegation.
    for statement in (
        """CREATE TABLE arkham_auth.team_assignments (
            analyst_id uuid NOT NULL REFERENCES arkham_auth.users ON DELETE CASCADE,
            project_id varchar(36) NOT NULL REFERENCES arkham_frame.projects ON DELETE CASCADE,
            PRIMARY KEY (analyst_id, project_id)
        )""",
        """CREATE TABLE arkham_auth.team_supervisors (
            viewer_id uuid PRIMARY KEY REFERENCES arkham_auth.users ON DELETE CASCADE,
            analyst_id uuid NOT NULL REFERENCES arkham_auth.users ON DELETE CASCADE,
            UNIQUE (analyst_id, viewer_id)
        )""",
        """CREATE TABLE arkham_auth.team_delegations (
            analyst_id uuid NOT NULL, viewer_id uuid NOT NULL, project_id varchar(36) NOT NULL,
            PRIMARY KEY (viewer_id, project_id),
            FOREIGN KEY (analyst_id, project_id) REFERENCES arkham_auth.team_assignments
                ON DELETE CASCADE,
            FOREIGN KEY (analyst_id, viewer_id) REFERENCES arkham_auth.team_supervisors
                (analyst_id, viewer_id) ON DELETE CASCADE
        )""",
        """CREATE TABLE arkham_auth.team_audit (
            id bigserial PRIMARY KEY, timestamp timestamptz NOT NULL DEFAULT clock_timestamp(),
            tenant_id uuid NOT NULL, actor_id uuid NOT NULL, action text NOT NULL,
            project_id text, subject_id text
        )""",
        """CREATE FUNCTION arkham_auth.invalidate_team_sessions() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.session_revision := OLD.session_revision + 1;
            RETURN NEW;
        END $$""",
        """CREATE TRIGGER invalidate_team_sessions BEFORE UPDATE ON arkham_auth.users
        FOR EACH ROW WHEN (
            (OLD.role, OLD.is_active, OLD.tenant_id, OLD.is_superuser, OLD.hashed_password)
            IS DISTINCT FROM
            (NEW.role, NEW.is_active, NEW.tenant_id, NEW.is_superuser, NEW.hashed_password)
        ) EXECUTE FUNCTION arkham_auth.invalidate_team_sessions()""",
        # Cover all account-management paths, including the built-in users router.
        """CREATE FUNCTION arkham_auth.clear_team_account() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM arkham_auth.team_assignments WHERE analyst_id = OLD.id;
            DELETE FROM arkham_auth.team_supervisors WHERE analyst_id = OLD.id OR viewer_id = OLD.id;
            RETURN NEW;
        END $$""",
        """CREATE TRIGGER clear_team_account AFTER UPDATE ON arkham_auth.users
        FOR EACH ROW WHEN (
            (OLD.role, OLD.is_active, OLD.tenant_id, OLD.is_superuser) IS DISTINCT FROM
            (NEW.role, NEW.is_active, NEW.tenant_id, NEW.is_superuser)
        ) EXECUTE FUNCTION arkham_auth.clear_team_account()""",
        """CREATE FUNCTION arkham_auth.clear_team_project() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM arkham_auth.team_assignments WHERE project_id = OLD.id;
            RETURN NEW;
        END $$""",
        """CREATE TRIGGER clear_team_project AFTER UPDATE ON arkham_frame.projects
        FOR EACH ROW WHEN (
            OLD.tenant_id IS DISTINCT FROM NEW.tenant_id
            OR coalesce(NEW.settings->>'status','active') <> 'active'
        ) EXECUTE FUNCTION arkham_auth.clear_team_project()""",
    ):
        conn.execute(text(statement))
