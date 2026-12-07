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
- ~~A price change between the checkout view's total check and `place_order`'s re-pricing is charged at the new price~~ done: `place_order(expected_total=...)` refuses a total that changed (`TotalChanged`).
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
- ~~Report revenue net of refunds~~ done (analytics): the Overview P&L subtracts refunded items excl. tax by
  refund date ("Refunds & returns (excl. tax)"); "Net revenue" is items + shipping before refunds, as its
  footnote says, and the Refunds tab reports money refunded incl. tax.
- Refund amount = item price + item tax only (no shipping, no tax on shipping). Shipping reimbursement for wrong or
  defective items is not supported; add it if the returns policy requires it.
- Damaged / not-as-described items are written off (not restocked); there is no "inspect then restock" step.
- Refunds open only for SHIPPED/DELIVERED orders, within 30 calendar days of `delivered_at` (else `shipped_at`).
  Nothing sets `delivered_at` yet; add a delivery update (carrier webhook or staff action) and backfill seed data.
- A refund whose gateway call timed out keeps `payout_attempted_at` and can only be completed (retry); give admins a
  view of these and reconcile with the provider (webhooks).
- `RefundEvent` append-only is enforced in the model (save/delete) only, not for queryset `update()`/`delete()`
  or raw SQL; add a DB trigger or revoke UPDATE/DELETE on `refund_events` for the app role in Phase 5.
- ~~A promotion ending between the cart total check and `place_order` charges the list price~~ done (expected total,
  see Payments).
- A payout the gateway definitely declined can be retried by staff any number of times (each replays the decline);
  add an attempt counter / "declined by provider" state once a real gateway is wired.

## Analytics
- ~~**(2026-12-07) Move the Operations tab and the customer counts onto the rollups.**~~ done (Task 15):
  `analytics_daily_shipping` (hourly shipping/transit histograms) and `analytics_daily_customers` (one row
  per customer per day); docs/performance-and-scale.md sections 4 and 9. Still open: the exact customer
  counts read one rollup row per customer-day, so they grow with buyers (about 2x faster than raw, not
  100x); if they get slow at full scale, use a per-month table for whole months or an approximate
  distinct count.

## Deployment (Aria v2, Task 10; docs/deploy.md)
- Rate-limit counters on `DatabaseCache` are read-then-write; simultaneous hits can undercount. Fine for abuse limits; use Redis if they must be exact.
- `ARIA_TRUSTED_PROXY_HOPS=1` for Azure Container Apps and Render is from their docs, not measured; verify on the first deploy.
- `/healthz` wakes Neon on every call; keep frequent liveness probes on TCP.
- ~~New indexes on large tables should use `AddIndexConcurrently`~~ done: every index migration on large tables is
  non-atomic `AddIndexConcurrently` (accounts 0007, orders 0005/0006/0007, products 0006, refunds 0004, analytics 0003); keep it that way.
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

## Final review (2026-12-07): accepted for later
Low impact, recorded rather than fixed in the final fix wave:
- ~~Analytics comparison windows: "previous period" compares a partial today with whole days (B-M1).~~ done (Task 15): the comparison ends at the same time of day, labelled.
- Ask Aria phrasing: the phrasing lock is released on timeout while the worker thread may still be streaming (B-M5).
- Ask Aria: guests have no daily cap (only the 10-minute per session/IP limit) (B-M6).
- Ask Aria routing: "I bought a wetsuit, what size ..." goes to the policy chatbot instead of the size facts (B-M7).
- ~~Popular-products cache can stampede on expiry (several workers rebuild at once); fine at today's cost (B-M10).~~ done (Task 15): one worker rebuilds under a short cache lock, the others serve the stale list.
- Some captions use 13 px / 12 px text, below the 16 px body-sm minimum (C-M6).
- Ask Aria: if reverting an "added to cart" fails, the Undo stays visible (C-M7).
- theme.js: when storage is blocked, the OS colour-scheme listener isn't attached (C-M8).
- Console mobile menu lacks `aria-current`; the Ask Aria button overlaps the console toast below 1000 px (C-M12).
- `chatbot:consent` has no rate limit; each POST writes the session (one row update, no amplification).
