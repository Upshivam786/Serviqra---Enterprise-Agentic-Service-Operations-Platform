"""searchable documents

Adds the tables for knowledge search: documents, their readers, versions and
passages, the search indexes, and the embeddings and indexing state of each
version. No existing table changes.

Triggers keep what was uploaded and approved from changing, allow only the
approved state changes, and refuse deletion.

Downgrade loses data: every document with its files, text and embeddings. It
counts them and refuses unless run as
`alembic -x allow_history_loss=true downgrade 0005`. Audit records are kept.
Qdrant is not touched: delete its volume as well.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-24 20:00:00.000000+00:00
"""

import logging
import sys

import sqlalchemy as sa
from alembic import context, op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

log = logging.getLogger(f"alembic.{__name__}")

HISTORY_LOSS_FLAG = "allow_history_loss"
# In an order in which they can be dropped.
TABLES = (
    "chunk_embeddings",
    "version_indexing",
    "document_chunks",
    "document_versions",
    "document_roles",
    "documents",
    "search_indexes",
)
GUARDED = (
    "documents",
    "document_roles",
    "document_versions",
    "document_chunks",
    "chunk_embeddings",
)
_GUARDS = {
    "documents": """
        IF TG_OP = 'DELETE' THEN
            problem := 'documents cannot be deleted';
        ELSIF TG_OP = 'UPDATE' THEN
            IF OLD.removed_at IS NOT NULL THEN
                problem := 'a removed document cannot change';
            ELSIF (NEW.id, NEW.title, NEW.is_sample, NEW.created_by_user_id, NEW.created_at)
                  IS DISTINCT FROM
                  (OLD.id, OLD.title, OLD.is_sample, OLD.created_by_user_id, OLD.created_at)
            THEN
                problem := 'only the readers of a document can change';
            END IF;
        END IF;
    """,
    "document_versions": """
        IF TG_OP = 'DELETE' THEN
            problem := 'document versions cannot be deleted';
        ELSIF TG_OP = 'INSERT' THEN
            IF NEW.status <> 'uploaded' THEN
                problem := 'a document version starts as uploaded';
            END IF;
        ELSIF OLD.status IN ('failed', 'replaced', 'discarded', 'removed') THEN
            problem := 'a finished document version cannot change';
        ELSIF (NEW.id, NEW.document_id, NEW.number, NEW.media_type, NEW.size_bytes, NEW.sha256,
               NEW.content, NEW.uploaded_by_user_id, NEW.created_at)
              IS DISTINCT FROM
              (OLD.id, OLD.document_id, OLD.number, OLD.media_type, OLD.size_bytes, OLD.sha256,
               OLD.content, OLD.uploaded_by_user_id, OLD.created_at)
        THEN
            problem := 'an uploaded file cannot change';
        ELSIF (NEW.extracted_text, NEW.pages_without_text, NEW.pages_with_notes)
              IS DISTINCT FROM 
                  (OLD.extracted_text, OLD.pages_without_text, OLD.pages_with_notes)
              AND (OLD.status, NEW.status) <> ('uploaded', 'in_review')
        THEN
            problem := 'the text of a document version cannot change';
        ELSIF (NEW.approved_by_user_id, NEW.approved_at)
              IS DISTINCT FROM (OLD.approved_by_user_id, OLD.approved_at)
              AND (OLD.status, NEW.status) <> ('in_review', 'indexing')
        THEN
            problem := 'an approval cannot change';
        ELSIF NEW.status <> OLD.status AND (OLD.status, NEW.status) NOT IN (
            ('uploaded', 'failed'), ('uploaded', 'in_review'), ('in_review', 'indexing'),
            ('indexing', 'published'), ('published', 'replaced'),
            ('uploaded', 'discarded'), ('in_review', 'discarded'), ('indexing', 'discarded'),
            ('uploaded', 'removed'), ('in_review', 'removed'), ('indexing', 'removed'),
            ('published', 'removed'))
        THEN
            problem := format('a document version cannot go from %s to %s',
                              OLD.status, NEW.status);
        END IF;
    """,
    # So nothing can be added to a text once someone may have reviewed it.
    "document_chunks": """
        IF TG_OP <> 'INSERT' THEN
            problem := 'passages cannot change';
        ELSIF NOT EXISTS (SELECT FROM document_versions
                          WHERE id = NEW.version_id AND status = 'uploaded' FOR SHARE) THEN
            problem := 'passages are saved before the review';
        END IF;
    """,
    "document_roles": """
        IF EXISTS (SELECT FROM documents WHERE removed_at IS NOT NULL
                   AND (TG_OP <> 'INSERT' AND id = OLD.document_id
                        OR TG_OP <> 'DELETE' AND id = NEW.document_id)) THEN
            problem := 'a removed document cannot change';
        END IF;
    """,
    "chunk_embeddings": """
        IF TG_OP = 'UPDATE' THEN
            problem := 'embeddings cannot change';
        END IF;
    """,
}


