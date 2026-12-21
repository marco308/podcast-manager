"""Index sync_logs for its lookups and drop orphaned rows (issues #438, #444)

Revision ID: 023_sync_log_index_and_orphans
Revises: 022_run_history
Create Date: 2026-12-21

"Last run of this job" and the run history both read ``sync_logs`` by
``job_type``, newest first, and the table had no index at all.

The app now turns on SQLite's foreign keys. Rows written before that may point
at a parent that is gone, and such a row can't be updated any more, so they are
removed. Nothing could reach them: they belonged to a deleted playlist, podcast
or user.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "023_sync_log_index_and_orphans"
down_revision: str | None = "022_run_history"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_sync_logs_job_type_started_at", "sync_logs", ["job_type", "started_at"])

    # Parents first: a playlist removed here orphans its assignments.
    op.execute("DELETE FROM playlists WHERE user_id NOT IN (SELECT id FROM users)")
    op.execute("DELETE FROM sessions WHERE user_id NOT IN (SELECT id FROM users)")
    op.execute(
        "DELETE FROM playlist_podcasts "
        "WHERE playlist_id NOT IN (SELECT id FROM playlists) OR podcast_id NOT IN (SELECT id FROM podcasts)"
    )


def downgrade() -> None:
    op.drop_index("ix_sync_logs_job_type_started_at", table_name="sync_logs")
