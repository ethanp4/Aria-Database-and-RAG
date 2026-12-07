"""Security review L9: rag/ingest_documents.py reads only rag/documents and connects safely.

The indexer lives outside the Django project (repo root rag/). In CI the repo is checked out
whole; in the compose image mount it at /rag (docs: CLAUDE.md test command + `-v rag:/rag`).
"""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

INDEXER = Path(settings.BASE_DIR).parent / 'rag' / 'ingest_documents.py'


def load_indexer():
    spec = importlib.util.spec_from_file_location('aria_ingest_documents', INDEXER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class IngestGuardTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not INDEXER.exists():
            raise unittest.SkipTest(f'{INDEXER} not available here (mount the repo rag/ folder)')
        cls.ingest = load_indexer()
        if not hasattr(cls.ingest, 'connection_args'):
            # an image built before L9 carries an old copy at /rag: rebuild it or mount rag/
            raise unittest.SkipTest(f'{INDEXER} is an outdated copy (rebuild the image or mount rag/)')

    def test_documents_inside_the_folder_are_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp) / 'documents'
            (docs / 'shared').mkdir(parents=True)
            (docs / 'shared' / 'a.md').write_text('# A\ntext', encoding='utf-8')
            self.assertEqual([p.name for p in self.ingest.document_paths(docs)], ['a.md'])

    def test_a_link_out_of_the_folder_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp) / 'documents'
            docs.mkdir()
            secret = Path(tmp) / 'secret.md'
            secret.write_text('# Not a policy\nDB_PASSWORD=x', encoding='utf-8')
            try:
                os.symlink(secret, docs / 'policy.md')
            except (OSError, NotImplementedError):
                self.skipTest('symlinks not available')
            with self.assertRaises(SystemExit) as raised:
                self.ingest.document_paths(docs)
            self.assertIn('outside', str(raised.exception))

    def test_local_database_needs_a_password(self):
        with self.assertRaises(SystemExit) as raised:
            self.ingest.connection_args({'DB_NAME': 'aria'})
        self.assertIn('DB_PASSWORD', str(raised.exception))
        dsn, kwargs = self.ingest.connection_args({'DB_PASSWORD': 'local-pw'})
        self.assertIsNone(dsn)
        self.assertEqual(kwargs['password'], 'local-pw')

    def test_remote_database_url_forces_tls(self):
        for url in ('postgresql://u:p@ep-x.neon.tech/db',
                    'postgresql://u:p@ep-x.neon.tech/db?sslmode=disable',
                    'postgresql://u:p@ep-x.neon.tech/db?sslmode=prefer'):
            with self.subTest(url=url):
                self.assertEqual(self.ingest.connection_args({'DATABASE_URL': url}), (url, {'sslmode': 'require'}))

    def test_stricter_tls_and_local_hosts_are_left_alone(self):
        strict = 'postgresql://u:p@ep-x.neon.tech/db?sslmode=verify-full'
        self.assertEqual(self.ingest.connection_args({'DATABASE_URL': strict}), (strict, {}))
        for local in ('postgresql://u:p@localhost:5433/aria', 'postgresql://u:p@127.0.0.1/aria',
                      'postgresql://u:p@[::1]/aria'):
            with self.subTest(url=local):
                self.assertEqual(self.ingest.connection_args({'DATABASE_URL': local}), (local, {}))
