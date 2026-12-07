# CI/CD

Two GitHub Actions workflows live in `.github/workflows/`:

| File | Runs on | Status |
|---|---|---|
| `ci.yml` | every push and every pull request, any branch | active |
| `cd-azure.yml` | manual only (`workflow_dispatch`) | **stub, not active**: fails on purpose until Azure is set up |

## CI jobs (`ci.yml`)

The four jobs run in parallel. A newer push to the same branch or PR cancels the older run.

### lint
`ruff check .` from the repo root, using `ruff.toml`. The ruleset is deliberately small
(E4/E7/E9, F, B, DJ): real bugs and dead code, not formatting. Migrations and
`advanceddb_project/` are excluded. Findings show up as annotations on the PR diff.

### test
- Python 3.13 with a `postgres:18` service container (database `aria_ci`, user `aria`).
  The test runner creates and drops `test_aria_ci` itself.
- `python manage.py check`: Django system checks.
- `python manage.py makemigrations --check --dry-run`: fails if a model change has no
  migration. Migrations are the only way the schema changes (see CLAUDE.md), so a missing one
  is a build failure.
- `coverage run ... manage.py test --noinput` with branch coverage, measuring app code only
  (migrations, test modules (`tests.py`, `tests/`, and the `test_*.py` files in `analytics/`, `core/`,
  `products/`, `refunds/`) and `manage.py` are omitted). `payments/test_cards.py` is production code (the
  test-card list used by the cart) and is measured.
- The coverage report is printed in the log and uploaded as the `coverage-report` artifact
  (HTML + `coverage.xml`, kept 14 days), even when tests fail.
- No coverage threshold is enforced yet (currently about 95%). See open decisions.

`requirements.txt` is UTF-16 with a byte-order mark. pip detects the BOM and decodes it, so CI
installs it directly with no conversion (checked with pip 26 on Python 3.13; the Dockerfile
relies on the same behaviour). Keep the BOM if you edit the file.

### security
| Check | Fails the build? | Why |
|---|---|---|
| `pip-audit -r requirements.txt --strict` | **yes** | A known CVE in a pinned runtime package has a clear fix (bump the pin). `--strict` also fails if a package can't be audited, so nothing is skipped silently. |
| `bandit` full report (`--exit-zero`) | no | Every finding, including low severity, is visible in the log. The accepted low-severity hits are listed below. |
| `bandit -ll -ii` (medium+ severity **and** medium+ confidence) | **yes** | Medium/high findings in a payments app are worth stopping for; low ones are mostly noise and would train people to ignore red builds. |

Bandit scans `aria_project/` and skips test modules (`tests/`, `tests.py`, and the `test_*.py` files in `analytics/`, `core/`, `products/`,
`refunds/`) and migrations. The exclude deliberately does not use a bare `*/test_*.py`, which would also skip
`payments/test_cards.py`: that is production code (imported by `cart/forms.py` and `cart/views.py`) and is
scanned. A new `test_*.py` in another app is therefore scanned until added to the exclude. If a
medium+ finding is a genuine false positive, silence that one line with `# nosec BXXX` and a reason
(on the line above, so bandit does not read the reason as test ids), not by loosening the threshold.

Accepted findings (verification sweep, 2026-12-07; pip-audit 2.9.0 found no known vulnerabilities in
the pinned requirements nor in the 53 packages actually installed in the app image):

| Finding | Where | Why accepted |
|---|---|---|
| B608 SQL string building (medium, silenced) | `analytics/queries.py` `customers()`, `analytics/rollups.py` `_insert_customers()`, `seed_business` `_reset()` | The interpolated parts are Django-compiled querysets (values stay bound parameters) or a model's own quoted table name; no request input reaches them. |
| B105 hardcoded password (low) | `payments/gateway.py` `tok_decline`, `tok_timeout_authorize` | FakeGateway test-card tokens, not secrets. |
| B105 hardcoded password (low) | `aria/settings.py` development `SECRET_KEY` | Used only with `DJANGO_DEBUG=true` and local-only `ALLOWED_HOSTS`; production refuses to start without `DJANGO_SECRET_KEY`. |
| B105 hardcoded password (low) | `core/health.py` `TOKEN_HEADER` | The name of the request header, not a token. |
| B311 `random` (low) | `core/seed/generate.py` | Seeded, reproducible synthetic data, not security use. |

Test files used to be scanned when named `test_*.py` (the old exclude only matched `tests/` and
`tests.py`): a `'0.0.0.0'` host string in `core/test_deploy_settings.py` (B104) and the three B608
lines above made the blocking step fail before this sweep.

pip-audit needs network access to the PyPI/OSV vulnerability databases; a rare outage there
can fail the job. Re-run it rather than disabling it.

### docker
Builds the repo-root `Dockerfile` with Buildx (layer cache in GitHub Actions cache). Nothing
is pushed. It catches a broken Dockerfile or a dependency that won't install in the image.

## Running the same checks locally

Django 6.1 needs Python >= 3.12. If your host Python is older, use the commands below in
Git Bash from the repo root; they run in the `python:3.13` image and talk to a Postgres on the
host. Adjust `DB_PORT` / `DB_NAME` / credentials to your local database (the user needs
permission to create the `test_<DB_NAME>` database).

