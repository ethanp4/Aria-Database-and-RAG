# Load test (Locust)

`locustfile.py` drives a realistic store mix (anonymous browsing, guest checkout with the FakeGateway
approving test card, signed-in customers, staff refund/order screens, admin analytics). Method,
results and the sizing for 1,000,000 transactions/month: `docs/performance-and-scale.md`.

**Never run it against a real deployment.** It places orders and signs in as seeded accounts. Use a
production-like server on a *copy* of the synthetic seed database. ALL DATA IS SYNTHETIC.

## 1. Tooling (host only, not a project dependency)

Locust is a development tool pinned in `loadtest/requirements.txt` (not `requirements-dev.txt`, which
every CI job installs); it is never installed in the app image.

```bash
python -m venv .venv-load && .venv-load/Scripts/pip install -r loadtest/requirements.txt
```

## 2. Database copy

The seeded demo database (`seed_business`, docs/seed-data.md) stays untouched; the test writes to a copy:

```bash
docker exec django-db psql -U aria -d postgres -c "CREATE DATABASE aria_load TEMPLATE aria_seed"
```

(`TEMPLATE` needs no other connections to `aria_seed`; stop anything using it first.) Drop and re-create
the copy to reset stock and orders between runs, then `migrate` it.

## 3. Server under test

Production settings, gunicorn, the compose network (so it reaches `db`), a different port. HTTPS
redirect and secure cookies are switched off with `ARIA_HTTPS=false` because the test talks plain HTTP
on localhost (production keeps the default, on). `--cpus 2` models one 2-vCPU container replica.

Against an HTTPS deployment (a cloud test app), Django's CSRF check also requires a same-origin
`Referer` on every POST. The locustfile sets one for each simulated user (`_AriaUser.on_start`), so
login, cart and checkout POSTs work over HTTPS too; without it every POST fails with 403. Point load
tests at a throwaway app and database, never production.

```bash
MSYS_NO_PATHCONV=1 docker run -d --name aria-sut --network aria-database-and-rag_default \
  --cpus 2 --memory 3g -p 127.0.0.1:8100:8000 -v "$(pwd -W)/aria_project:/app" \
  -e DJANGO_DEBUG=false -e DJANGO_SECRET_KEY=throwaway-load-test-key -e ARIA_HTTPS=false \
  -e DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1 -e ARIA_ALLOW_FAKE_GATEWAY=true \
  -e DB_NAME=aria_load -e DB_USER=aria -e DB_PASSWORD=<db password> -e DB_HOST=db -e DB_PORT=5432 \
  -e ARIA_CACHE_BACKEND=database -e DJANGO_STATIC_ROOT=/tmp/static \
  django sh -c "python manage.py collectstatic --noinput -v0 && python manage.py createcachetable \
                && exec gunicorn aria.wsgi:application -c gunicorn.conf.py"
```

Rate limits: the test signs in successfully, and only *failed* sign-ins count against the `login`
limit, so the production limits stay on. If a scenario ever needs more, override them on the test
server only with `ARIA_RATE_LIMITS` in a test settings module; never change the defaults.

## 4. Inputs and run

The locustfile reads usernames and product ids from files/env (see its docstring), e.g.:

```bash
docker exec django-db psql -U aria -d aria_load -Atc "select username from accounts a where account_type='user' and exists (select 1 from orders o where o.account_id=a.account_id) limit 400" > customers.txt
docker exec django-db psql -U aria -d aria_load -Atc "select username from accounts where account_type='staff' limit 60" > staff.txt
docker exec django-db psql -U aria -d aria_load -Atc "select username from accounts where account_type='admin'" > admins.txt
# customers use seed_business --password, staff and admins --staff-password
export ARIA_LOAD_PASSWORD=<customer seed password> ARIA_LOAD_STAFF_PASSWORD=<staff seed password>
export ARIA_LOAD_CUSTOMERS=customers.txt ARIA_LOAD_STAFF=staff.txt ARIA_LOAD_ADMINS=admins.txt
export ARIA_LOAD_PRODUCTS=$(docker exec django-db psql -U aria -d aria_load -Atc "select string_agg(product_id::text, ',') from products where is_active and stock_quantity >= 80")

# (a) baseline at peak: 140 users = ~4 checkouts/s + ~80 storefront pages/s, 5 minutes
locust -f loadtest/locustfile.py --host http://127.0.0.1:8100 --headless -u 140 -r 5 -t 5m --csv out/baseline
# (b) step-up stress: loadtest/stepload.py raises users in steps until p95 > 2 s or errors > 1 %
locust -f loadtest/locustfile.py,loadtest/stepload.py --host http://127.0.0.1:8100 --headless --csv out/stress
# (c) soak: baseline load for 10 minutes
locust -f loadtest/locustfile.py --host http://127.0.0.1:8100 --headless -u 140 -r 5 -t 10m --csv out/soak
```

Watch the server while it runs: `docker stats aria-sut django-db` and
`select state, count(*) from pg_stat_activity where datname='aria_load' group by 1`.

Business outcomes (orders confirmed, sold out with no charge) are printed at the end as
`OUTCOME <name>: <count> (<rate>/s)` lines; they are not in Locust's request stats, so the
"Aggregated" row is HTTP requests only.
