"""Download (first run, ~90 MB) and test-load the in-process embedding model before serving.

The container CMD runs this in its own process before gunicorn starts, so the model files are on
disk and a broken model shows up in the startup log. It does not load the model into the gunicorn
workers: each worker still loads it from disk (a second or two) on its first chat question.
Point ARIA_FASTEMBED_CACHE_DIR at persistent storage so restarts reuse the files.
With the Ollama provider there is nothing in-process to warm.

A failure only warns (exit 0) unless --strict: the shop must start even when the model can't
be fetched; the chatbot then fails closed with a 503, as it does for any provider failure.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from chatbot import providers


class Command(BaseCommand):
    help = ('Download and test-load the fastembed embedding model before serving (each gunicorn '
            'worker still loads it on its first chat question).')

    def add_arguments(self, parser):
        parser.add_argument('--strict', action='store_true', help='exit with an error if warming fails')

    def handle(self, *args, strict=False, **options):
        if settings.ARIA_EMBED_PROVIDER != 'fastembed':
            self.stdout.write(f'ARIA_EMBED_PROVIDER={settings.ARIA_EMBED_PROVIDER}: nothing to warm.')
            return
        try:
            embedder = providers.get_embedder()
            embedder.embed(['warm-up'])
        except providers.ProviderUnavailable as exc:
            message = f'warm_models: {exc}'
            if strict:
                raise CommandError(message) from exc
            self.stderr.write(f'WARNING: {message}; the chatbot will answer 503 until the model loads.')
            return
        self.stdout.write(self.style.SUCCESS(f'fastembed model {embedder.model_id} is ready '
                                             f'(cache: {settings.ARIA_FASTEMBED_CACHE_DIR or "default"}).'))
