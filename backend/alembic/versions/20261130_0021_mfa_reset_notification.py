"""Allow the MFA_RESET staff notification kind.

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-30

The kind column is a checked list of strings. Adding a value only widens the check.
"""

from collections.abc import Sequence

from app.database.migration_support import enum_check, replace_check

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = [
    "MATCH_CANDIDATE",
    "CASE_ASSIGNED",
    "ASSIGNMENT_APPROVAL_REQUESTED",
    "ASSIGNMENT_DECIDED",
    "GRIEVANCE_ASSIGNED",
    "GRIEVANCE_ESCALATED",
    "REPORT_READY",
    "CHAT_HANDOFF",
    "MFA_RESET",
]
_CONSTRAINT = "ck_staff_notifications_staff_notification_kind"


def upgrade() -> None:
    replace_check("staff_notifications", _CONSTRAINT, enum_check("kind", _KINDS))


def downgrade() -> None:
    from alembic import op

    op.execute("DELETE FROM staff_notifications WHERE kind = 'MFA_RESET'")
    replace_check("staff_notifications", _CONSTRAINT, enum_check("kind", _KINDS[:-1]))
