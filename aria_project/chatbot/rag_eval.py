"""Retrieval eval for Ask Aria: load the fixed question set and score retrieval results.

Used by `manage.py rag_eval`. The metrics only need retrieval (no chat model):
- hit@3: an expected document is among the first 3 distinct documents of the sources, for
  questions that should be answered (a refusal is a miss).
- refusal accuracy: share of must-refuse questions that were refused (invariant 6).
- false refusals: answerable questions that were refused.
- decision accuracy: answer/refuse decisions that match `expect` (questions with expect=any skip).
- recovered by suggestion: false refusals whose "Did you mean" list names an expected document.
- scope leaks: sources from a folder the question's role must never see (must be 0).
"""
import re

DOCS_PREFIX = 'rag/documents/'
CATEGORIES = ('exact', 'paraphrase', 'misspelled', 'vague', 'out_of_scope', 'role_scoped')
EXPECTS = ('answer', 'refuse', 'any')
ROLES = ('user', 'staff')
_KEYS = ('id', 'question', 'category', 'role', 'expect', 'docs', 'forbid')
_LINE = re.compile(r'^(-\s+|\s{2})([a-z_]+):\s*(.*)$')


def _value(raw):
    raw = raw.strip()
    if raw.startswith('[') and raw.endswith(']'):
        return [item.strip() for item in raw[1:-1].split(',') if item.strip()]
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in '"\'':
        return raw[1:-1]
    return raw


def parse_questions(text):
    """Parse the question file: a list of flat mappings (scalars and [inline, lists]).

    A deliberately small YAML subset so the eval needs no YAML dependency. Raises ValueError
    with the line number on anything it doesn't understand, and validates every entry.
    """
    items = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        match = _LINE.match(line)
        if not match:
            raise ValueError(f'line {number}: expected "- key: value" or "  key: value"')
        start, key, raw = match.groups()
        if start.startswith('-'):
            items.append({})
        elif not items:
            raise ValueError(f'line {number}: field outside a list item')
        if key not in _KEYS:
            raise ValueError(f'line {number}: unknown field {key!r}')
        items[-1][key] = _value(raw)
    ids = [item.get('id') for item in items]
    duplicates = {i for i in ids if ids.count(i) > 1}
    if duplicates:
        raise ValueError(f'duplicate ids: {sorted(duplicates)}')
    return [_validated(item, i) for i, item in enumerate(items, 1)]


def _validated(item, position):
    where = f'question {position} ({item.get("id", "?")})'
    for key in ('id', 'question', 'category', 'expect'):
        if not isinstance(item.get(key), str) or not item[key]:
            raise ValueError(f'{where}: {key} is required')
    item.setdefault('role', 'user')
    item.setdefault('docs', [])
    item.setdefault('forbid', [])
    if item['category'] not in CATEGORIES:
        raise ValueError(f'{where}: category must be one of {CATEGORIES}')
    if item['expect'] not in EXPECTS:
        raise ValueError(f'{where}: expect must be one of {EXPECTS}')
    if item['role'] not in ROLES:
        raise ValueError(f'{where}: role must be one of {ROLES}')
    if not isinstance(item['docs'], list) or not isinstance(item['forbid'], list):
        raise ValueError(f'{where}: docs and forbid must be [lists]')
    if item['expect'] == 'answer' and not item['docs']:
        raise ValueError(f'{where}: expect answer needs docs')
    return item


def _documents(chunks):
    """Distinct document paths (relative to rag/documents/) in rank order."""
    seen = []
    for chunk in chunks:
        path = chunk['source_path'].removeprefix(DOCS_PREFIX)
        if path not in seen:
            seen.append(path)
    return seen


def score_question(question, result, threshold=None):
    """Score one retrieval result. With threshold, re-decide from result.candidates (sweeps)."""
    if threshold is None:
        sources = result.sources
    else:
        sources = [c for c in result.candidates if c.get('score', c['similarity']) >= threshold]
    documents = _documents(sources)
    refused = not documents
    expected = set(question['docs'])
    suggested = {s['path'].removeprefix(DOCS_PREFIX) for s in result.suggestions if s.get('path')}
    return {
        'id': question['id'],
        'category': question['category'],
        'expect': question['expect'],
        'docs': question['docs'],
        'refused': refused,
        'top3': documents[:3],
        'best': max((c.get('score', c['similarity']) for c in result.candidates or sources), default=None),
        'hit': question['expect'] == 'answer' and bool(expected & set(documents[:3])),
        'recovered': question['expect'] == 'answer' and refused and bool(expected & suggested),
        'suggestions': [s['title'] for s in result.suggestions],
        'leak': any(d.startswith(tuple(question['forbid'])) for d in documents) if question['forbid'] else False,
    }


def summarise(rows, available_docs=None):
    """Totals as (count, out_of) pairs. available_docs limits a second hit@3 to answerable questions."""
    answer = [r for r in rows if r['expect'] == 'answer']
    refuse = [r for r in rows if r['expect'] == 'refuse']
    decided = answer + refuse
    summary = {
        'questions': len(rows),
        'hit_at_3': (sum(r['hit'] for r in answer), len(answer)),
        'refusal_accuracy': (sum(r['refused'] for r in refuse), len(refuse)),
        'false_refusals': (sum(r['refused'] for r in answer), len(answer)),
        'decision_accuracy': (sum(r['refused'] for r in refuse) + sum(not r['refused'] for r in answer),
                              len(decided)),
        'recovered_by_suggestion': sum(r['recovered'] for r in answer),
        'scope_leaks': sum(r['leak'] for r in rows),
        'by_category': {},
    }
    for category in CATEGORIES:
        subset = [r for r in answer if r['category'] == category]
        if subset:
            summary['by_category'][category] = (sum(r['hit'] for r in subset), len(subset))
    if available_docs is not None:
        answerable = [r for r in answer if set(r['docs']) & set(available_docs)]
        summary['hit_at_3_answerable'] = (sum(r['hit'] for r in answerable), len(answerable))
    return summary


def percent(pair):
    count, total = pair
    return f'{count}/{total} ({100 * count / total:.1f}%)' if total else f'{count}/0'
