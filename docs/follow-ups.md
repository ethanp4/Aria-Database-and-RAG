# Follow-ups (after Phase 1)

## Payments (TODO: add payment API and test it)
Payments are TEMPORARY: `FakeGateway` with test cards. No Stripe or other provider API is wired yet.
- Replace `FakeGateway` with a Stripe gateway (PaymentIntents with manual capture, so authorize/capture/void map 1:1); keep the `PaymentGateway` protocol.
- Card entry via Stripe Elements so card data never touches our server; remove the test-card picker (`payments/test_cards.py`) from checkout.
- Pass the checkout token as the Stripe idempotency key; add webhook handling and reconciliation for capture timeouts (a timeout can mean "captured but we didn't hear back").
- ~~Sweep for orders stuck in `PENDING_PAYMENT`~~ done (Task 17): `manage.py sweep_pending_payments --older-than 30m`, scheduled every 15 minutes (docs/deploy.md). With Stripe, also reconcile from webhooks: an authorize timeout leaves no ref for the sweep to void.
- Test plan: Stripe test mode + test cards for success, decline, 3-D Secure, timeout; rerun the Phase 1 concurrency tests against the new gateway.
- ~~Startup guard for `FakeGateway`~~ done (Task 10): the app refuses to start with it unless `ARIA_ALLOW_FAKE_GATEWAY=true` (`payments/apps.py`). Remove that variable from every environment once Stripe is wired.
- Product rows are locked during the network capture call; set a gateway timeout and revisit for flash-sale contention.
- An authorize timeout can leave an authorization at the gateway with no ref to void; a DB commit failure right after a successful capture marks the order PAYMENT_FAILED although money may have been captured (`capture_entered` is logged). Both need reconciliation via Stripe webhooks/idempotency.
- ~~A price change between the checkout view's total check and `place_order`'s re-pricing is charged at the new price~~ done: `place_order(expected_total=...)` refuses a total that changed (`TotalChanged`).
- ~~Payment rows are marked VOIDED even if the void call failed~~ done (Task 17): an unconfirmed void leaves `VOID_FAILED` (+ an `order_events` row), listed on the admin Payment follow-ups page with "Retry void".

## Tax
- Replace the `orders/pricing.py` tax tables with Stripe Tax (local US rates, product taxability, shipping taxability per state); keep `quote()` as the seam.

## Guest checkout / email
- Real email provider (console backend today).
- ~~Rate-limit `orders:lookup`~~ done; production shares the counters through `DatabaseCache` and reads the client IP behind a trusted proxy (`ARIA_TRUSTED_PROXY_HOPS`, Task 10). ~~`Cache-Control: no-store` on the guest order page~~ done (security review L1).
- Decide retention for guest contact/address data (Phase 5).
- ~~Back + resubmit of a stale checkout page after a decline lands on the failed order instead of a fresh checkout.~~ done (Task 17): the stale token shows a fresh checkout with neutral wording.

## Scale
- ~~Staff order list runs COUNT(*) on every page load; switch to keyset/next-prev paging near the 1M orders/month target.~~ done (Task 15): keyset paging, count on the first page only (capped).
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
- A refund whose gateway call timed out keeps `payout_attempted_at` and can only be completed (retry). Admins see them
  on Payment follow-ups (Task 17, "unknown outcome" after 10 minutes); still reconcile with the provider (webhooks).
- ~~`RefundEvent` append-only is enforced in the model only~~ done (Task 17): a trigger (refunds 0005) rejects UPDATE
  and DELETE on `refund_events` (and on the new `order_events`, orders 0008). TRUNCATE still works (seed `--reset`).
- ~~A promotion ending between the cart total check and `place_order` charges the list price~~ done (expected total,
  see Payments).
- ~~A payout the gateway definitely declined can be retried by staff any number of times~~ done (Task 17): the refund
  moves to `payout_declined`; an admin retries it as a new attempt (`refund-<key>-a<n>`) or records it as refunded
  outside Aria with a note. With Stripe, map "definitely declined" to its refund failure states.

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
  non-atomic `AddIndexConcurrently` (accounts 0007, orders 0005/0006/0007, products 0006, refunds 0004; analytics 0003 is atomic because its tables start empty); keep it that way.
- Real email provider still needed (`ARIA_EMAIL_BACKEND=smtp`); `check --deploy` flags the console backend.

## Security review (Aria v2, Task 12a): deferred items
Fixed in Task 12a: login/registration rate limits, chatbot limits and one stream per account,
`?next=` XSS, password policy, CSP, separate seed staff password, separation of duties on refund
payouts, and the cheap Low items (log/caching of guest links, timing, contact limit, localhost
ports, `/admin/` off by default). Not done yet:
- ~~L4: rate-limit IPv6 clients per /64~~ done (Task 16): `core.ratelimit.ip_bucket`, also for sign-in limits and `clear_login_limits`.
- ~~L5: insecure fallback `SECRET_KEY` only for localhost~~ done (Task 16): DEBUG **and** every `DJANGO_ALLOWED_HOSTS` entry `localhost`/`127.0.0.1`.
- ~~L7: verify the email address~~ done (Task 16, ruling: the account works before verification): a new or changed
  address waits in `Profile.pending_email` until its signed link (72 h) is confirmed; order emails go only to a
  verified address; the profile shows the status and a rate-limited Resend; an address in use gets the same answer
  (its inbox gets a notice, not a link). Profiles from before this are unverified until their owner uses Resend.
  Refunds send no email today; any that do must use `accounts.verification.verified_email`.
