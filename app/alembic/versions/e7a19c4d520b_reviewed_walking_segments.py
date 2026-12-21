"""Add reviewed, directed pedestrian links between physical stops.

Revision ID: e7a19c4d520b
Revises: d6e4b8a29f10
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "e7a19c4d520b"
down_revision = "d6e4b8a29f10"
branch_labels = None
depends_on = None


def upgrade():
  """Refuse ambiguous single-stop drafts rather than guessing a crossing endpoint."""
  op.execute("""DO $$ BEGIN
    IF to_regclass('public.walkingsegment') IS NOT NULL THEN
      RAISE EXCEPTION 'Existing walkingsegment draft requires verified endpoint reconciliation before upgrade';
    END IF;
  END $$;""")
  op.create_table(
    "walkingsegment",
    sa.Column("id", sa.Uuid(), primary_key=True),
    sa.Column("from_stop_id", sa.Uuid(), sa.ForeignKey("stops.id"), nullable=False),
    sa.Column("to_stop_id", sa.Uuid(), sa.ForeignKey("stops.id"), nullable=False),
    sa.Column("time", sa.Float(), nullable=False),
    sa.Column("geometry", postgresql.JSONB(), nullable=False),
    sa.Column("is_active", sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column("reviewed_by", sa.Uuid(), sa.ForeignKey("user.id"), nullable=False),
    sa.CheckConstraint("from_stop_id <> to_stop_id", name="ck_walking_distinct_stops"),
    sa.CheckConstraint("time > 0 AND time < 1e308", name="ck_walking_time"),
  )
  for column in ("from_stop_id", "to_stop_id"):
    op.create_index(f"ix_walkingsegment_{column}", "walkingsegment", [column])
  op.execute("UPDATE graphrevision SET version = version + 1 WHERE id = 1")


def downgrade():
  """Saved itineraries retain their walking snapshots after a schema rollback."""
  op.drop_table("walkingsegment")
  op.execute("UPDATE graphrevision SET version = version + 1 WHERE id = 1")