```bash
# all CI checks in one throwaway container (repo root, Git Bash)
MSYS_NO_PATHCONV=1 docker run --rm -v "$(pwd -W):/repo" -w /repo \
  -e DB_HOST=host.docker.internal -e DB_PORT=5433 -e DB_NAME=aria -e DB_USER=aria -e DB_PASSWORD=pass \
  -e COVERAGE_FILE=/tmp/.coverage \
  python:3.13 sh -c '
    pip install -q --root-user-action=ignore -r requirements.txt -r requirements-dev.txt &&
    ruff check . &&
    pip-audit -r requirements.txt --strict &&
    bandit -r aria_project -x "*/tests/*,*/migrations/*,*/tests.py,*/analytics/test_*.py,*/core/test_*.py,*/products/test_*.py,*/refunds/test_*.py" -ll -ii -q &&
    cd aria_project &&
    python manage.py check &&
    python manage.py makemigrations --check --dry-run &&
    coverage run --branch --source=. --omit="*/migrations/*,*/tests/*,*/tests.py,*/analytics/test_*.py,*/core/test_*.py,*/products/test_*.py,*/refunds/test_*.py,manage.py" manage.py test --noinput &&
    coverage report --skip-covered'
```

Just the tests, in the app image (as in CLAUDE.md):

```bash
MSYS_NO_PATHCONV=1 docker run --rm -v "$(pwd -W)/aria_project:/app" -e DB_HOST=host.docker.internal django python manage.py test
```

With Python >= 3.12 installed locally (`pip install -r requirements.txt -r requirements-dev.txt`):
run `ruff check .`, `pip-audit -r requirements.txt` and the bandit command from the repo root,
and the `manage.py` / `coverage` commands from `aria_project/`.

Docker build check: `docker build -t aria:ci .` from the repo root.

Workflow files themselves: `docker run --rm -v "$(pwd -W):/repo" -w /repo rhysd/actionlint:latest`
(prefix with `MSYS_NO_PATHCONV=1` in Git Bash).

## Dev dependencies (`requirements-dev.txt`)

Never installed in the production image; the Dockerfile only installs `requirements.txt`.
All are pinned so CI results don't change under us.

| Package | Why |
|---|---|
| `ruff` | Linter (the `lint` job). One fast tool instead of flake8 + plugins; config in `ruff.toml`. |
| `coverage` | Measures which code the Django test suite exercises; produces the CI coverage artifact. Works with Django's own test runner, so no pytest needed. |
| `pip-audit` | Checks pinned runtime dependencies against known vulnerability databases (PyPA/OSV). |
| `bandit` | Static security scan of our own Python code (hardcoded secrets, unsafe calls, etc.). |

Not here on purpose: `locust` (load testing, `loadtest/requirements.txt`). CI installs this file in
every job and Locust brings about 15 packages no job uses; load tests run from a host virtualenv
(`loadtest/README.md`).

## Environment variables production must set

The full list, with secrets and defaults, is in `docs/deploy.md` section 3. In short:
`DJANGO_SECRET_KEY`, `DATABASE_URL` (Neon pooled), `ANTHROPIC_API_KEY`, `DJANGO_ALLOWED_HOSTS`,
`DJANGO_CSRF_TRUSTED_ORIGINS`, `ARIA_TRUSTED_PROXY_HOPS`, `ARIA_LLM_PROVIDER=claude`,
`ARIA_EMBED_PROVIDER=fastembed`, and SMTP settings. `DJANGO_DEBUG` defaults to False; compose,
`.env.example` and the CI test job set it to `true`, together with `ARIA_ALLOW_FAKE_GATEWAY=true`
(the app refuses to start with the FakeGateway otherwise).

The test job also runs `manage.py check --deploy --fail-level WARNING` with production-like values,
so a settings change that weakens HTTPS, cookies or headers fails CI. The test database service is
`pgvector/pgvector:pg18-trixie` (same as compose), so the RAG migration and pgvector search tests run.

## CD (Azure): not active

`cd-azure.yml` is a manual-only stub. Its first step fails with "Azure CD is not set up yet"
until all of the following exist in the GitHub `production` environment:

- Secrets: `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` (an Entra app
  registration with a federated credential for this repo, so GitHub logs in with OIDC and no
  client secret is stored).
- Variables: `AZURE_ACR_NAME` (container registry name) and `AZURE_WEBAPP_NAME` (App Service,
  Web App for Containers). No real names are chosen yet; these are placeholders.

When configured, it checks out the chosen ref, builds the image, pushes it to ACR tagged with
the commit SHA, and points the Web App at that image.

Things to do before turning it on:
1. ~~WSGI server~~ done: the image's CMD runs gunicorn (`aria_project/gunicorn.conf.py`).
2. ~~Static files~~ done: WhiteNoise, `collectstatic` runs during `docker build`.
3. Release step: run `migrate --noinput` and `createcachetable` against the **direct** Neon host
   before the new image takes traffic (`docs/deploy.md` section 4; still TODO in the workflow).
4. Set the production environment variables as secrets / settings on the host.
5. Add a required reviewer on the `production` environment so a human approves each deploy,
   and only deploy refs that passed CI.
6. The stub targets App Service; `docs/deploy.md` describes Azure Container Apps (and Render).
   Switch the deploy step to `az containerapp update --image ...` when it is set up.