- ~~L9: indexer defaults~~ done (Task 16): refuses files resolving outside `rag/documents`, requires `DB_PASSWORD`,
  forces TLS for a non-local `DATABASE_URL`; an unknown embedder or wrong vector count/size already stopped the run.
- ~~Chatbot output filter for action claims~~ done (Task 16): `chatbot/claims.py`; the stream releases text a
  sentence at a time and replaces a claiming sentence with the standard line; Ask Aria wording with a claim is
  discarded. It is a pattern check (first-person claims), not a guarantee: the prompt rule and "no tools" remain.
- ~~Staff/admin idle session timeout~~ done (Task 16): `ARIA_BACKOFFICE_IDLE_MINUTES` (30), `accounts/middleware.py`.
- ~~`/healthz` probe secret~~ done (Task 16): `ARIA_HEALTHZ_TOKEN` / header `X-Aria-Healthz-Token`.
- ~~CSP reporting~~ done (Task 16): `POST /csp-report/` (`report-uri` + `report-to`), logs a summary at WARNING.
- ~~`create_sample_data` passwords~~ done (Task 16): `--staff-password` / `SAMPLE_STAFF_PASSWORD` for the sample admin.

## Final review (2026-12-07): accepted for later
Low impact, recorded rather than fixed in the final fix wave:
- ~~Analytics comparison windows: "previous period" compares a partial today with whole days (B-M1).~~ done (Task 15): the comparison ends at the same time of day, labelled.
- ~~Ask Aria phrasing: the phrasing lock is released on timeout while the worker thread may still be streaming (B-M5).~~
  done (Task 16): the worker thread releases it when the model call ends; the TTL only frees a dead process's lock.
- ~~Ask Aria: guests have no daily cap (B-M6).~~ done (Task 16): `ARIA_ASSISTANT_GUEST_DAILY_LIMIT` (200) per session
  and per IP. A large office behind one IP shares it; raise the setting if that bites.
- ~~Ask Aria routing: "I bought a wetsuit, what size ..." goes to the policy chatbot instead of the size facts (B-M7).~~ done (Task 18): body measurements or a water temperature make it a sizing question unless it asks where an order is.
- ~~Popular-products cache can stampede on expiry (several workers rebuild at once); fine at today's cost (B-M10).~~ done (Task 15): one worker rebuilds under a short cache lock, the others serve the stale list.
- ~~Some captions use 13 px / 12 px text, below the 16 px body-sm minimum (C-M6).~~ done (Task 18): they use `--text-caption` (14px); `core/test_theme.py` fails on smaller text.
- ~~Ask Aria: if reverting an "added to cart" fails, the Undo stays visible (C-M7).~~ done (Task 18): a failed revert shows "Couldn’t undo" with a View cart link and removes Undo.
- ~~theme.js: when storage is blocked, the OS colour-scheme listener isn't attached (C-M8).~~ done (Task 18): the listener is attached first and an explicit choice is kept in memory, so the OS can't override it.
- ~~Console mobile menu lacks `aria-current`~~ done (Task 18); ~~the Ask Aria button overlaps the console toast below 1000 px (C-M12)~~ done (final fix wave): the toast sits above the button.
- ~~`chatbot:consent` has no rate limit~~ done (Task 16): scope `chat_consent` (20 per 10 minutes per session/IP).

## Final fix wave (2026-12-07): deferred
- CHECK constraints on big tables (payments, orders, refunds, refund_events): add new ones as `NOT VALID`, then `VALIDATE CONSTRAINT` in a separate migration, so the scan doesn't hold ACCESS EXCLUSIVE at the 1M orders/month scale (A-M3).
- Tell a signed-in customer whose email isn't verified that no confirmation email was sent (checkout/order page notice when `orders.emails.recipient(order)` is None) (A-M5).
- Rate-limit the "address already in use" notice per target address too, not only per account and IP (A-M6).
- Append-only triggers on order_events/refund_events block a future retention scrub of PII typed into event notes; a scrub would need a SECURITY DEFINER function or a trigger exception (A-M7).
- Per-visitor (session/IP, account) daily sub-cap on chat-model calls, so one visitor can't use up the site-wide `ARIA_LLM_DAILY_CALLS` (B-M2).
- Orders closed by `sweep_pending_payments` count as card declines in the analytics decline rate; tell them apart (payment_swept event) if the alert gets noisy (B-M6).
- Claim filter buffer cap: flush unpunctuated model output at whitespace after ~300 characters (after the claim check), so it doesn't stream late (T16).
- Remeasure `refresh_analytics_rollups` at full scale, including the 90-day status re-count, before sizing the job timeout (T15).
- Figma structural differences (slim checkout header, staff order cards at 390, product gallery, product edit cards) are listed in docs/design/figma-parity.md, "Follow-ups".
- Claim filter: a compound sentence like "We have updated our policy and refunded your order" slips past the `_OUR_DOCS` lookahead (the claim after "and" isn't re-checked); split clauses before checking if it matters.
- Refund payouts: a concurrent `complete()` whose gateway call timed out, plus a third refund filling the same payment before this attempt's overflow check, could let `_clear_unsent_marker` clear a marker that call used (three overlapping payouts on one payment; final fix wave 4b).
- Refund payouts: an APPROVED refund whose marker may have been sent (timeout) and whose payment then overflows still has no admin action; it stays in the follow-ups "unknown outcome" list until reconciled with the gateway by hand.
- Analytics "Needs attention" can lag up to `ANALYTICS_CACHE_SECONDS` after an admin reconciles a hold or resolves a payout (cached tab figures).
