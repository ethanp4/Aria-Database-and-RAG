# Aria Django image: production runs gunicorn (CMD below); docker compose overrides the command
# with runserver for development. Deployment guide: docs/deploy.md
FROM python:3.13

# Prevents Python from writing pyc files to disk
ENV PYTHONDONTWRITEBYTECODE=1
# Prevents Python from buffering stdout and stderr
ENV PYTHONUNBUFFERED=1

WORKDIR /app

RUN pip install --upgrade pip

# dependencies first so code changes don't reinstall them (requirements.txt is UTF-16; pip reads the BOM)
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

# debugger for VS Code, only installed by docker-compose.debug.yml (DEBUG_TOOLS=true)
ARG DEBUG_TOOLS=false
RUN if [ "$DEBUG_TOOLS" = "true" ]; then pip install --no-cache-dir debugpy==1.8.20; fi

# run as an unprivileged user; fastembed keeps its downloaded model here (mount persistent
# storage on this path, or bake the model in with PRELOAD_EMBED_MODEL=true below)
RUN useradd --create-home --uid 1000 aria \
    && mkdir -p /var/cache/aria/fastembed \
    && chown -R aria /var/cache/aria
ENV ARIA_FASTEMBED_CACHE_DIR=/var/cache/aria/fastembed

COPY ./aria_project/ /app/
# policy documents + indexer, so the release step can run `python /rag/ingest_documents.py`
COPY rag/ingest_documents.py /rag/ingest_documents.py
COPY rag/documents /rag/documents

# Build-time only values: collectstatic and warm_models import the settings but never touch a
# database, mail server or payment gateway. None of these values reach the running container.
ARG PRELOAD_EMBED_MODEL=false
RUN export DJANGO_DEBUG=false DJANGO_SECRET_KEY=build-only-not-secret ARIA_ALLOW_FAKE_GATEWAY=true \
        DATABASE_URL=postgresql://build@localhost/build \
    && python manage.py collectstatic --noinput \
    && if [ "$PRELOAD_EMBED_MODEL" = "true" ]; then \
         ARIA_EMBED_PROVIDER=fastembed python manage.py warm_models --strict \
         && chown -R aria /var/cache/aria; \
       fi

USER aria
EXPOSE 8000

# warm_models: load/download the embedding model before taking traffic (warns, never blocks).
# exec: gunicorn replaces the shell, so it receives the platform's SIGTERM and shuts down gracefully.
CMD ["sh", "-c", "python manage.py warm_models && exec gunicorn aria.wsgi:application -c gunicorn.conf.py"]
