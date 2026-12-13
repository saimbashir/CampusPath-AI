"""Hold new accounts until their email address is verified."""
from alembic import op
import sqlalchemy as sa

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'email_verifications',
        sa.Column('email', sa.String(254), primary_key=True),
        sa.Column('university_id', sa.String(80), nullable=False, unique=True),
        sa.Column('name', sa.String(120), nullable=False),
        sa.Column('password', sa.Text(), nullable=False),
        sa.Column('role', sa.String(12), nullable=False),
        sa.Column('profile', sa.JSON(), nullable=False),
        sa.Column('teacher_key_digest', sa.String(64), nullable=True),
        sa.Column('code_digest', sa.String(64), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('expires', sa.DateTime(), nullable=False),
        sa.Column('created', sa.DateTime(), nullable=True),
    )


def downgrade():
    op.drop_table('email_verifications')
