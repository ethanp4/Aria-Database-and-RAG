"""chatbot/migrations/0001 creates the RAG index tables exactly as rag/README.md "Index tables (DDL)".

The test database is built by running migrations, so these assertions check the migrated schema.
Skipped where the PostgreSQL server has no pgvector (the migration skips the DDL there).
"""
from django.db import connection
from django.test import TestCase


def vector_available():
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
        return cursor.fetchone() is not None


class RagTablesMigrationTests(TestCase):
    def setUp(self):
        if not vector_available():
            self.skipTest('pgvector not available on this PostgreSQL server')

    def columns(self, table):
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
                       pg_get_expr(d.adbin, d.adrelid), a.attgenerated
                FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
                ORDER BY a.attnum""", [table])
            return {name: (typ, notnull, default, generated) for name, typ, notnull, default, generated
                    in cursor.fetchall()}

    def test_extension_installed(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            self.assertIsNotNone(cursor.fetchone())

    def test_chunks_table_matches_the_indexer_ddl(self):
        cols = self.columns('rag_document_chunks')
        self.assertEqual(list(cols), ['source_path', 'chunk_index', 'title', 'heading', 'content',
                                      'document_hash', 'embedding', 'updated_at', 'search_vector'])
        for name in ['source_path', 'title', 'heading', 'content', 'document_hash']:
            self.assertEqual(cols[name][:2], ('text', True), name)
        self.assertEqual(cols['chunk_index'][:2], ('integer', True))
        self.assertEqual(cols['embedding'][:2], ('vector(384)', True))
        self.assertEqual(cols['updated_at'][:3], ('timestamp with time zone', True, 'now()'))
        typ, _, expr, generated = cols['search_vector']
        self.assertEqual((typ, generated), ('tsvector', 's'))  # GENERATED ... STORED
        for weight, column in [('A', 'title'), ('B', 'heading'), ('C', 'content')]:
            self.assertIn(f"to_tsvector('english'::regconfig, {column}), '{weight}'", expr)

    def test_chunks_primary_key_and_gin_index(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                           "WHERE conrelid = 'rag_document_chunks'::regclass AND contype = 'p'")
            self.assertEqual(cursor.fetchone()[0], 'PRIMARY KEY (source_path, chunk_index)')
            cursor.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_rag_chunks_search'")
            self.assertIn('USING gin (search_vector)', cursor.fetchone()[0])

    def test_index_meta_is_a_single_row_table(self):
        cols = self.columns('rag_index_meta')
        self.assertEqual(list(cols), ['id', 'embed_model', 'dimensions', 'updated_at'])
        self.assertEqual(cols['id'][:3], ('smallint', True, '1'))
        self.assertEqual(cols['embed_model'][:2], ('text', True))
        self.assertEqual(cols['dimensions'][:2], ('integer', True))
        self.assertEqual(cols['updated_at'][:3], ('timestamp with time zone', True, 'now()'))
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                           "WHERE conrelid = 'rag_index_meta'::regclass AND contype IN ('c', 'p')")
            self.assertEqual(sorted(row[0] for row in cursor.fetchall()),
                             ['CHECK ((id = 1))', 'PRIMARY KEY (id)'])

    def test_empty_index_meta_still_fails_closed(self):
        # the migration creates the table but no row: the chatbot must still demand a re-index
        from chatbot import retrieval
        self.assertIsNone(retrieval._index_state())
