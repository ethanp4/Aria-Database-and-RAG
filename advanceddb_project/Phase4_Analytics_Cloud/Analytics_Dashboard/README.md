# Analytics dashboard

A static Plotly dashboard built from the warehouse (schema `dw`). Open
[`dashboard.html`](dashboard.html) in a browser. It loads Plotly from its CDN, so it needs an
internet connection. Hover a bar to see its exact values.

| File | What it is |
|---|---|
| `build_dashboard.py` | Queries the warehouse (read-only) and writes everything below |
| `dashboard.html` | The dashboard: 5 KPI tiles, 4 charts with explanations, 3 recommendations |
| `screenshots/` | One PNG per chart, for the report |
| `dashboard_numbers.json` | Every number the dashboard quotes, for the report |
| `requirements.txt` | Python packages |

## Rebuild it

Needs Python 3.10 or newer and `../.env` (see the Credentials section of the
[Phase 4 README](../README.md#credentials)). From this folder:

```powershell
pip install -r requirements.txt
python build_dashboard.py
```

`python build_dashboard.py --no-png` skips the screenshots. Writing the PNGs uses Kaleido,
which needs Google Chrome or Chromium installed.

## The charts

| # | Chart | KPI | Decision it supports |
|---|---|---|---|
| 1 | Monthly revenue | Revenue and order growth by month | When to stock up for the summer peak and when to run a promotion |
| 2 | Refunded share of revenue by category | Refund rate by product category | Which product lines need a sizing guide or a supplier review |
| 3 | Delivery time by carrier and shipping method | Service response time, shipped to delivered | Which carrier should be the default for each shipping method |
| 4 | Refund rate by carrier | Share of paid orders refunded, by carrier | Whether a carrier's problems are costing us refunds |

The dashboard prints its explanations and recommendations from the data, so the numbers in
the text always match the charts.

How the measures are counted:
- **Revenue** is `line_revenue`, product revenue before shipping and tax, dated by the day
  payment was confirmed.
- **Refund rate** is the share of paid orders whose status is `REFUNDED`. For a category, it
  is the share of that category's revenue on orders that were refunded.
- **Delivery time** is `delivery_days`, which is stored on every line of an order. It is
  averaged once per delivered order, never per line.
