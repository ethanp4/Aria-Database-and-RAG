"""Ask Aria retrieval: role-scoped hybrid search over the indexed policy documents.

1. Normalise the question (query.py): lowercase, synonyms, spelling against the documents.
2. Candidates: nearest chunks by pgvector cosine (for the question as typed and, when it
   differs, as normalised) plus the best Postgres full-text matches (GIN index on
   search_vector), all inside the folders the role may read.
3. Score each candidate: cosine + LEXICAL_WEIGHT x lexical, where lexical (0..1) is the
   IDF-weighted share of the question's search terms the chunk matches in Postgres full-text
   (stemmed `@@`; a match in the title or heading counts TITLE_BOOST times). ts_rank has no
   IDF, so on its own a common word ("equipment") outranks the decisive one ("warranty").
   Re-rank and keep at most MAX_CHUNKS_PER_DOCUMENT per document.
4. Gate (invariant 6): sources are the chunks scoring at least ARIA_RAG_MIN_SIMILARITY. None ->
   the view refuses without calling the model. Documents whose best score is at least
   ARIA_RAG_SUGGEST_FLOOR become "Did you mean" titles; their text is never used to answer.
"""
import json
import threading
from dataclasses import dataclass, field

from django.conf import settings
from django.db import connection

from accounts.models import ROLE_ADMIN, ROLE_STAFF

from .providers import EMBEDDING_DIMENSIONS, ProviderUnavailable, get_embedder
from .query import Vocabulary, normalise, plain

CANDIDATES_PER_BRANCH = 20
# lexical is 0..1, so full-text matching adds at most this much to the cosine similarity
LEXICAL_WEIGHT = 0.3
TITLE_BOOST = 1.5
MAX_CHUNKS_PER_DOCUMENT = 2
MAX_SUGGESTIONS = 3
SUGGESTION_QUESTION = 'Tell me about {title}'


@dataclass
class Retrieval:
    """What retrieval found for one question.

    sources: chunks that passed the threshold, best first (empty means refuse).
    candidates: every scored chunk before the threshold, best first (for the eval).
    suggestions: [{'title', 'path', 'question'}] offered with a refusal (never answer material).
    query: the normalised question used for full-text search.
    vocabulary: the role's document vocabulary (views.py uses it to spot off-topic words).
    """
    sources: list
    candidates: list = field(default_factory=list)
    suggestions: list = field(default_factory=list)
    query: str = ''
    vocabulary: Vocabulary = None  # of the documents this role may read (order-records gate)


def allowed_source_prefixes(account):
    """Document folders this account may retrieve from (role scoping is enforced here, server-side).

    account None is a guest: the same public folders as a customer, never support/.
    """
    prefixes = ['rag/documents/shared/', 'rag/documents/customer/']
    if account is not None and account.account_type in (ROLE_STAFF, ROLE_ADMIN):
        prefixes.append('rag/documents/support/')
    return prefixes


