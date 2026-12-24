"""Documents that can be searched, their versions, passages and embeddings (Phase 4).

PostgreSQL is the source of truth. Qdrant holds only copies of the vectors and
can be rebuilt from here. Database triggers (migration 0006) keep what was
uploaded and approved from changing, allow only the approved state changes, and
refuse deletion.
"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    REAL,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UuidPk, checked_enum
from app.models.user import RoleName

MAX_TITLE_LENGTH = 200


class DocumentReaders(StrEnum):
    EVERYONE = "everyone"  # every signed-in user with a role, customers included
    STAFF = "staff"
    ROLES = "roles"  # those in document_roles, and nobody if there are none


class VersionStatus(StrEnum):
    UPLOADED = "uploaded"
    FAILED = "failed"
    IN_REVIEW = "in_review"
    INDEXING = "indexing"
    PUBLISHED = "published"
    REPLACED = "replaced"
    DISCARDED = "discarded"
    REMOVED = "removed"


class MediaType(StrEnum):
    TEXT = "text/plain"
    MARKDOWN = "text/markdown"
    PDF = "application/pdf"


class IndexState(StrEnum):
    BUILDING = "building"
    ACTIVE = "active"
    RETIRED = "retired"


class IndexingState(StrEnum):
    PENDING = "pending"
    READY = "ready"


class Document(TimestampMixin, Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint("title ~ '[^[:space:]]'", name="title_not_blank"),
        CheckConstraint(
            "(removed_at IS NULL) = (removed_by_user_id IS NULL)", name="removal_complete"
        ),
        Index(
            "uq_documents_title_not_removed",
            text("lower(title)"),
            unique=True,
            postgresql_where=text("removed_at IS NULL"),
        ),
    )

    id: Mapped[UuidPk]
    # Part of what is embedded and cited, so it never changes.
    title: Mapped[str] = mapped_column(String(MAX_TITLE_LENGTH))
    readers: Mapped[DocumentReaders] = mapped_column(checked_enum(DocumentReaders, "readers"))
    # Made up for development, and the only kind that may be sent to OpenRouter (D50).
    is_sample: Mapped[bool] = mapped_column(default=False, server_default="false")
    created_by_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    removed_at: Mapped[datetime | None]
    removed_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    version: Mapped[int] = mapped_column(server_default="1")
    __mapper_args__ = {"version_id_col": version}

    reader_roles: Mapped[list["DocumentRole"]] = relationship(
        lazy="selectin", cascade="all, delete-orphan"
    )


class DocumentRole(Base):
    __tablename__ = "document_roles"

    document_id: Mapped[UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="RESTRICT"), primary_key=True
    )
    role: Mapped[RoleName] = mapped_column(checked_enum(RoleName, "role"), primary_key=True)


class DocumentVersion(TimestampMixin, Base):
    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "number"),
        CheckConstraint("number > 0", name="number_positive"),
        CheckConstraint(
            "size_bytes > 0 AND size_bytes = octet_length(content)", name="size_matches_content"
        ),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256_format"),
        CheckConstraint(
            "(status = 'failed') = (failure_code IS NOT NULL)", name="failure_code_matches_status"
        ),
        CheckConstraint(
            "(approved_by_user_id IS NULL) = (approved_at IS NULL)", name="approval_complete"
        ),
        # D42: only the uploader approves.
        CheckConstraint(
            "approved_by_user_id = uploaded_by_user_id", name="approved_by_the_uploader"
        ),
        CheckConstraint(
            "CASE WHEN status IN ('uploaded', 'failed', 'in_review') "
            "THEN approved_by_user_id IS NULL "
            "WHEN status IN ('indexing', 'published', 'replaced') "
            "THEN approved_by_user_id IS NOT NULL ELSE true END",
            name="approval_matches_status",
        ),
        CheckConstraint(
            "extracted_text IS NOT NULL OR status IN ('uploaded', 'failed', 'discarded', "
            "'removed')",
            name="text_before_review",
        ),
        Index(
            "uq_document_versions_document_id_in_progress",
            "document_id",
            unique=True,
            postgresql_where=text("status IN ('uploaded', 'in_review', 'indexing')"),
        ),
        Index(
            "uq_document_versions_document_id_published",
            "document_id",
            unique=True,
            postgresql_where=text("status = 'published'"),
        ),
    )

    id: Mapped[UuidPk]
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id", ondelete="RESTRICT"))
    number: Mapped[int]
    status: Mapped[VersionStatus] = mapped_column(
        checked_enum(VersionStatus, "status"),
        default=VersionStatus.UPLOADED,
        server_default=VersionStatus.UPLOADED.value,
        index=True,
    )
    media_type: Mapped[MediaType] = mapped_column(checked_enum(MediaType, "media_type"))
    size_bytes: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))
    # Loaded only when asked for. There is no file name: nobody needs one.
    content: Mapped[bytes] = mapped_column(LargeBinary, deferred=True, deferred_raiseload=True)
    extracted_text: Mapped[str | None] = mapped_column(Text, deferred=True, deferred_raiseload=True)
    pages_without_text: Mapped[list[int]] = mapped_column(ARRAY(Integer), server_default="{}")
    # Comments and form fields, whose text is not in the extracted text.
    pages_with_notes: Mapped[list[int]] = mapped_column(ARRAY(Integer), server_default="{}")
    failure_code: Mapped[str | None] = mapped_column(String(64))
    uploaded_by_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    approved_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    approved_at: Mapped[datetime | None]


class DocumentChunk(Base):
    """One passage. Its ID is also its point's ID in Qdrant."""

    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint("version_id", "position"),
        CheckConstraint("position >= 0", name="position_not_negative"),
        CheckConstraint("page > 0", name="page_positive"),
        CheckConstraint("start_offset >= 0 AND end_offset > start_offset", name="offsets_ordered"),
        CheckConstraint("text ~ '[^[:space:]]'", name="text_not_blank"),
    )

    id: Mapped[UuidPk]
    version_id: Mapped[UUID] = mapped_column(
        ForeignKey("document_versions.id", ondelete="RESTRICT")
    )
    position: Mapped[int]
    section: Mapped[str] = mapped_column(Text)
    page: Mapped[int | None]
    # Where the passage is in the version's extracted text.
    start_offset: Mapped[int]
    end_offset: Mapped[int]
    text: Mapped[str] = mapped_column(Text)


