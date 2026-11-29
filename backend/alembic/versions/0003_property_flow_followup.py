"""property availability + own question flow, lead status follow_up

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-28

Additive only: existing rows keep their values (new columns are empty / NULL).
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

OLD_STATUSES = "('new', 'contacted', 'qualified', 'site_visit', 'negotiation', 'won', 'lost', 'nurture')"
NEW_STATUSES = "('new', 'contacted', 'follow_up', 'qualified', 'site_visit', 'negotiation', 'won', 'lost', 'nurture')"


def upgrade() -> None:
    op.add_column("properties", sa.Column("availability", sa.String(length=300), nullable=True))
    op.add_column("properties", sa.Column("flow_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(op.f("fk_properties_flow_id_question_flows"), "properties", "question_flows",
                          ["flow_id"], ["id"], ondelete="SET NULL")
    op.drop_constraint(op.f("ck_leads_status_valid"), "leads", type_="check")
    op.create_check_constraint(op.f("ck_leads_status_valid"), "leads", f"status IN {NEW_STATUSES}")


def downgrade() -> None:
    op.execute("UPDATE leads SET status = 'contacted' WHERE status = 'follow_up'")
    op.drop_constraint(op.f("ck_leads_status_valid"), "leads", type_="check")
    op.create_check_constraint(op.f("ck_leads_status_valid"), "leads", f"status IN {OLD_STATUSES}")
    op.drop_constraint(op.f("fk_properties_flow_id_question_flows"), "properties", type_="foreignkey")
    op.drop_column("properties", "flow_id")
    op.drop_column("properties", "availability")
