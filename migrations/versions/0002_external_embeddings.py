"""External-model embeddings (e.g. Azure OpenAI text-embedding-3-small) for benchmarking.

Kept in a side table keyed by (sku_id, model) so the production `skus.embedding` column (ONNX,
384-d) is untouched; the FK with ON DELETE CASCADE keeps both in one consistent unit.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

EXT_DIM = 1536


def upgrade() -> None:
    op.create_table(
        "sku_embeddings",
        sa.Column(
            "sku_id",
            sa.BigInteger(),
            sa.ForeignKey("skus.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("model", sa.String(64), primary_key=True),
        sa.Column("embedding", Vector(EXT_DIM), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_sku_embeddings_hnsw",
        "sku_embeddings",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_with={"m": 16, "ef_construction": 64},
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )


def downgrade() -> None:
    op.drop_table("sku_embeddings")
