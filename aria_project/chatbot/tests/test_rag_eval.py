from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from chatbot import rag_eval
from chatbot.retrieval import Retrieval

DOCS = 'rag/documents/'


def chunk(path, score, title='T'):
    return {'source_path': DOCS + path, 'title': title, 'heading': '', 'content': '', 'similarity': score,
            'score': score}


class LoadQuestionsTests(SimpleTestCase):
    def test_parses_the_yaml_subset(self):
        text = (
            '# comment\n'
            '- id: a\n'
            '  question: "How long: 30 days?"\n'
            '  category: exact\n'
            '  expect: answer\n'
            '  docs: [shared/a.md, shared/b.md]\n'
            '\n'
            '- id: b\n'
            '  question: What is 2+2?\n'
            '  category: out_of_scope\n'
            '  role: staff\n'
            '  expect: refuse\n'
        )
        questions = rag_eval.parse_questions(text)
        self.assertEqual(questions[0]['question'], 'How long: 30 days?')
        self.assertEqual(questions[0]['docs'], ['shared/a.md', 'shared/b.md'])
        self.assertEqual(questions[0]['role'], 'user')
        self.assertEqual(questions[1]['role'], 'staff')
        self.assertEqual(questions[1]['docs'], [])

    def test_rejects_malformed_input(self):
        for bad in ('id: a\n', '- id: a\n  question: q\n  expect: maybe\n  category: exact\n',
                    '- id: a\n  question: q\n  expect: answer\n  category: exact\n',  # answer needs docs
                    '- id: a\n  question: q\n  expect: refuse\n  category: exact\n- id: a\n  question: r\n'
                    '  expect: refuse\n  category: exact\n'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rag_eval.parse_questions(bad)

    def test_repo_question_set_is_valid_and_large_enough(self):
        path = Path(settings.BASE_DIR).parent / 'rag' / 'eval' / 'questions.yaml'
        if not path.exists():  # the test container mounts aria_project only
            self.skipTest('rag/eval/questions.yaml is not mounted')
        questions = rag_eval.parse_questions(path.read_text(encoding='utf-8'))
        self.assertGreaterEqual(len(questions), 60)
        categories = {q['category'] for q in questions}
        self.assertTrue({'exact', 'paraphrase', 'misspelled', 'vague', 'out_of_scope', 'role_scoped'} <= categories)


class ScoreTests(SimpleTestCase):
    def setUp(self):
        self.questions = [
            {'id': 'hit', 'question': 'q', 'category': 'exact', 'role': 'user', 'expect': 'answer',
             'docs': ['shared/a.md'], 'forbid': []},
            {'id': 'miss', 'question': 'q', 'category': 'exact', 'role': 'user', 'expect': 'answer',
             'docs': ['shared/z.md'], 'forbid': []},
            {'id': 'refused-ok', 'question': 'q', 'category': 'out_of_scope', 'role': 'user', 'expect': 'refuse',
             'docs': [], 'forbid': []},
            {'id': 'refused-wrong', 'question': 'q', 'category': 'exact', 'role': 'user', 'expect': 'answer',
             'docs': ['shared/a.md'], 'forbid': []},
        ]
        self.results = {
            # a.md is the 3rd distinct document (two chunks of b.md count once)
            'hit': Retrieval(sources=[chunk('shared/b.md', .9), chunk('shared/b.md', .8), chunk('shared/c.md', .7),
                                      chunk('shared/a.md', .6)]),
            'miss': Retrieval(sources=[chunk('shared/a.md', .9)]),
            'refused-ok': Retrieval(sources=[], candidates=[chunk('shared/a.md', .2)]),
            'refused-wrong': Retrieval(sources=[], suggestions=[{'title': 'A', 'path': DOCS + 'shared/a.md'}]),
        }

    def test_metrics(self):
        rows = [rag_eval.score_question(q, self.results[q['id']]) for q in self.questions]
        summary = rag_eval.summarise(rows)
        self.assertEqual(summary['hit_at_3'], (1, 3))
        self.assertEqual(summary['refusal_accuracy'], (1, 1))
        self.assertEqual(summary['false_refusals'], (1, 3))
        self.assertEqual(summary['decision_accuracy'], (3, 4))
        self.assertEqual(summary['recovered_by_suggestion'], 1)
        self.assertEqual(summary['scope_leaks'], 0)

    def test_scope_leak_is_counted(self):
        q = {'id': 'leak', 'question': 'q', 'category': 'role_scoped', 'role': 'user', 'expect': 'any',
             'docs': [], 'forbid': ['support/']}
        row = rag_eval.score_question(q, Retrieval(sources=[chunk('support/x.md', .9)]))
        self.assertEqual(rag_eval.summarise([row])['scope_leaks'], 1)

    def test_threshold_sweep_uses_candidate_scores(self):
        q = self.questions[0]
        result = Retrieval(sources=[], candidates=[chunk('shared/a.md', .5), chunk('shared/b.md', .3)])
        self.assertTrue(rag_eval.score_question(q, result, threshold=0.4)['hit'])
        self.assertTrue(rag_eval.score_question(q, result, threshold=0.6)['refused'])


class WithModelCitationTests(SimpleTestCase):
    """--with-model counts a citation only for a source the model was actually given
    (views.prompt_sources: the best 3), as at runtime."""

    def run_with_model(self, answer):
        from io import StringIO
        from unittest import mock

        from chatbot.management.commands.rag_eval import Command

        sources = [chunk(f'shared/doc-{i}.md', 0.9 - i / 10, title=f'Doc {i}') for i in range(5)]
        provider = mock.Mock()
        provider.stream.return_value = iter([answer])
        command = Command(stdout=StringIO())
        with mock.patch('chatbot.providers.get_chat_provider', return_value=provider):
            command._with_model([{'id': 'q1', 'question': 'Q?'}], {'q1': Retrieval(sources=sources)})
        return command.stdout.getvalue()

    def test_citing_a_prompt_source_counts(self):
        self.assertIn('answers citing a retrieved source: 1/1', self.run_with_model('Yes [Doc 2].'))

    def test_citing_a_source_the_model_never_saw_does_not_count(self):
        self.assertIn('answers citing a retrieved source: 0/1', self.run_with_model('Yes [Doc 4].'))
