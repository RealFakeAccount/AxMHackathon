CREATE TABLE teams (
    id text PRIMARY KEY DEFAULT gen_random_uuid()::text,
    org_id text NOT NULL REFERENCES orgs(id),
    name text NOT NULL,
    parent_team_id text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (org_id, id),
    FOREIGN KEY (org_id, parent_team_id) REFERENCES teams(org_id, id),
    CHECK (id <> parent_team_id)
);
CREATE INDEX teams_children ON teams(org_id, parent_team_id);
CREATE INDEX teams_org_age ON teams(org_id, created_at, id);

CREATE TABLE team_memberships (
    org_id text NOT NULL,
    team_id text NOT NULL,
    user_id text NOT NULL,
    role text NOT NULL CHECK (role IN ('lead', 'member')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (org_id, team_id, user_id),
    FOREIGN KEY (org_id, team_id) REFERENCES teams(org_id, id) ON DELETE CASCADE,
    FOREIGN KEY (org_id, user_id) REFERENCES memberships(org_id, user_id) ON DELETE CASCADE
);
CREATE INDEX team_memberships_user ON team_memberships(org_id, user_id, team_id);
CREATE INDEX team_memberships_age ON team_memberships(org_id, team_id, created_at, user_id);

-- Walk upward from each selected descendant. A root has depth zero relative to itself.
CREATE VIEW team_ancestry AS
SELECT t.org_id, a.id AS ancestor_id, t.id AS descendant_id, a.depth
FROM teams t
CROSS JOIN LATERAL (
    WITH RECURSIVE ancestors(id, parent_team_id, depth) AS (
        SELECT t.id, t.parent_team_id, 0
        UNION ALL
        SELECT p.id, p.parent_team_id, a.depth + 1
        FROM ancestors a JOIN teams p ON p.id = a.parent_team_id AND p.org_id = t.org_id
    )
    SELECT id, depth FROM ancestors
) a;

ALTER TABLE events ADD COLUMN team_id text,
    ADD FOREIGN KEY (org_id, team_id) REFERENCES teams(org_id, id);
CREATE INDEX events_team ON events(org_id, team_id) WHERE team_id IS NOT NULL;

-- Historical owner subscriptions stay organization-wide. A lead subscription keeps
-- its creator across changes to that user's team and organization memberships.
ALTER TABLE webhooks ADD COLUMN lead_user_id text REFERENCES users(id);
CREATE INDEX webhooks_lead ON webhooks(org_id, lead_user_id) WHERE lead_user_id IS NOT NULL;

GRANT SELECT, DELETE ON teams, team_memberships TO gatehouse_app;
GRANT INSERT (org_id, name, parent_team_id) ON teams TO gatehouse_app;
GRANT INSERT (org_id, team_id, user_id, role) ON team_memberships TO gatehouse_app;
GRANT UPDATE (name, parent_team_id) ON teams TO gatehouse_app;
GRANT UPDATE (team_id) ON events TO gatehouse_app;
GRANT SELECT ON team_ancestry TO gatehouse_app;
