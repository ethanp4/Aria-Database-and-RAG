# Follow-ups (after Phase 1)

## Payments (TODO: add payment API and test it)
Payments are TEMPORARY: `FakeGateway` with test cards. No Stripe or other provider API is wired yet.
- Replace `FakeGateway` with a Stripe gateway (PaymentIntents with manual capture, so authorize/capture/void map 1:1); keep the `PaymentGateway` protocol.
- Card entry via Stripe Elements so card data never touches our server; remove the test-card picker (`payments/test_cards.py`) from checkout.
- Pass the checkout token as the Stripe idempotency key; add webhook handling and reconciliation for capture timeouts (a timeout can mean "captured but we didn't hear back").
- Sweep for orders stuck in `PENDING_PAYMENT` (process crash between steps).
- Test plan: Stripe test mode + test cards for success, decline, 3-D Secure, timeout; rerun the Phase 1 concurrency tests against the new gateway.
- ~~Startup guard for `FakeGateway`~~ done (Task 10): the app refuses to start with it unless `ARIA_ALLOW_FAKE_GATEWAY=true` (`payments/apps.py`). Remove that variable from every environment once Stripe is wired.
- Product rows are locked during the network capture call; set a gateway timeout and revisit for flash-sale contention.
- An authorize timeout can leave an authorization at the gateway with no ref to void; a DB commit failure right after a successful capture marks the order PAYMENT_FAILED although money may have been captured (`capture_entered` is logged). Both need reconciliation via Stripe webhooks/idempotency.
- A price change in the milliseconds between the checkout view's total check and `place_order`'s re-pricing is charged at the new price; pass an expected total into `place_order` when wiring Stripe.
- Payment rows are marked VOIDED even if the void call failed; record the real void outcome.

## Tax
- Replace the `orders/pricing.py` tax tables with Stripe Tax (local US rates, product taxability, shipping taxability per state); keep `quote()` as the seam.

## Guest checkout / email
- Real email provider (console backend today).
- ~~Rate-limit `orders:lookup`~~ done; production shares the counters through `DatabaseCache` and reads the client IP behind a trusted proxy (`ARIA_TRUSTED_PROXY_HOPS`, Task 10). ~~`Cache-Control: no-store` on the guest order page~~ done (security review L1).
- Decide retention for guest contact/address data (Phase 5).
- Back + resubmit of a stale checkout page after a decline lands on the failed order instead of a fresh checkout.

## Scale
- Staff order list runs COUNT(*) on every page load; switch to keyset/next-prev paging near the 1M orders/month target.
- Payments/order_items have explicit indexes duplicating Django's FK indexes; drop one in the Phase 5 index review.

## Refunds and promotions (Aria v2, Task 2)
- `refunds.services.complete` calls `gateway.refund` with key `refund-<idempotency_key>`; with Stripe, pass it as the
  Stripe idempotency key and reconcile refund timeouts via webhooks (a timeout may have refunded).
- Analytics revenue excludes fully REFUNDED orders only; partial refunds (`Payment.refunded_amount`) are not yet
  deducted. Task 5 should report net revenue.
- Refund amount = item price + item tax only (no shipping, no tax on shipping). Shipping reimbursement for wrong or
  defective items is not supported; add it if the returns policy requires it.
- Damaged / not-as-described items are written off (not restocked); there is no "inspect then restock" step.
- Refunds open only for SHIPPED/DELIVERED orders, within 30 calendar days of `delivered_at` (else `shipped_at`).
  Nothing sets `delivered_at` yet; add a delivery update (carrier webhook or staff action) and backfill seed data.
- A refund whose gateway call timed out keeps `payout_attempted_at` and can only be completed (retry); give admins a
  view of these and reconcile with the provider (webhooks).
- `RefundEvent` append-only is enforced in the model (save/delete) only, not for queryset `update()`/`delete()`
  or raw SQL; add a DB trigger or revoke UPDATE/DELETE on `refund_events` for the app role in Phase 5.
- A promotion ending between the cart total check and `place_order` charges the list price (same gap as price changes
  above); the expected-total fix covers both.

## Analytics
- **(2026-12-07) Move the Operations tab and the customer counts onto the rollups.** They still read raw
  orders: ~80-130 s cold for a 12-month Operations view at 12M orders a year (over the 120 s gunicorn
  timeout). Today `refresh_analytics_rollups` warms the default-filter caches (stopgap, see
  docs/performance-and-scale.md section 9); other filters are still built cold in the request.

## Deployment (Aria v2, Task 10; docs/deploy.md)
- Rate-limit counters on `DatabaseCache` are read-then-write; simultaneous hits can undercount. Fine for abuse limits; use Redis if they must be exact.
- `ARIA_TRUSTED_PROXY_HOPS=1` for Azure Container Apps and Render is from their docs, not measured; verify on the first deploy.
- `/healthz` wakes Neon on every call; keep frequent liveness probes on TCP.
- New indexes on large tables (orders-scale) should use `AddIndexConcurrently` in a non-atomic migration run over the direct host (Task 12).
- Real email provider still needed (`ARIA_EMAIL_BACKEND=smtp`); `check --deploy` flags the console backend.

## Security review (Aria v2, Task 12a): deferred items
Fixed in Task 12a: login/registration rate limits, chatbot limits and one stream per account,
`?next=` XSS, password policy, CSP, separate seed staff password, separation of duties on refund
payouts, and the cheap Low items (log/caching of guest links, timing, contact limit, localhost
ports, `/admin/` off by default). Not done yet:
- L4: rate-limit IPv6 clients per /64, not per address (one host can rotate through a /64).
- L5: allow the insecure fallback `SECRET_KEY` only for localhost (today: whenever `DJANGO_DEBUG` is on).
- L7: verify the email address on registration before the account can use it.
- L9: indexer (`rag/ingest_documents.py`) defaults: confirm it never indexes outside `rag/documents`
  and fails closed on a misconfigured embedder.
- Chatbot output filter for action claims ("I have refunded/cancelled ..."): the prompt forbids it
  (invariant 5) but nothing checks the generated text yet.
- Staff/admin idle session timeout (a shorter `SESSION_COOKIE_AGE` or an inactivity check for back-office roles).
- `/healthz`: optional probe secret, so the endpoint does not confirm database reachability to anyone.
- CSP: no `report-uri`/`report-to` yet; add a reporting endpoint (or a hosted collector) to see violations in production.
- `create_sample_data` (first_run.sh) still uses `SAMPLE_ACCOUNT_PASSWORD` (default `aaaa`) for every sample account; give it the same staff/customer split as `seed_business`.
