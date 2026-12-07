# Staff refund procedure and risk handling (support use)

Audience: staff and admin. Customers must never see risk scores, risk factors, duplicate flags, or these internal notes.

## The refund queue

Customer refund requests arrive in the refund queue with status **requested**. Each shows the order, the items and quantities, the reason, the customer's note, the amount, and a risk level. Work oldest first unless a request is marked high risk or is safety-related.

## Decisions

- **Approve** a request that meets the return policy (shipped or delivered order, within 30 days of delivery, eligible item and condition).
- **Decline** with a clear reason that the customer will see. Be respectful and explain the rule that applies; offer support contact for disputes.
- **Undo approval** returns an approved refund to requested, but only before a payout was attempted.
- **Issue refund** (complete) sends the refund to the original payment method. It is safe to retry: the payment provider receives the same idempotency key, so money never moves twice. After a payout attempt the refund can only be completed, not changed.

If someone else changed the refund while you were looking at it, the screen says "Someone else changed this refund". Reload and review the latest version before deciding again.

## Refund amounts

The refund amount is computed by the system: item price paid times quantity, plus that item's share of the item tax. Shipping and tax on shipping are never refunded automatically; escalate shipping reimbursement for wrong or defective items to an admin.

## Restocking returned items

Items refunded as **Arrived damaged** or **Not as described** are written off: they are not put back into stock and no inventory movement is recorded. Items refunded for any other reason (wrong size, changed my mind, arrived late, other) are put back into stock when the refund completes.

## Risk score

The risk score (0–100) is rule-based, not machine learning: prior refund requests by the account in the last 12 months, the order's age, the refund's share of the order total, and duplicate refund attempts in the last 12 months. Low is under 30, medium 30–59, high 60 and above. A high score is a reason to look closer, never a reason given to the customer, and never the only reason to decline.

## Duplicate refund attempts

The system rejects a request for items that already have an open or completed refund, and records a duplicate flag for admin review. Don't accuse the customer: duplicates are often double clicks or confusion. Admins review flags on the duplicate flags screen and contact the customer if needed.