class SearchIndex(Base):
    """One Qdrant collection. Vectors of different models or splitters never share one."""

    __tablename__ = "search_indexes"
    __table_args__ = (
        CheckConstraint("dimensions > 0", name="dimensions_positive"),
        Index(
            "uq_search_indexes_state_active",
            "state",
            unique=True,
            postgresql_where=text("state = 'active'"),
        ),
        Index(
            "uq_search_indexes_state_building",
            "state",
            unique=True,
            postgresql_where=text("state = 'building'"),
        ),
    )

    id: Mapped[UuidPk]
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    dimensions: Mapped[int]
    splitter_version: Mapped[int]
    min_score: Mapped[float]
    state: Mapped[IndexState] = mapped_column(checked_enum(IndexState, "state"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    @property
    def collection(self) -> str:
        return f"knowledge_{self.id.hex}"


class ChunkEmbedding(Base):
    __tablename__ = "chunk_embeddings"
    __table_args__ = (CheckConstraint("cardinality(vector) > 0", name="vector_not_empty"),)

    chunk_id: Mapped[UUID] = mapped_column(
        ForeignKey("document_chunks.id", ondelete="RESTRICT"), primary_key=True
    )
    index_id: Mapped[UUID] = mapped_column(
        ForeignKey("search_indexes.id", ondelete="RESTRICT"), primary_key=True, index=True
    )
    vector: Mapped[list[float]] = mapped_column(ARRAY(REAL))


class VersionIndexing(Base):
    """The work of putting a version into an index, and whether its points may exist.

    The row is deleted once the points of a version that is no longer needed are.
    """

    __tablename__ = "version_indexing"
    __table_args__ = (
        CheckConstraint("attempts >= 0", name="attempts_not_negative"),
        CheckConstraint(
            "state = 'pending' OR (next_attempt_at IS NULL AND failure_code IS NULL)",
            name="schedule_only_while_pending",
        ),
    )

    version_id: Mapped[UUID] = mapped_column(
        ForeignKey("document_versions.id", ondelete="RESTRICT"), primary_key=True
    )
    index_id: Mapped[UUID] = mapped_column(
        ForeignKey("search_indexes.id", ondelete="RESTRICT"), primary_key=True, index=True
    )
    state: Mapped[IndexingState] = mapped_column(
        checked_enum(IndexingState, "state"),
        default=IndexingState.PENDING,
        server_default=IndexingState.PENDING.value,
    )
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    # When it is tried next, or when the attempt being made counts as lost.
    next_attempt_at: Mapped[datetime | None]
    failure_code: Mapped[str | None] = mapped_column(String(64))
