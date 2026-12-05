"""Effective event permissions for one organization member."""
from dataclasses import dataclass

from .common import auth, fail, lock_org, org_event


@dataclass(frozen=True)
class TeamAccess:
    user_id: str
    role: str
    covered: frozenset[str] | None
    led: frozenset[str]

    def covers(self, team_id):
        return self.covered is None or team_id is None or team_id in self.covered

    def leads(self, team_id):
        return team_id in self.led


def access_for_write(conn, org_id):
    # Membership edits and logout must each finish before this check or wait
    # for the write to commit. Take both locks before locking the target event.
    lock_org(conn, org_id, shared=True)
    user_id = auth(conn, lock_session=True)["id"]
    return access(conn, org_id, user_id)


def access(conn, org_id, user_id):
    # Read org membership and the team tree in one snapshot. A revoked member
    # must never be mistaken for unrestricted staff with zero team memberships.
    row = conn.execute("""
        WITH RECURSIVE membership AS (
            SELECT role FROM memberships WHERE org_id=%(org)s AND user_id=%(user)s
        ), reachable(team_id, is_lead) AS (
            SELECT tm.team_id, tm.role='lead' FROM team_memberships tm
            JOIN membership m ON m.role='staff'
            WHERE tm.org_id=%(org)s AND tm.user_id=%(user)s
            UNION
            SELECT t.id, r.is_lead FROM reachable r
            JOIN teams t ON t.parent_team_id=r.team_id AND t.org_id=%(org)s
        )
        SELECT role, ARRAY(SELECT team_id FROM reachable) AS covered,
               ARRAY(SELECT team_id FROM reachable WHERE is_lead) AS led
        FROM membership
    """, {"org": org_id, "user": user_id}).fetchone()
    if not row:
        fail(404)
    # Teams addendum, permission rules 1, 3 and 4: staff join the org first
    # and can see every event until an owner assigns their first team.
    return TeamAccess(user_id, row["role"], frozenset(row["covered"]) or None, frozenset(row["led"]))


def scoped_event(conn, scope, org_id, event_id, *, lock=False):
    event = org_event(conn, org_id, event_id, lock=lock)
    if not scope.covers(event["team_id"]):
        fail(404)
    return event
