"""Index the Markdown policy documents in rag/documents into rag_document_chunks (rag/README.md).

Safety (security review L9): only files that really live under rag/documents are read (a link
pointing elsewhere stops the run); a local database needs DB_PASSWORD (no built-in default);
a DATABASE_URL for a non-local host always uses TLS (sslmode=require unless the URL asks for
verify-ca / verify-full); an unknown ARIA_EMBED_PROVIDER or a wrong embedding count/size stops
the run before anything is written.
"""
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

import psycopg2
from dotenv import load_dotenv


DOCUMENTS_DIR = Path(__file__).parent / "documents"
PROJECT_ROOT = Path(__file__).parent.parent
EMBEDDING_MODEL = "all-minilm:l6-v2"
# fastembed's copy of the same model. Its vectors match Ollama's (see rag/README.md), so an
# index built with either provider can be searched with the other.
FASTEMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
# Canonical embedding-space id written to rag_index_meta. Both providers map to the same id
# because their vectors match (cosine >= 0.999997). Must agree with CANONICAL_EMBED_MODELS in
# aria_project/chatbot/providers.py: the chatbot refuses to search an index whose id differs.
CANONICAL_EMBED_MODEL = {"ollama": "all-MiniLM-L6-v2", "fastembed": "all-MiniLM-L6-v2"}
EMBEDDING_DIMENSIONS = 384
MAX_CHUNK_WORDS = 150
LOCAL_DB_HOSTS = {"localhost", "127.0.0.1", "::1"}
STRONG_SSLMODES = {"require", "verify-ca", "verify-full"}
# Keep in step with rag/README.md "Index tables (DDL)" and aria_project/chatbot/migrations/0001.
SEARCH_VECTOR_DDL = """
  ALTER TABLE rag_document_chunks ADD COLUMN IF NOT EXISTS search_vector TSVECTOR
    GENERATED ALWAYS AS (
      setweight(to_tsvector('english', title), 'A') ||
      setweight(to_tsvector('english', heading), 'B') ||
      setweight(to_tsvector('english', content), 'C')
    ) STORED
"""
SEARCH_INDEX_DDL = """
  CREATE INDEX IF NOT EXISTS idx_rag_chunks_search ON rag_document_chunks USING GIN (search_vector)
"""


def split_document(text):
  sections = []
  current_heading = ""
  current_lines = []

  for line in text.splitlines():
    heading_match = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
    if heading_match:
      if current_lines:
        sections.append((current_heading, "\n".join(current_lines).strip()))
      current_heading = heading_match.group(2).strip()
      current_lines = []
    else:
      current_lines.append(line)

  if current_lines:
    sections.append((current_heading, "\n".join(current_lines).strip()))

  chunks = []
  chunk_headings = []
  chunk_parts = []
  chunk_word_count = 0

  for heading, section_text in sections:
    paragraphs = [paragraph.strip() for paragraph in re.split(r"\n\s*\n", section_text) if paragraph.strip()]
    for paragraph in paragraphs:
      words = paragraph.split()
      paragraph_parts = [
        " ".join(words[start:start + MAX_CHUNK_WORDS])
        for start in range(0, len(words), MAX_CHUNK_WORDS)
      ]

      for paragraph_part in paragraph_parts:
        part_word_count = len(paragraph_part.split())
        if chunk_parts and chunk_word_count + part_word_count > MAX_CHUNK_WORDS:
          chunks.append((" / ".join(chunk_headings), "\n\n".join(chunk_parts)))
          chunk_headings = []
          chunk_parts = []
          chunk_word_count = 0

        if heading and heading not in chunk_headings:
          chunk_headings.append(heading)
          chunk_parts.append(f"## {heading}\n{paragraph_part}")
        else:
          chunk_parts.append(paragraph_part)
        chunk_word_count += part_word_count

  if chunk_parts:
    chunks.append((" / ".join(chunk_headings), "\n\n".join(chunk_parts)))

  return chunks


def embed_with_ollama(texts, ollama_base_url):
  embedding_request = Request(
    f"{ollama_base_url}/api/embed",
    data=json.dumps({
      "model": EMBEDDING_MODEL,
      "input": texts,
    }).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
  )
  with urlopen(embedding_request, timeout=120) as response:
    return json.loads(response.read().decode("utf-8"))["embeddings"]


def embed_with_fastembed(texts):
  # imported here so the Ollama path works without fastembed installed
  from fastembed import TextEmbedding
  model = TextEmbedding(model_name=FASTEMBED_MODEL, cache_dir=os.getenv("ARIA_FASTEMBED_CACHE_DIR") or None)
  return [[float(x) for x in vector] for vector in model.embed(texts)]


def document_paths(documents_dir=DOCUMENTS_DIR):
  """Every Markdown file under documents_dir, refusing any whose real location is elsewhere
  (a symlinked file or folder pointing outside would otherwise be indexed and served)."""
  root = Path(documents_dir).resolve()
  paths = sorted(Path(documents_dir).rglob("*.md"))
  for path in paths:
    real = path.resolve()
    if not real.is_file() or not real.is_relative_to(root):
      raise SystemExit(f"Refusing {path}: it resolves outside {root}")
  return paths


