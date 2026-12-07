"""manage.py warm_models: download/load the fastembed model before the first chat request."""
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings

from chatbot import providers
from chatbot.providers import ProviderUnavailable


def run(*args):
    out, err = StringIO(), StringIO()
    call_command('warm_models', *args, stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


class WarmModelsTests(SimpleTestCase):
    @override_settings(ARIA_EMBED_PROVIDER='ollama')
    def test_nothing_to_warm_for_ollama(self):
        with mock.patch.object(providers, 'get_embedder') as get_embedder:
            out, _ = run()
        get_embedder.assert_not_called()
        self.assertIn('nothing to warm', out)

    @override_settings(ARIA_EMBED_PROVIDER='fastembed')
    def test_fastembed_is_loaded_and_used_once(self):
        embedder = mock.Mock(model_id='all-MiniLM-L6-v2')
        embedder.embed.return_value = [[0.0] * 384]
        with mock.patch.object(providers, 'get_embedder', return_value=embedder):
            out, _ = run()
        embedder.embed.assert_called_once()
        self.assertIn('all-MiniLM-L6-v2', out)

    @override_settings(ARIA_EMBED_PROVIDER='fastembed')
    def test_failure_warns_but_does_not_block_startup(self):
        # the shop must start even if the model can't be downloaded; the chatbot fails closed (503)
        embedder = mock.Mock(model_id='all-MiniLM-L6-v2')
        embedder.embed.side_effect = ProviderUnavailable('fastembed model load failed: OSError')
        with mock.patch.object(providers, 'get_embedder', return_value=embedder):
            _, err = run()
        self.assertIn('fastembed model load failed', err)

    @override_settings(ARIA_EMBED_PROVIDER='fastembed')
    def test_strict_mode_fails(self):
        embedder = mock.Mock(model_id='all-MiniLM-L6-v2')
        embedder.embed.side_effect = ProviderUnavailable('boom')
        with mock.patch.object(providers, 'get_embedder', return_value=embedder), \
                self.assertRaises(CommandError):
            run('--strict')
