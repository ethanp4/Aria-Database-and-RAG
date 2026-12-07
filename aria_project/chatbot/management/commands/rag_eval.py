"""Before/after check for Ask Aria retrieval on the fixed question set (rag/eval/questions.yaml).

    python manage.py rag_eval                 # retrieval only: hit@3, refusal accuracy (no chat model)
    python manage.py rag_eval --sweep         # same, plus metrics at other thresholds (calibration)
    python manage.py rag_eval --with-model    # also generate answers and check they cite a source

Needs the indexed database (rag/ingest_documents.py) and the configured embedder. Read-only:
it never writes to the database and never calls the chat model unless --with-model is given.
"""
import re
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection

from accounts.models import ROLE_CUSTOMER, ROLE_STAFF, Account
from chatbot import rag_eval, retrieval, views
from chatbot.providers import ProviderUnavailable

DEFAULT_QUESTIONS = Path(settings.BASE_DIR).parent / 'rag' / 'eval' / 'questions.yaml'
SWEEP = [round(0.25 + 0.025 * i, 3) for i in range(13)]  # 0.25 .. 0.55


class Command(BaseCommand):
    help = 'Score Ask Aria retrieval on the fixed question set (hit@3, refusal accuracy).'

    def add_arguments(self, parser):
        parser.add_argument('--questions', default=str(DEFAULT_QUESTIONS), help='path to questions.yaml')
        parser.add_argument('--category', help='only this category')
        parser.add_argument('--sweep', action='store_true', help='also score other similarity thresholds')
        parser.add_argument('--with-model', action='store_true', help='generate answers with the chat model')
        parser.add_argument('--verbose', action='store_true', help='one line per question')

    def handle(self, *args, **options):
        path = Path(options['questions'])
        if not path.exists():
            raise CommandError(f'{path} not found (mount the repo rag/ folder or pass --questions)')
        try:
            questions = rag_eval.parse_questions(path.read_text(encoding='utf-8'))
        except ValueError as exc:
            raise CommandError(f'{path}: {exc}')
        if options['category']:
            questions = [q for q in questions if q['category'] == options['category']]

        accounts = {'user': Account(account_type=ROLE_CUSTOMER), 'staff': Account(account_type=ROLE_STAFF)}
        results = {}
        try:
            for q in questions:
                results[q['id']] = retrieval.retrieve(q['question'], accounts[q['role']])
            available = self._indexed_documents()
            suggestion_check = self._check_suggestion_questions(accounts['staff'])
        except (ProviderUnavailable, DatabaseError) as exc:
            raise CommandError(f'retrieval failed: {exc}')

        rows = [rag_eval.score_question(q, results[q['id']]) for q in questions]
        if options['verbose']:
            for q, row in zip(questions, rows, strict=True):
                self._print_row(q, row, results[q['id']])
        self._print_summary(f'threshold {settings.ARIA_RAG_MIN_SIMILARITY}', rag_eval.summarise(rows, available))
        self.stdout.write(f'"Did you mean" questions that answer from their own document: '
                          f'{rag_eval.percent(suggestion_check)}')

        if options['sweep']:
            self.stdout.write('\nthreshold  hit@3          refused(oos)   false refusals  decisions')
            for threshold in SWEEP:
                s = rag_eval.summarise([rag_eval.score_question(q, results[q['id']], threshold) for q in questions])
                self.stdout.write(f'{threshold:<9}  {rag_eval.percent(s["hit_at_3"]):<14} '
                                  f'{rag_eval.percent(s["refusal_accuracy"]):<14} '
                                  f'{rag_eval.percent(s["false_refusals"]):<15} {rag_eval.percent(s["decision_accuracy"])}')

        if options['with_model']:
            self._with_model(questions, results)

    def _indexed_documents(self):
        with connection.cursor() as cursor:
            cursor.execute('SELECT DISTINCT source_path FROM rag_document_chunks')
            return {row[0].removeprefix(rag_eval.DOCS_PREFIX) for row in cursor.fetchall()}

    def _check_suggestion_questions(self, account):
        """A "Did you mean" button re-asks SUGGESTION_QUESTION: it must pass and hit its own document."""
        with connection.cursor() as cursor:
            cursor.execute('SELECT DISTINCT source_path, title FROM rag_document_chunks')
            documents = cursor.fetchall()
        ok = 0
        for path, title in documents:
            result = retrieval.retrieve(retrieval.SUGGESTION_QUESTION.format(title=title), account)
            if path in [source['source_path'] for source in result.sources][:3]:
                ok += 1
            else:
                self.stdout.write(f'  suggestion question misses its document: {title!r}')
        return ok, len(documents)

    def _print_row(self, q, row, result):
        if row['expect'] == 'refuse':
            mark = 'ok  ' if row['refused'] else 'FAIL'
        elif row['expect'] == 'answer':
            mark = 'hit ' if row['hit'] else ('sugg' if row['recovered'] else 'MISS')
        else:
            mark = 'LEAK' if row['leak'] else 'ok  '
        best = f'{row["best"]:.3f}' if row['best'] is not None else '  -  '
        extra = f' | did you mean: {row["suggestions"]}' if row['suggestions'] else ''
        query = f' -> "{result.query}"' if result.query and result.query != q['question'] else ''
        self.stdout.write(f'{mark} {q["id"]:<9} best={best} top3={row["top3"]}{extra}\n'
                          f'     "{q["question"]}"{query}')

    def _print_summary(self, label, s):
        self.stdout.write(f'\n== {label} · {s["questions"]} questions ==')
        self.stdout.write(f'hit@3 (answerable questions):   {rag_eval.percent(s["hit_at_3"])}')
        if 'hit_at_3_answerable' in s:
            self.stdout.write(f'hit@3 (expected doc indexed):   {rag_eval.percent(s["hit_at_3_answerable"])}')
        self.stdout.write(f'refusal accuracy (must refuse): {rag_eval.percent(s["refusal_accuracy"])}')
        self.stdout.write(f'false refusals:                 {rag_eval.percent(s["false_refusals"])}')
        self.stdout.write(f'decision accuracy:              {rag_eval.percent(s["decision_accuracy"])}')
        self.stdout.write(f'false refusals with a matching "Did you mean": {s["recovered_by_suggestion"]}')
        self.stdout.write(f'scope leaks (must be 0):        {s["scope_leaks"]}')
        for category, pair in s['by_category'].items():
            self.stdout.write(f'  hit@3 {category:<12} {rag_eval.percent(pair)}')

    def _with_model(self, questions, results):
        """Answer the questions that passed retrieval; check each answer cites a source title."""
        from chatbot.providers import get_chat_provider
        provider = get_chat_provider()
        answered = cited = words = 0
        self.stdout.write('\n== answers (chat model) ==')
        for q in questions:
            result = results[q['id']]
            if not result.sources:
                continue
            system = views.build_system_prompt(result.sources)
            try:
                text = ''.join(provider.stream(system, [{'role': 'user', 'content': q['question']}],
                                               settings.ARIA_LLM_MAX_TOKENS))
            except ProviderUnavailable as exc:
                raise CommandError(f'chat model failed: {exc}')
            # only a source the model was given counts (the same top sources as at runtime)
            titles = {s['title'] for s in views.prompt_sources(result.sources)}
            has_citation = any(title in re.findall(r'\[([^\]]+)\]', text) for title in titles)
            answered += 1
            cited += has_citation
            words += len(text.split())
            self.stdout.write(f'{"cited" if has_citation else "NO CITE"} {q["id"]}: {" ".join(text.split())[:300]}')
        self.stdout.write(f'answers citing a retrieved source: {rag_eval.percent((cited, answered))}')
        if answered:
            self.stdout.write(f'mean answer length: {words / answered:.0f} words')
