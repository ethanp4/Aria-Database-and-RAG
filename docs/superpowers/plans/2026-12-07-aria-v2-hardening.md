# Aria v2: hardening and polish (follow-up plan, 2026-12-07)

Branch `feature/aria-v2` (continues the v2 plan, `2026-12-06-aria-v2.md`). This plan closes the open problems listed after the v2 final review.

**User scope:** "fix all of these, skip Stripe for now; we will host on Neon and Azure Container Apps later." The user also asked for the Figma landing page (frames M-00 and D-00).

**Out of scope:**
- Stripe payments and Stripe Tax.
- Hosting setup: the Neon project, Azure, real secrets, and the real email provider account.
- The live Claude smoke test, which needs the user's API key.

## Global constraints
These carry over from the v2 plan, from CLAUDE.md, and from the ledger at `.superpowers/sdd/2026-12-06-aria-v2/`:
- **Data:** synthetic data only.
- **Auth and roles:** use the custom auth (`accounts/permissions.py`) and gate every view on the server side.
- **Invariants:** the 6 critical invariants and the sensitive-data rules (card token + last 4 digits only; risk score and cost never reach customers).
- **UI:** use theme tokens only, meet WCAG AA in both themes, never convey meaning by colour alone, and add no inline scripts or styles (CSP).
- **Dependencies:** add none without a written reason. `requirements.txt` stays UTF-16.
- **Commits:** one commit per item, a regression test first, and both tests and ruff green before each commit.

## Tasks

### Task 14: Landing page fidelity, Figma D-00 (2059:18548) and M-00 (2059:18349)
The page already exists in `core/templates/core/home.html` and `static/css/storefront.css`. Fix every visible difference from Figma at 1440 px and 390 px:
- **Hero**
  - The photo must be full-bleed behind the copy. Today there is a hard vertical seam at about 430 px on desktop.
  - The headline size and line breaks must match Figma ("Gear for the / deep end").
  - Place the Ask Aria button where Figma puts it: in the hero on the landing page. It must never cover the trust strip or footer text on any page.
- **Header nav**
  - Category links must fit on one line at 1440 px. Add a short nav label per category (a `nav_label` field on Category, or a mapping), for example "Computers" instead of "Dive Computers & Instruments".
  - Collapse into the existing menu below the desktop breakpoint.
- **Shop by category**
  - Match Figma's single row on desktop. With 6 categories, use 6 equal columns at 1440 px and 2 columns on mobile, as in M-00.
  - Every category gets a real photo. Use the existing `static/img/photos` assets. If a category has no photo there, pick the closest photo of one of its products. Never show a text placeholder on the landing page.
- **Popular this week**
  - Cards match Figma: photo, name, short subtitle (attributes, for example "Low-volume lens · Navy"), price and an **Add to cart** button.
  - The button posts to the existing cart add view (CSRF, `customer_or_guest`, stock-checked; sized products link to the product page instead).
  - Products without their own image use their category photo, not a placeholder.
- **Trust strip:** the text must match Figma ("Certified dive techs answer questions" if accurate for Aria; otherwise keep the current honest wording).
- **Footer:** columns as in Figma.
- **Verification**
  - Use headless Chrome with real device emulation (DevTools protocol `Emulation.setDeviceMetricsOverride`, width 390). A plain `--window-size` below about 500 px is not reliable.
  - At 390 px, confirm `scrollWidth <= innerWidth`.
  - Compare screenshots side by side with the Figma frames (`get_screenshot`) in both themes.

### Task 15: Analytics at scale
- Move the Operations tab and the customer counts onto rollups. Extend the rollup tables or add a new one, with refresh, tests that rollups equal raw, and the same split for partial days.
- Comparison windows (B-M1): compare the same elapsed time. "Last 30 days" ending today is compared with the matching window ending at the same time of day, or today is excluded. Label which one.
- Fix the popular-products cache stampede (B-M10): rebuild under a short cache lock, and serve the stale value while one worker rebuilds.
- Staff order list: keyset (next/previous) paging instead of COUNT(*) on every page at scale. Keep the filters and search.

### Task 16: Security leftovers
- **Email verification**
  - Registration and profile email changes send a signed, expiring verification link (console backend locally).
  - The account works before verification, but order and refund emails go only to a verified address. The profile shows the status and a "resend" link, which is rate-limited.
  - A unique-email error must not reveal which addresses are registered.
- **Staff/admin idle timeout:** sessions for back-office roles expire after 30 minutes of inactivity (setting) and are re-checked on every request. Customers keep the default.
- **Rate-limit bucketing (L4):** bucket IPv6 clients by /64.
- **CSP reporting:** a `report-to` / `report-uri` endpoint that is rate-limited, size-capped and logs at warning level without storing request bodies. Exempt it from CSRF only if required, with a narrow view.
- **Chatbot action claims:** filter chatbot output for claims that an action was taken ("I have refunded/cancelled/changed…"). The stream holds back such a sentence and replaces it with the standard "Aria can't make changes; a person can help" line. Test it with a mocked provider.
- **L5:** allow the insecure fallback SECRET_KEY only when every ALLOWED_HOST is localhost or 127.0.0.1.
- **L9:** the indexer refuses paths outside `rag/documents`, requires DB_PASSWORD (no default `pass`), and forces `sslmode=require` with DATABASE_URL unless the host is local.
- **Rate limits for consent and guests**
  - `chatbot:consent` gets a rate limit.
  - Guest Ask Aria gets a daily cap per session and IP (B-M6).
  - Fix the phrasing lock released while the worker is still streaming (B-M5): release when the worker finishes or after a bounded join.
