from alembic import op
import sqlalchemy as sa


revision = "0088"
down_revision = "0087"
branch_labels = None
depends_on = None

CLIENTS = "oauth_clients"
GRANTS = "oauth_grants"
CODES = "oauth_codes"
TOKENS = "oauth_tokens"
CONSENTS = "oauth_consents"


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.create_table(
        CLIENTS,
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column("redirect_uris", sa.Text(), nullable=False),
        sa.Column("auth_method", sa.String(), nullable=False),
        sa.Column("secret_hash", sa.String(), nullable=True),
        sa.Column("created", sa.Float(), nullable=False),
        sa.Column("last_used", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("auth_method IN ('none', 'client_secret_post', 'client_secret_basic')", name="ck_oauth_clients_auth_method"),
    )
    op.create_table(
        GRANTS,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("sub", sa.String(), nullable=True),
        sa.Column("email", sa.String(), nullable=True),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("resource", sa.String(), nullable=False),
        sa.Column("created", sa.Float(), nullable=False),
        sa.Column("last_used", sa.Float(), nullable=True),
        sa.Column("revoked", sa.Float(), nullable=True),
        sa.Column("revoked_reason", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["client_id"], [f"{CLIENTS}.id"], ondelete="CASCADE"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_oauth_grants_client_id", GRANTS, ["client_id"])
    op.create_table(
        CODES,
        sa.Column("code_hash", sa.String(), nullable=False),
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("grant_id", sa.Integer(), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("code_challenge", sa.String(), nullable=False),
        sa.Column("resource", sa.String(), nullable=False),
        sa.Column("created", sa.Float(), nullable=False),
        sa.Column("used", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("code_hash"),
        sa.ForeignKeyConstraint(["client_id"], [f"{CLIENTS}.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["grant_id"], [f"{GRANTS}.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_oauth_codes_grant_id", CODES, ["grant_id"])
    op.create_table(
        TOKENS,
        sa.Column("token_hash", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("grant_id", sa.Integer(), nullable=False),
        sa.Column("created", sa.Float(), nullable=False),
        sa.Column("expires", sa.Float(), nullable=False),
        sa.Column("consumed", sa.Float(), nullable=True),
        sa.Column("replaced_by", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("token_hash"),
        sa.ForeignKeyConstraint(["grant_id"], [f"{GRANTS}.id"], ondelete="CASCADE"),
        sa.CheckConstraint("kind IN ('access', 'refresh')", name="ck_oauth_tokens_kind"),
    )
    op.create_index("ix_oauth_tokens_grant_id", TOKENS, ["grant_id"])
    op.create_table(
        CONSENTS,
        sa.Column("token_hash", sa.String(), nullable=False),
        sa.Column("params", sa.Text(), nullable=False),
        sa.Column("created", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("token_hash"),
    )


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.drop_table(CONSENTS)
    op.drop_index("ix_oauth_tokens_grant_id", table_name=TOKENS)
    op.drop_table(TOKENS)
    op.drop_index("ix_oauth_codes_grant_id", table_name=CODES)
    op.drop_table(CODES)
    op.drop_index("ix_oauth_grants_client_id", table_name=GRANTS)
    op.drop_table(GRANTS)
    op.drop_table(CLIENTS)
