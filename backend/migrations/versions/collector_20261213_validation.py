"""Record collector validation counts and runtime memory evidence."""
from alembic import op
import sqlalchemy as sa

revision = 'collector_20261213'
down_revision = 'writs_20261125'
branch_labels = depends_on = None

VALIDATION_FIELDS = {
    'validation_status': sa.String(16),
    'identical_duplicates': sa.Integer(),
    'conflicting_duplicates': sa.Integer(),
    'malformed_records': sa.Integer(),
    'rejected_records': sa.Integer(),
}
MEMORY_FIELDS = (
    'process_peak_rss_bytes', 'cgroup_memory_current_bytes', 'cgroup_memory_peak_bytes',
    'cgroup_memory_limit_bytes', 'cgroup_memory_limit_events', 'cgroup_oom_events', 'cgroup_oom_kill_events',
)


def upgrade():
    for table in ('collection_runs', 'feed_checks'):
        for name, column_type in VALIDATION_FIELDS.items():
            op.add_column(table, sa.Column(name, column_type, nullable=True))
    for name in MEMORY_FIELDS:
        op.add_column('collection_runs', sa.Column(name, sa.BigInteger(), nullable=True))
    op.add_column('feed_checks', sa.Column('payload_bytes', sa.Integer(), nullable=True))


def downgrade():
    op.drop_column('feed_checks', 'payload_bytes')
    for name in reversed(MEMORY_FIELDS):
        op.drop_column('collection_runs', name)
    for table in ('feed_checks', 'collection_runs'):
        for name in reversed(VALIDATION_FIELDS):
            op.drop_column(table, name)
