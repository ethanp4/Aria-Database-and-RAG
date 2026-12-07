"""RAG index tables (closes RAGHandoff item 7): pgvector + rag_document_chunks + rag_index_meta.

The DDL is exactly rag/README.md "Index tables (DDL)", which rag/ingest_documents.py also runs.
Every statement is IF NOT EXISTS, so databases where the indexer already created the tables
migrate cleanly. Raw SQL with no Django models: the chatbot reads these tables with SQL
(chatbot/retrieval.py) and only the indexer writes them.

On a PostgreSQL server without the pgvector extension available (e.g. a plain postgres image)
the DDL is skipped with a warning so the rest of the schema still migrates; the chatbot then
answers 503 "re-index required" until pgvector is installed and the indexer has run.

Reverse is a no-op: the tables hold derived data, and dropping them on a rollback of this app
would silently disable the chatbot. Drop them by hand-written migration if ever needed.
"""
import sys

from django.db import migrations

DDL = [
    'CREATE EXTENSION IF NOT EXISTS vector',
    """
    CREATE TABLE IF NOT EXISTS rag_document_chunks (
      source_path TEXT NOT NULL,
      chunk_index INTEGER NOT NULL,
      title TEXT NOT NULL,
      heading TEXT NOT NULL,
      content TEXT NOT NULL,
      document_hash TEXT NOT NULL,
      embedding VECTOR(384) NOT NULL,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      PRIMARY KEY (source_path, chunk_index)
    )
    """,
    # full-text side of hybrid search (generated: the indexer never writes it)
    """
    ALTER TABLE rag_document_chunks ADD COLUMN IF NOT EXISTS search_vector TSVECTOR
      GENERATED ALWAYS AS (
        setweight(to_tsvector('english', title), 'A') ||
        setweight(to_tsvector('english', heading), 'B') ||
        setweight(to_tsvector('english', content), 'C')
      ) STORED
    """,
    'CREATE INDEX IF NOT EXISTS idx_rag_chunks_search ON rag_document_chunks USING GIN (search_vector)',
    # one row (id = 1): the embedding space every vector above belongs to
    """
    CREATE TABLE IF NOT EXISTS rag_index_meta (
      id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
      embed_model TEXT NOT NULL,
      dimensions INTEGER NOT NULL,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
]


def create_rag_tables(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
        available = cursor.fetchone() is not None
    if not available:
        sys.stderr.write('\n  WARNING: pgvector is not available on this PostgreSQL server; skipped the RAG '
                         'index tables (chatbot answers 503 until pgvector is installed and '
                         'rag/ingest_documents.py has run).\n')
        return
    for statement in DDL:
        schema_editor.execute(statement)


class Migration(migrations.Migration):
    dependencies = []

    operations = [
        migrations.RunPython(create_rag_tables, migrations.RunPython.noop, elidable=False),
    ]