- **`create_sample_data`:** separate staff and customer passwords, as in `seed_business`.
- **`/healthz`:** optional probe secret header (`ARIA_HEALTHZ_TOKEN`). When it is set, a request without the token gets a 200 with no database check.

### Task 17: Payment and refund robustness, without Stripe
Explain the plan in the report, per CLAUDE.md.
- **Void outcome:** record the real void result. If the void call fails, the Payment row shows "VOID_FAILED" (or a flag) and is listed for admin follow-up, instead of being marked VOIDED.
- **Stuck orders:** a sweep for orders stuck in PENDING_PAYMENT, as the management command `sweep_pending_payments --older-than 30m`.
  - It voids any authorization it can find.
  - It marks the order PAYMENT_FAILED with an event.
  - It is idempotent, never touches CONFIRMED orders, and is documented as a scheduled job.
- **Declined payout**
  - When the gateway definitely declines a payout, the refund moves to a clear state ("payout declined").
  - Admins can resolve it: retry with a new attempt key `refund-<key>-a<n>`, or mark it "refunded outside Aria" with a note.
  - Keep invariant 3, idempotency per attempt. Tests cover a decline then a successful retry: the gateway is charged once for the successful attempt.
- **Stale checkout:** going back and resubmitting a stale checkout page after a decline starts a fresh checkout instead of landing on the failed order. Keep invariant 4.
- **RefundEvent append-only at the database level:** a trigger via migration rejects UPDATE and DELETE.

### Task 18: UX small items
- "I bought a wetsuit, what size fits 178 cm?" goes to the size facts, not the policy bot (B-M7).
- The "Read replies aloud" button fits on one line at 390 px (shorter label or icon plus visible text that wraps correctly).
- Captions below the 16 px body-sm minimum (12 and 13 px) move to the caption token.
- The console mobile menu sets `aria-current` on the active item.
- Ask Aria undo: if a revert fails, show an error and remove Undo (C-M7).
- `theme.js`: attach the OS colour-scheme listener even when storage is blocked, and keep an explicit choice in memory (C-M8).

### Task 19: Verification sweep
- **Scanners:** run `pip-audit` (host, with the UTF-16 requirements) and `bandit -r aria_project`. Fix real findings and record accepted ones with reasons in `docs/ci-cd.md`.
- **Visual check against Figma:** for each implemented screen with a Figma frame (06 Prototype D-xx/M-xx, the AI Feature page, Data Screen), screenshot the live page at 1440 and 390 px. Compare side by side with the frame and fix visible mismatches. Write a short table in `docs/design/figma-parity.md`.
- **Load tests:** re-run the step-up stress (to find the breaking point) and a 10-minute soak, with Ollama and the dev server stopped during the run to free memory. Restart them afterwards. Update `docs/performance-and-scale.md`.
- **Docker networking (diagnose only):** read-only checks of why containers can't reach the internet. Write a short diagnosis and a proposed fix for the user. Don't change Docker or system settings.

### Then
- Whole-branch final review of tasks 13–19, with one fix wave.
- Push `feature/aria-v2` and open the PR into master. The user said "sure" to the push/PR item on 2026-12-07; do it after the review.

### Task 20: Cost guardrails for Azure hosting (user: "$100 Azure credit, don't burn it")
- **Site-wide daily cap on chat-model calls.** Add a setting `ARIA_LLM_DAILY_CALLS` (default 300). It counts every call to the chat model (policy answers and AI wording) in the shared cache. When the cap is reached:
  - Ask Aria degrades gracefully: deterministic catalogue answers still work.
  - Policy questions return the cited source excerpts without model wording, with the note "AI answers are paused for today — here are the policy sections".
  - It is never an error, and invariant 6 is unchanged.
- **`ARIA_LLM_PROVIDER=off`.** This is a real provider value that does the same graceful no-model mode, and consent is not asked. Tests cover both.
- **`docs/deploy.md`: new section "Keeping Azure costs low".** It covers:
  - Budget alerts at $25/$50/$75.
  - Container Apps min replicas 0, max replicas 2, and the smallest CPU/memory that fits.
  - Embeddings in-process: fastembed, no extra service.
  - Chat model options with their trade-offs:
    - (a) Ollama on Container Apps CPU, scale to zero. Slow, cold starts. Give the memory size.
    - (b) GPU. Avoid on $100.
    - (c) Claude via Azure AI Foundry. Check that credits apply to marketplace models.
    - (d) `off`.
  - A weekly spend checklist.
  - Note: Neon free tier for the DB (not Azure credit).
