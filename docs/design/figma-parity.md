# Figma parity check

Live pages compared with the Figma file (`bOglhOtSK3Rmv9rFTJmg8n`) during the verification sweep on
2026-12-07 (branch `feature/aria-v2`). Method: headless Chrome with DevTools device emulation
(`Emulation.setDeviceMetricsOverride`) at 1440 x 900 and 390 x 844 (mobile), dark theme (the Figma frames
are dark), full-page screenshots placed next to the frame. Data is the synthetic `aria_seed` database, so
names, counts and photos differ from the frames by design; only layout, components and copy were judged.

Status: **match** = same structure and components; **fixed** = a visible mismatch fixed in this sweep;
**differs** = a known difference left as is (reason given).

| Screen | Figma frames | 1440 | 390 | Notes |
|---|---|---|---|---|
| Landing | D-00 2059:18548, M-00 2059:18349 | match | match | Matched in task 14. |
| Sign in | D-01 22:372, M-01 22:291 | match | match | Username instead of email (app signs in by username). |
| Browse | D-02 22:1141, M-02 22:971 | match | match | Live adds an "All gear" chip and Filter and sort; products without a photo show a category placeholder. |
| Product detail | D-03 22:1368, M-03 22:1255 | differs | match | One photo per product (Figma shows a 3-photo gallery); portrait photos (wetsuits) are cropped by the 16:10 frame at 1440. Live adds Size guide, Ask Aria about fit and a Product details card. |
| Cart | D-04 22:1742, M-04 22:1653 | fixed | fixed | Stepper restyled to the Figma underline bar (shared with checkout). At 390 the Update link overflowed the item card; it now wraps under the stepper. Live keeps the full shop header instead of the slim checkout header (Back, aria, Secure checkout); summary says "Calculated at checkout" because shipping and tax are chosen on the next page. |
| Checkout | D-05 22:2044, M-05 22:1883 | fixed | fixed | Stepper was a filled segmented bar; now the Figma underline bar. Checkout is one page (address, shipping method, test card, Place order) instead of Figma's Checkout then Review steps, so D-06 Review 22:2485 has no separate page and the stepper shows three steps (Cart, Checkout, Done). |
| Order history | D-C-11 22:3045, M-C-11 22:2865 | match | fixed | At 390 the order reference broke at its hyphen ("AR-" / "093457") next to the status badge; the badge now wraps below the reference as in M-C-11. |
| Search, no results | D-12 2249:5330, M-12 2249:5355 | fixed | fixed | The category chips were listed twice (filter row and suggestions), pushing "No results" below the fold at 390; the filter chip row is now hidden on a no-match search. Live keeps the "Search results, 0 products" heading and Filter and sort. |
| Contact staff | D-13 2249:5381, M-13 2249:5406 | match | match | Live adds a Topic select. At 390 the form comes before "Ways to reach us" (Figma: after); left as is, the form is the page's task. |
| Back-office home | Data Screen Home 2141:190 | match | n/a | Desktop-only frame; 390 checked for overflow only (none). |
| Refund queue | Data Screen 2093:26 (typical) | fixed | n/a | Filter row at 1440 clipped the date placeholders and the Apply button; fixed. Live adds the AI suggestion card and bulk bar above the table (Data Screen 2093:80 / 2093:68). |
| Refund detail | Data Screen 2141:412, M-S-02 22:4169 | differs | match | Figma opens the refund as a side drawer over the queue; live is a full page with the same sections (risk signals, amount, customer history, decision). Reference links now stay on one line in tables at 390. |
| Staff orders | Data Screen 2199:673, M-S-01 22:3756 | match | differs | At 390 Figma shows order cards; live keeps the table in a horizontal scroller. References no longer break at the hyphen (fixed). Cards for mobile are a follow-up. |
| Admin product edit | Data Screen 2201:1370 | differs | match | Labels fixed to the Figma copy (SKU, Reorder point, Show in shop). Layout differs: one form card instead of Details / Price and stock / Visibility / Retire cards; no "Often bought with this" (out of scope: recommendations) and no Recent changes card. |
| Analytics overview | Data Screen 2178:344 | match | match | Matched in task 11/15; live adds the custom date range and "All charts as tables". |
| Ask Aria | AI Feature AI-01 2104:27 | match | match | Matched in tasks 9 and 18; desktop puts "What Aria can check" in a side column. |

Not compared in this sweep (the page exists, a frame exists, no screenshot pair was made): sign-in error
and create-account states, added-to-cart, empty cart, checkout validation, processing, confirmed, payment
failed, out of stock, payment timeout, session expired, item removed, leave-checkout dialog, the four
refund request steps, message sent, staff refund approved / declined states, the other Data Screen queue
states and menus, the other analytics tabs, staff workload, admin orders and products lists, and the AI
Feature states AI-02 to AI-10. Most were checked against their frames when they were built (task reports
in `.superpowers/sdd/`).

## Follow-ups

- Staff orders at 390 px: cards instead of the scrolling table (M-S-01).
- Slim checkout header on cart and checkout (Back, aria, Secure checkout) as in D/M-04 and D/M-05.
- Product photos: a gallery needs more than one image per product; until then consider `object-fit:
  contain` for portrait photos at 1440.
- Admin product edit: group the form into the Figma cards.