def _index_state():
    """(canonical embedding-model id, updated_at) recorded by the indexer, or None if unknown.

    Written by rag/ingest_documents.py into the one-row table rag_index_meta. to_regclass()
    returns NULL for a missing table instead of raising, so an unindexed database doesn't
    abort the request's transaction.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('rag_index_meta') IS NOT NULL")
        if not cursor.fetchone()[0]:
            return None
        cursor.execute('SELECT embed_model, dimensions, updated_at FROM rag_index_meta WHERE id = 1')
        row = cursor.fetchone()
    if row is None or row[1] != EMBEDDING_DIMENSIONS:
        return None
    return row[0], row[2]


def _require_same_embedding_space(embedder):
    """Fail closed unless the index and the active embedder share an embedding space.

    Searching vectors from a different model would return confident-looking nonsense, so a
    missing or mismatched record is a ProviderUnavailable (503), never a search. Returns the
    index's updated_at (the vocabulary cache key).
    """
    state = _index_state()
    indexed = state[0] if state else None
    if indexed != embedder.model_id:
        raise ProviderUnavailable(
            f're-index required: index embedding model {indexed or "unknown"!r} does not match '
            f'active embedder {embedder.model_id!r} ({embedder.name}); run rag/ingest_documents.py'
        )
    return state[1]


# --- vocabulary (spelling correction) ---------------------------------------------------------

_vocabularies = {}
_vocabulary_lock = threading.Lock()


def _vocabulary(prefixes, index_version):
    """Vocabulary of the documents this role may read, rebuilt when the index changes."""
    key = (index_version, tuple(prefixes))
    with _vocabulary_lock:
        cached = _vocabularies.get(key)
    if cached is not None:
        return cached
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('rag_document_chunks') IS NOT NULL")
        if cursor.fetchone()[0]:
            cursor.execute(
                "SELECT title || ' ' || heading || ' ' || content FROM rag_document_chunks "
                'WHERE source_path LIKE ANY(%s)', [[prefix + '%' for prefix in prefixes]])
            texts = [row[0] for row in cursor.fetchall()]
        else:
            texts = []
    vocabulary = Vocabulary.from_texts(texts)
    with _vocabulary_lock:
        # drop vocabularies of older index versions
        for stale in [k for k in _vocabularies if k[0] != index_version]:
            del _vocabularies[stale]
        _vocabularies[key] = vocabulary
    return vocabulary


# --- search -----------------------------------------------------------------------------------

def _embed_question(question, embedder):
    return embedder.embed([question])[0]


def _search_chunks(vectors, terms, prefixes, limit):
    """Hybrid candidates: nearest by each vector, plus full-text matches of any term.

    terms are lowercase [a-z0-9] words (query.Vocabulary.search_terms), so joining them with
    ' | ' or appending ':AB' is always valid tsquery syntax; user text is never parsed as
    tsquery operators. Each term's IDF weight is counted here, on stemmed matches inside the
    caller's folders, so "dive" also counts the chunks that say "diving". The count scans the
    scoped chunks once per term (a few hundred rows today); the GIN index serves the
    full-text candidate branch.
    """
    first, second = json.dumps(vectors[0]), json.dumps(vectors[-1])
    with connection.cursor() as cursor:
        cursor.execute("""
            WITH params AS (
                SELECT %(v1)s::vector AS v1, %(v2)s::vector AS v2, to_tsquery('english', %(tq)s) AS tq
            ),
            scoped AS (
                SELECT * FROM rag_document_chunks WHERE source_path LIKE ANY(%(prefixes)s)
            ),
            terms AS (
                SELECT q.q, to_tsquery('english', t.term || ':AB') AS q_title,
                       ln(((SELECT count(*) FROM scoped) + 1.0)
                          / ((SELECT count(*) FROM scoped s WHERE s.search_vector @@ q.q) + 1.0)) + 1 AS w
                FROM unnest(%(terms)s::text[]) AS t(term)
                CROSS JOIN LATERAL (SELECT to_tsquery('english', t.term) AS q) AS q
                WHERE numnode(q.q) > 0  -- Postgres stop words have no lexeme
            ),
            ids AS (
                (SELECT source_path, chunk_index FROM scoped, params
                 ORDER BY embedding <=> params.v1 LIMIT %(n)s)
                UNION
                (SELECT source_path, chunk_index FROM scoped, params
                 ORDER BY embedding <=> params.v2 LIMIT %(n)s)
                UNION
                (SELECT source_path, chunk_index FROM scoped, params
                 WHERE search_vector @@ params.tq
                 ORDER BY ts_rank(search_vector, params.tq) DESC LIMIT %(n)s)
            )
            SELECT c.source_path, c.title, c.heading, c.content,
                   GREATEST(1 - (c.embedding <=> p.v1), 1 - (c.embedding <=> p.v2)) AS similarity,
                   COALESCE(
                       (SELECT SUM(terms.w * CASE WHEN c.search_vector @@ terms.q_title THEN %(boost)s ELSE 1.0 END)
                        FROM terms WHERE c.search_vector @@ terms.q)
                       / NULLIF((SELECT %(boost)s * SUM(w) FROM terms), 0),
                       0) AS lexical
            FROM rag_document_chunks AS c
            JOIN ids USING (source_path, chunk_index)
            CROSS JOIN params AS p
        """, {
            'v1': first, 'v2': second, 'tq': ' | '.join(terms), 'terms': list(terms), 'boost': TITLE_BOOST,
            'prefixes': [prefix + '%' for prefix in prefixes], 'n': limit,
        })
        rows = cursor.fetchall()
    return [
        {
            'source_path': row[0],
            'title': row[1],
            'heading': row[2],
            'content': row[3],
            'similarity': float(row[4]),
            'lexical': float(row[5]),
        }
        for row in rows
    ]


def _rank(chunks):
    for chunk in chunks:
        chunk['score'] = chunk['similarity'] + LEXICAL_WEIGHT * chunk.get('lexical', 0.0)
    return sorted(chunks, key=lambda c: (-c['score'], c['source_path'], c['heading']))


def _sources(ranked, threshold, limit):
    sources, per_document = [], {}
    for chunk in ranked:
        if chunk['score'] < threshold:
            break
        count = per_document.get(chunk['source_path'], 0)
        if count < MAX_CHUNKS_PER_DOCUMENT:
            per_document[chunk['source_path']] = count + 1
            sources.append(chunk)
            if len(sources) == limit:
                break
    return sources


def _suggestions(ranked, floor):
    """Titles of the best near-miss documents (score >= floor). Called only when refusing."""
    suggestions, seen = [], set()
    for chunk in ranked:
        if chunk['score'] < floor or len(suggestions) == MAX_SUGGESTIONS:
            break
        if chunk['source_path'] not in seen:
            seen.add(chunk['source_path'])
            suggestions.append({
                'title': chunk['title'],
                'path': chunk['source_path'],
                'question': SUGGESTION_QUESTION.format(title=chunk['title']),
            })
    return suggestions


def retrieve(question, account):
    """Rank the chunks this account may see; empty sources means refuse (invariant 6)."""
    prefixes = allowed_source_prefixes(account)
    embedder = get_embedder()
    index_version = _require_same_embedding_space(embedder)  # before any embedding call
    vocabulary = _vocabulary(prefixes, index_version)
    query = normalise(question, vocabulary)
    vectors = [_embed_question(question, embedder)]
    if query != plain(question):
        vectors.append(_embed_question(query, embedder))
    terms = vocabulary.search_terms(query)
    chunks = _search_chunks(vectors, terms, prefixes, CANDIDATES_PER_BRANCH)
    # defence in depth: never pass on a chunk outside the caller's allowed folders
    ranked = _rank([chunk for chunk in chunks if chunk['source_path'].startswith(tuple(prefixes))])
    sources = _sources(ranked, settings.ARIA_RAG_MIN_SIMILARITY, settings.ARIA_RAG_TOP_K)
    suggestions = [] if sources else _suggestions(ranked, settings.ARIA_RAG_SUGGEST_FLOOR)
    return Retrieval(sources=sources, candidates=ranked, suggestions=suggestions, query=query,
                     vocabulary=vocabulary)