def upgrade() -> None:
    op.create_table(
        "search_indexes",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("splitter_version", sa.Integer(), nullable=False),
        sa.Column("min_score", sa.Float(), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "building",
                "active",
                "retired",
                name="state",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("dimensions > 0", name=op.f("ck_search_indexes_dimensions_positive")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_search_indexes")),
    )
    op.create_index(
        "uq_search_indexes_state_active",
        "search_indexes",
        ["state"],
        unique=True,
        postgresql_where=sa.text("state = 'active'"),
    )
    op.create_index(
        "uq_search_indexes_state_building",
        "search_indexes",
        ["state"],
        unique=True,
        postgresql_where=sa.text("state = 'building'"),
    )
    op.create_table(
        "documents",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column(
            "readers",
            sa.Enum(
                "everyone",
                "staff",
                "roles",
                name="readers",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("is_sample", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=False),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("title ~ '[^[:space:]]'", name=op.f("ck_documents_title_not_blank")),
        sa.CheckConstraint(
            "(removed_at IS NULL) = (removed_by_user_id IS NULL)",
            name=op.f("ck_documents_removal_complete"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name=op.f("fk_documents_created_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["removed_by_user_id"],
            ["users.id"],
            name=op.f("fk_documents_removed_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_documents")),
    )
    op.create_index(
        op.f("ix_documents_created_by_user_id"), "documents", ["created_by_user_id"], unique=False
    )
    op.create_index(
        op.f("ix_documents_removed_by_user_id"), "documents", ["removed_by_user_id"], unique=False
    )
    op.create_index(
        "uq_documents_title_not_removed",
        "documents",
        [sa.literal_column("lower(title)")],
        unique=True,
        postgresql_where=sa.text("removed_at IS NULL"),
    )
    op.create_table(
        "document_roles",
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column(
            "role",
            sa.Enum(
                "customer",
                "support_agent",
                "manager",
                "administrator",
                "auditor",
                name="role",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name=op.f("fk_document_roles_document_id_documents"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("document_id", "role", name=op.f("pk_document_roles")),
    )
    op.create_table(
        "document_versions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "uploaded",
                "failed",
                "in_review",
                "indexing",
                "published",
                "replaced",
                "discarded",
                "removed",
                name="status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="uploaded",
            nullable=False,
        ),
        sa.Column(
            "media_type",
            sa.Enum(
                "text/plain",
                "text/markdown",
                "application/pdf",
                name="media_type",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("extracted_text", sa.Text(), nullable=True),
        sa.Column(
            "pages_without_text", sa.ARRAY(sa.Integer()), server_default="{}", nullable=False
        ),
        sa.Column("pages_with_notes", sa.ARRAY(sa.Integer()), server_default="{}", nullable=False),
        sa.Column("failure_code", sa.String(length=64), nullable=True),
        sa.Column("uploaded_by_user_id", sa.Uuid(), nullable=False),
        sa.Column("approved_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(status = 'failed') = (failure_code IS NOT NULL)",
            name=op.f("ck_document_versions_failure_code_matches_status"),
        ),
        sa.CheckConstraint(
            "CASE WHEN status IN ('uploaded', 'failed', 'in_review') THEN approved_by_user_id IS NULL WHEN status IN ('indexing', 'published', 'replaced') THEN approved_by_user_id IS NOT NULL ELSE true END",
            name=op.f("ck_document_versions_approval_matches_status"),
        ),
        sa.CheckConstraint(
            "extracted_text IS NOT NULL OR status IN ('uploaded', 'failed', 'discarded', 'removed')",
            name=op.f("ck_document_versions_text_before_review"),
        ),
        sa.CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_document_versions_sha256_format")
        ),
        sa.CheckConstraint(
            "(approved_by_user_id IS NULL) = (approved_at IS NULL)",
            name=op.f("ck_document_versions_approval_complete"),
        ),
        sa.CheckConstraint(
            "approved_by_user_id = uploaded_by_user_id",
            name=op.f("ck_document_versions_approved_by_the_uploader"),
        ),
        sa.CheckConstraint("number > 0", name=op.f("ck_document_versions_number_positive")),
        sa.CheckConstraint(
            "size_bytes > 0 AND size_bytes = octet_length(content)",
            name=op.f("ck_document_versions_size_matches_content"),
        ),
        sa.ForeignKeyConstraint(
            ["approved_by_user_id"],
            ["users.id"],
            name=op.f("fk_document_versions_approved_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name=op.f("fk_document_versions_document_id_documents"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["uploaded_by_user_id"],
            ["users.id"],
            name=op.f("fk_document_versions_uploaded_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_document_versions")),
        sa.UniqueConstraint(
            "document_id", "number", name=op.f("uq_document_versions_document_id_number")
        ),
    )
    op.create_index(
        op.f("ix_document_versions_approved_by_user_id"),
        "document_versions",
        ["approved_by_user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_document_versions_status"), "document_versions", ["status"], unique=False
    )
    op.create_index(
        op.f("ix_document_versions_uploaded_by_user_id"),
        "document_versions",
        ["uploaded_by_user_id"],
        unique=False,
    )
    op.create_index(
        "uq_document_versions_document_id_in_progress",
        "document_versions",
        ["document_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('uploaded', 'in_review', 'indexing')"),
    )
    op.create_index(
        "uq_document_versions_document_id_published",
        "document_versions",
        ["document_id"],
        unique=True,
        postgresql_where=sa.text("status = 'published'"),
    )
    op.create_table(
        "document_chunks",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("section", sa.Text(), nullable=False),
        sa.Column("page", sa.Integer(), nullable=True),
        sa.Column("start_offset", sa.Integer(), nullable=False),
        sa.Column("end_offset", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.CheckConstraint("text ~ '[^[:space:]]'", name=op.f("ck_document_chunks_text_not_blank")),
        sa.CheckConstraint("page > 0", name=op.f("ck_document_chunks_page_positive")),
        sa.CheckConstraint("position >= 0", name=op.f("ck_document_chunks_position_not_negative")),
        sa.CheckConstraint(
            "start_offset >= 0 AND end_offset > start_offset",
            name=op.f("ck_document_chunks_offsets_ordered"),
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["document_versions.id"],
            name=op.f("fk_document_chunks_version_id_document_versions"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_document_chunks")),
        sa.UniqueConstraint(
            "version_id", "position", name=op.f("uq_document_chunks_version_id_position")
        ),
    )
    op.create_table(
        "version_indexing",
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("index_id", sa.Uuid(), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "pending",
                "ready",
                name="state",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failure_code", sa.String(length=64), nullable=True),
        sa.CheckConstraint(
            "state = 'pending' OR (next_attempt_at IS NULL AND failure_code IS NULL)",
            name=op.f("ck_version_indexing_schedule_only_while_pending"),
        ),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_version_indexing_attempts_not_negative")),
        sa.ForeignKeyConstraint(
            ["index_id"],
            ["search_indexes.id"],
            name=op.f("fk_version_indexing_index_id_search_indexes"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["document_versions.id"],
            name=op.f("fk_version_indexing_version_id_document_versions"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("version_id", "index_id", name=op.f("pk_version_indexing")),
    )
    op.create_index(
        op.f("ix_version_indexing_index_id"), "version_indexing", ["index_id"], unique=False
    )
    op.create_table(
        "chunk_embeddings",
        sa.Column("chunk_id", sa.Uuid(), nullable=False),
        sa.Column("index_id", sa.Uuid(), nullable=False),
        sa.Column("vector", sa.ARRAY(sa.REAL()), nullable=False),
        sa.CheckConstraint(
            "cardinality(vector) > 0", name=op.f("ck_chunk_embeddings_vector_not_empty")
        ),
        sa.ForeignKeyConstraint(
            ["chunk_id"],
            ["document_chunks.id"],
            name=op.f("fk_chunk_embeddings_chunk_id_document_chunks"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["index_id"],
            ["search_indexes.id"],
            name=op.f("fk_chunk_embeddings_index_id_search_indexes"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("chunk_id", "index_id", name=op.f("pk_chunk_embeddings")),
    )
    op.create_index(
        op.f("ix_chunk_embeddings_index_id"), "chunk_embeddings", ["index_id"], unique=False
    )

    for table, body in _GUARDS.items():
        op.execute(
            f"CREATE FUNCTION guard_{table}() RETURNS trigger LANGUAGE plpgsql AS $$ "
            f"DECLARE problem text; BEGIN {body} "
            "IF problem IS NOT NULL THEN "
            "RAISE EXCEPTION '%', problem USING ERRCODE = 'restrict_violation'; END IF; "
            "IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER {table}_guard BEFORE INSERT OR UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION guard_{table}()"
        )


def _history_loss_allowed() -> bool:
    return context.get_x_argument(as_dictionary=True).get(HISTORY_LOSS_FLAG) == "true"


def downgrade() -> None:
    # So that nothing is saved between counting and dropping.
    op.execute("LOCK TABLE documents, document_versions IN ACCESS EXCLUSIVE MODE")
    documents, versions, published = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT (SELECT count(*) FROM documents), "
                "(SELECT count(*) FROM document_versions), "
                "(SELECT count(*) FROM document_versions WHERE status = 'published')"
            )
        )
        .one()
    )
    if documents:
        lost = (
            f"{documents} document(s) with {versions} uploaded file(s), their text and their "
            f"embeddings, of which {published} published"
        )
        if not _history_loss_allowed():
            raise RuntimeError(
                f"Refusing to downgrade 0006: this destroys {lost}. Nothing was changed. To "
                f"accept the loss, run `alembic -x {HISTORY_LOSS_FLAG}=true downgrade 0005`."
            )
        message = f"Downgrading 0006 permanently destroys {lost}."
        log.warning(message)
        # env.py configures no logging, so tell the operator directly as well.
        print(f"WARNING: {message}", file=sys.stderr)  # noqa: T201
    for table in TABLES:
        op.drop_table(table)  # with its trigger
    for table in GUARDED:
        op.execute(f"DROP FUNCTION guard_{table}()")