def connection_args(env=os.environ):
  """(dsn, keyword arguments) for psycopg2.connect.

  DATABASE_URL (production, Neon): TLS is required unless the host is local; a URL asking for
  verify-ca / verify-full keeps it. Otherwise DB_* variables, and DB_PASSWORD must be set."""
  database_url = env.get("DATABASE_URL", "")
  if database_url:
    parts = urlsplit(database_url)
    sslmode = (parse_qs(parts.query).get("sslmode") or [""])[-1]
    if (parts.hostname or "") in LOCAL_DB_HOSTS or sslmode in STRONG_SSLMODES - {"require"}:
      return database_url, {}
    return database_url, {"sslmode": "require"}
  password = env.get("DB_PASSWORD", "")
  if not password:
    raise SystemExit("Set DB_PASSWORD (or DATABASE_URL): the indexer has no default database password")
  return None, {
    "dbname": env.get("DB_NAME", "aria"),
    "user": env.get("DB_USER", "aria"),
    "password": password,
    "host": env.get("DB_HOST", "localhost"),
    "port": env.get("DB_PORT", "5433"),
  }


def main():
  load_dotenv(PROJECT_ROOT / ".env")
  ollama_base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
  documents = document_paths()
  # fail on configuration before any (slow) embedding work
  dsn, connect_kwargs = connection_args()
  if not documents:
    raise SystemExit(f"No Markdown documents found in {DOCUMENTS_DIR}")

  rows = []
  chunk_counts = {}
  for document_path in documents:
    source_path = document_path.relative_to(PROJECT_ROOT).as_posix()
    text = document_path.read_text(encoding="utf-8")
    title_match = re.search(r"(?m)^#\s+(.+?)\s*#*\s*$", text)
    title = title_match.group(1).strip() if title_match else document_path.stem.replace("-", " ").title()
    document_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    for chunk_index, (heading, content) in enumerate(split_document(text)):
      if content:
        rows.append((source_path, chunk_index, title, heading, content, document_hash))
        chunk_counts[source_path] = chunk_index + 1

  if not rows:
    raise SystemExit("The Markdown files contain no indexable text")

  texts = [f"{row[2]}\n{row[3]}\n{row[4]}" for row in rows]
  embed_provider = os.getenv("ARIA_EMBED_PROVIDER", "ollama")
  if embed_provider == "fastembed":
    embeddings = embed_with_fastembed(texts)
  elif embed_provider == "ollama":
    embeddings = embed_with_ollama(texts, ollama_base_url)
  else:
    raise SystemExit(f"Unknown ARIA_EMBED_PROVIDER {embed_provider!r} (use ollama or fastembed)")
  if len(embeddings) != len(rows):
    raise ValueError(f"Expected {len(rows)} embeddings, got {len(embeddings)}")
  if any(len(embedding) != EMBEDDING_DIMENSIONS for embedding in embeddings):
    raise ValueError(f"Expected {EMBEDDING_DIMENSIONS}-dimensional embeddings")

  # production (Neon): use the DIRECT host, not -pooler (long transaction, see docs/deploy.md)
  connection = psycopg2.connect(dsn, **connect_kwargs) if dsn else psycopg2.connect(**connect_kwargs)
  try:
    with connection:
      with connection.cursor() as cursor:
        cursor.execute("CREATE EXTENSION IF NOT EXISTS vector")
        cursor.execute("""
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
        """)
        # full-text side of hybrid search (chatbot/retrieval.py). Generated, so the indexer
        # never writes it; ADD ... IF NOT EXISTS upgrades a table created before it existed.
        cursor.execute(SEARCH_VECTOR_DDL)
        cursor.execute(SEARCH_INDEX_DDL)
        # one row: which embedding space every vector in rag_document_chunks belongs to
        cursor.execute("""
          CREATE TABLE IF NOT EXISTS rag_index_meta (
            id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            embed_model TEXT NOT NULL,
            dimensions INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
          )
        """)

        current_paths = sorted({row[0] for row in rows})
        cursor.execute(
          "DELETE FROM rag_document_chunks WHERE source_path LIKE 'rag/documents/%%' AND source_path <> ALL(%s)",
          (current_paths,),
        )
        for source_path, chunk_count in chunk_counts.items():
          cursor.execute(
            "DELETE FROM rag_document_chunks WHERE source_path = %s AND chunk_index >= %s",
            (source_path, chunk_count),
          )

        for row, embedding in zip(rows, embeddings, strict=True):
          source_path, chunk_index, title, heading, content, document_hash = row
          cursor.execute("""
            INSERT INTO rag_document_chunks
              (source_path, chunk_index, title, heading, content, document_hash, embedding, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s::vector, now())
            ON CONFLICT (source_path, chunk_index) DO UPDATE SET
              title = EXCLUDED.title,
              heading = EXCLUDED.heading,
              content = EXCLUDED.content,
              document_hash = EXCLUDED.document_hash,
              embedding = EXCLUDED.embedding,
              updated_at = now()
          """, (
            source_path,
            chunk_index,
            title,
            heading,
            content,
            document_hash,
            json.dumps(embedding),
          ))
        # same transaction as the vectors, so the record can never describe a half-written index
        cursor.execute("""
          INSERT INTO rag_index_meta (id, embed_model, dimensions, updated_at)
          VALUES (1, %s, %s, now())
          ON CONFLICT (id) DO UPDATE SET
            embed_model = EXCLUDED.embed_model,
            dimensions = EXCLUDED.dimensions,
            updated_at = now()
        """, (CANONICAL_EMBED_MODEL[embed_provider], EMBEDDING_DIMENSIONS))
  finally:
    connection.close()

  print(f"Indexed {len(rows)} chunks from {len(documents)} documents into rag_document_chunks ({embed_provider})")


if __name__ == "__main__":
  main()
