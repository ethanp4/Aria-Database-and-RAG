"""Aria Phase 4 analytics dashboard.

Reads the star-schema warehouse (schema "dw") and writes:
	dashboard.html            the dashboard: KPI tiles, 4 charts, explanations, recommendations
	screenshots/*.png         one image per chart, plus the KPI row, for the report
	dashboard_numbers.json    every number quoted on the dashboard, for the report

Usage, from this folder:
	pip install -r requirements.txt
	python build_dashboard.py            # HTML + numbers + screenshots
	python build_dashboard.py --no-png   # skip the screenshots (faster, no Chrome needed)

The connection string is read from ../.env (DATABASE_URL_UNPOOLED, see ../.env.example).
The warehouse is only read, never changed. All data is synthetic.
"""

import argparse
import html
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import plotly.graph_objects as go
import psycopg2
from dotenv import dotenv_values

HERE = Path(__file__).resolve().parent
ENV_FILE = HERE.parent / ".env"

# Colours: categorical slots 1-3 of the validated default data-viz palette, plus text inks
BLUE = "#257de0"
ORANGE = "#f47230"
AQUA = "#00b894"
GRAY = "#b4b4b4"
TEXT = "#191919"
TEXT_2 = "#666666"
GRID = "#e8e8e8"
FONT = "Inter, Segoe UI, system-ui, -apple-system, sans-serif"


# ---------------------------------------------------------------- queries

SQL_KPIS = """
WITH orders AS (
	SELECT order_id, max(order_status) AS order_status, sum(line_revenue) AS revenue,
		max(delivery_days) AS delivery_days       -- order-level measure: one value per order
	FROM dw.fact_order_line
	GROUP BY order_id
)
SELECT
	sum(revenue)                                                      AS revenue,
	count(*)                                                          AS paid_orders,
	round(sum(revenue) / count(*), 2)                                 AS avg_order_value,
	count(*) FILTER (WHERE order_status = 'REFUNDED')                 AS refunded_orders,
	round(100.0 * count(*) FILTER (WHERE order_status = 'REFUNDED') / count(*), 1) AS refund_rate_pct,
	round(avg(delivery_days), 2)                                      AS avg_delivery_days,
	count(delivery_days)                                              AS delivered_orders
FROM orders
"""

SQL_MONTHLY = """
SELECT d.year_month,
	min(d.month_name) || ' ' || min(d.year)  AS label,
	sum(f.line_revenue)                      AS revenue,
	count(DISTINCT f.order_id)               AS orders,
	round(sum(f.line_revenue) / count(DISTINCT f.order_id), 2) AS avg_order_value
FROM dw.fact_order_line f
JOIN dw.dim_date d USING (date_key)
GROUP BY d.year_month
ORDER BY d.year_month
"""

# Share of each category's revenue that sits on orders that were later refunded
SQL_CATEGORY = """
SELECT c.category_name,
	sum(f.line_revenue)                                                   AS revenue,
	sum(f.line_revenue) FILTER (WHERE f.order_status = 'REFUNDED')        AS refunded_revenue,
	round(100.0 * sum(f.line_revenue) FILTER (WHERE f.order_status = 'REFUNDED')
		/ sum(f.line_revenue), 1)                                         AS refunded_pct,
	count(DISTINCT f.order_id)                                            AS orders,
	count(DISTINCT f.order_id) FILTER (WHERE f.order_status = 'REFUNDED') AS refunded_orders
FROM dw.fact_order_line f
JOIN dw.dim_product p USING (product_key)
JOIN dw.dim_category c USING (category_key)
GROUP BY c.category_name
ORDER BY refunded_pct DESC
"""

# delivery_days is repeated on every line of an order, so average it per order
SQL_DELIVERY = """
WITH orders AS (
	SELECT DISTINCT order_id, carrier_key, shipping_method, delivery_days
	FROM dw.fact_order_line
	WHERE delivery_days IS NOT NULL
)
SELECT k.carrier_name, o.shipping_method,
	round(avg(o.delivery_days), 2) AS avg_days,
	count(*)                       AS delivered_orders
FROM orders o
JOIN dw.dim_carrier k USING (carrier_key)
GROUP BY k.carrier_name, o.shipping_method
ORDER BY k.carrier_name, o.shipping_method
"""

SQL_CARRIER_REFUNDS = """
WITH orders AS (
	SELECT DISTINCT order_id, carrier_key, order_status
	FROM dw.fact_order_line
)
SELECT k.carrier_name,
	count(*)                                                                       AS orders,
	count(*) FILTER (WHERE o.order_status = 'REFUNDED')                            AS refunded_orders,
	round(100.0 * count(*) FILTER (WHERE o.order_status = 'REFUNDED') / count(*), 1) AS refund_rate_pct
FROM orders o
JOIN dw.dim_carrier k USING (carrier_key)
WHERE k.carrier_id IS NOT NULL          -- leave out the "Not shipped" member
GROUP BY k.carrier_name
ORDER BY refund_rate_pct DESC
"""


def fetch(cur, sql):
	cur.execute(sql)
	cols = [c.name for c in cur.description]
	rows = []
	for row in cur.fetchall():
		rows.append({k: (float(v) if isinstance(v, Decimal) else v) for k, v in zip(cols, row, strict=True)})
	return rows


def load_data():
	env = dotenv_values(ENV_FILE)
	url = env.get("DATABASE_URL_UNPOOLED")
	if not url:
		raise SystemExit(f"DATABASE_URL_UNPOOLED is missing. Copy ../.env.example to {ENV_FILE} and fill it in.")
	with psycopg2.connect(url) as conn, conn.cursor() as cur:
		cur.execute("SET default_transaction_read_only = on")
		cur.execute("SELECT max(run_id) FROM dw.etl_run")
		run_id = cur.fetchone()[0]
		data = {
			"kpis": fetch(cur, SQL_KPIS)[0],
			"monthly": fetch(cur, SQL_MONTHLY),
			"category": fetch(cur, SQL_CATEGORY),
			"delivery": fetch(cur, SQL_DELIVERY),
			"carrier_refunds": fetch(cur, SQL_CARRIER_REFUNDS),
		}
	conn.close()
	data["source"] = {
		"etl_run_id": run_id,
		"generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
	}
	return data


# ---------------------------------------------------------------- numbers used in the text

def derive(data):
	"""The specific numbers the explanations and recommendations quote."""
	monthly = data["monthly"]
	cat = data["category"]
	delivery = {(r["carrier_name"], r["shipping_method"]): r for r in data["delivery"]}
	refunds = {r["carrier_name"]: r for r in data["carrier_refunds"]}

	peak = max(monthly, key=lambda r: r["revenue"])
	low = min(monthly, key=lambda r: r["revenue"])
	feb_mar = [r for r in monthly if r["year_month"][5:] in ("02", "03")]
	jun_aug = [r for r in monthly if r["year_month"][5:] in ("06", "07", "08")]
	worst_cat = cat[0]
	best_cat = cat[-1]

	std = {k[0]: v for k, v in delivery.items() if k[1] == "STANDARD"}
	fastest_std = min(std.values(), key=lambda r: r["avg_days"])
	busiest_std = max(std.values(), key=lambda r: r["delivered_orders"])
	worst_refund = max(refunds.values(), key=lambda r: r["refund_rate_pct"])
	best_refund = min(refunds.values(), key=lambda r: r["refund_rate_pct"])

	return {
		"peak_month": peak,
		"low_month": low,
		"feb_mar_revenue": round(sum(r["revenue"] for r in feb_mar), 2),
		"jun_aug_revenue": round(sum(r["revenue"] for r in jun_aug), 2),
		"jun_aug_share_pct": round(100 * sum(r["revenue"] for r in jun_aug) / data["kpis"]["revenue"], 1),
		"worst_category": worst_cat,
		"best_category": best_cat,
		"fastest_standard": fastest_std,
		"busiest_standard": busiest_std,
		"standard_gap_days": round(busiest_std["avg_days"] - fastest_std["avg_days"], 2),
		"worst_refund_carrier": worst_refund,
		"best_refund_carrier": best_refund,
	}


# ---------------------------------------------------------------- charts

def money(v):
	return f"${v:,.0f}"


def base_layout(fig, height=360):
	fig.update_layout(
		height=height,
		margin={"l": 8, "r": 16, "t": 8, "b": 8},
		font={"family": FONT, "size": 13, "color": TEXT_2},
		paper_bgcolor="#ffffff",
		plot_bgcolor="#ffffff",
		hoverlabel={"bgcolor": "#ffffff", "bordercolor": GRID, "font": {"family": FONT, "color": TEXT}},
		showlegend=False,
		bargap=0.35,
	)
	fig.update_xaxes(showgrid=False, linecolor=GRID, ticks="", automargin=True)
	fig.update_yaxes(gridcolor=GRID, zeroline=False, linecolor=GRID, ticks="", automargin=True)
	return fig


def chart_monthly(data, d):
	m = data["monthly"]
	highlight = {d["peak_month"]["year_month"]: BLUE}
	colors = [highlight.get(r["year_month"], "#84b9f3") for r in m]
	fig = go.Figure(go.Bar(
		x=[r["label"][:3] + "<br>" + r["year_month"][:4] for r in m],
		y=[r["revenue"] for r in m],
		marker={"color": colors, "cornerradius": 4},
		customdata=[[r["label"], r["orders"], r["avg_order_value"]] for r in m],
		hovertemplate="<b>%{customdata[0]}</b><br>Revenue $%{y:,.0f}<br>%{customdata[1]} orders"
			"<br>Avg order $%{customdata[2]:,.2f}<extra></extra>",
	))
	p = d["peak_month"]
	fig.add_annotation(
		x=p["label"][:3] + "<br>" + p["year_month"][:4], y=p["revenue"], text=f"<b>{money(p['revenue'])}</b>",
		showarrow=False, yshift=12, font={"color": TEXT, "size": 12},
	)
	base_layout(fig)
	fig.update_xaxes(tickangle=0)
	fig.update_yaxes(tickprefix="$", tickformat=",.0f", title=None)
	return fig


def chart_category(data, d):
	c = list(reversed(data["category"]))          # worst at the top of a horizontal bar chart
	worst = d["worst_category"]["category_name"]
	fig = go.Figure(go.Bar(
		y=[r["category_name"] for r in c],
		x=[r["refunded_pct"] for r in c],
		orientation="h",
		marker={"color": [ORANGE if r["category_name"] == worst else "#84b9f3" for r in c], "cornerradius": 4},
		text=[f"{r['refunded_pct']:.1f}%" for r in c],
		textposition="outside",
		textfont={"color": TEXT},
		cliponaxis=False,
		customdata=[[r["revenue"], r["refunded_revenue"], r["refunded_orders"], r["orders"]] for r in c],
		hovertemplate="<b>%{y}</b><br>%{x:.1f}% of revenue refunded<br>$%{customdata[1]:,.0f} of "
			"$%{customdata[0]:,.0f}<br>%{customdata[2]} of %{customdata[3]} orders refunded<extra></extra>",
	))
	base_layout(fig)
	fig.update_xaxes(ticksuffix="%", showgrid=True, gridcolor=GRID, range=[0, max(r["refunded_pct"] for r in c) * 1.2])
	fig.update_yaxes(showgrid=False)
	return fig


def chart_delivery(data):
	methods = [("STANDARD", "Standard", BLUE), ("EXPRESS", "Express", ORANGE), ("PRIORITY", "Priority", AQUA)]
	carriers = sorted({r["carrier_name"] for r in data["delivery"]})
	lookup = {(r["carrier_name"], r["shipping_method"]): r for r in data["delivery"]}
	# slowest standard carrier at the top
	carriers.sort(key=lambda k: lookup[(k, "STANDARD")]["avg_days"])
	fig = go.Figure()
	for code, name, color in reversed(methods):
		rows = [lookup[(k, code)] for k in carriers]
		fig.add_bar(
			name=name,
			y=carriers,
			x=[r["avg_days"] for r in rows],
			orientation="h",
			marker={"color": color, "cornerradius": 4, "line": {"color": "#ffffff", "width": 2}},
			customdata=[[name, r["delivered_orders"]] for r in rows],
			hovertemplate="<b>%{y}, %{customdata[0]}</b><br>%{x:.2f} days on average"
				"<br>%{customdata[1]} delivered orders<extra></extra>",
		)
	base_layout(fig, height=380)
	fig.update_layout(
		barmode="group", bargap=0.25, bargroupgap=0.05, showlegend=True,
		legend={"orientation": "h", "y": 1.08, "x": 0, "traceorder": "reversed", "font": {"color": TEXT}},
		margin={"l": 8, "r": 16, "t": 36, "b": 8},
	)
	fig.update_xaxes(showgrid=True, gridcolor=GRID, title={"text": "Average days from shipped to delivered", "font": {"size": 12}})
	fig.update_yaxes(showgrid=False)
	return fig


def chart_carrier_refunds(data, d):
	c = list(reversed(data["carrier_refunds"]))
	worst = d["worst_refund_carrier"]["carrier_name"]
	avg = data["kpis"]["refund_rate_pct"]
	fig = go.Figure(go.Bar(
		y=[r["carrier_name"] for r in c],
		x=[r["refund_rate_pct"] for r in c],
		orientation="h",
		marker={"color": [ORANGE if r["carrier_name"] == worst else "#84b9f3" for r in c], "cornerradius": 4},
		text=[f"{r['refund_rate_pct']:.1f}%" for r in c],
		textposition="inside",
		insidetextanchor="end",
		textfont={"color": TEXT},
		customdata=[[r["refunded_orders"], r["orders"]] for r in c],
		hovertemplate="<b>%{y}</b><br>%{x:.1f}% of orders refunded<br>%{customdata[0]} of %{customdata[1]} orders"
			"<extra></extra>",
	))
	fig.add_vline(x=avg, line={"color": TEXT_2, "width": 1, "dash": "dot"}, layer="below")
	fig.add_annotation(
		x=avg, y=1, yref="paper", text=f"All orders {avg:.1f}%", showarrow=False, xanchor="left", xshift=4,
		yshift=6, font={"size": 12, "color": TEXT_2},
	)
	base_layout(fig, height=300)
	fig.update_layout(margin={"l": 8, "r": 16, "t": 28, "b": 8})
	fig.update_xaxes(ticksuffix="%", showgrid=True, gridcolor=GRID, range=[0, max(r["refund_rate_pct"] for r in c) * 1.2])
	fig.update_yaxes(showgrid=False)
	return fig


# ---------------------------------------------------------------- page text

def texts(data, d):
	k = data["kpis"]
	p, lo = d["peak_month"], d["low_month"]
	wc, bc = d["worst_category"], d["best_category"]
	fs, bs = d["fastest_standard"], d["busiest_standard"]
	wr, br = d["worst_refund_carrier"], d["best_refund_carrier"]
	charts = [
		{
			"id": "monthly_revenue",
			"title": "Monthly revenue",
			"kpi": "Revenue and order growth by month",
			"shows": (
				f"Product revenue (before shipping and tax) for each month, by the day payment was confirmed. "
				f"{p['label']} was the best month at {money(p['revenue'])} from {p['orders']} orders; "
				f"{lo['label']} was the weakest at {money(lo['revenue'])}. June to August brought in "
				f"{d['jun_aug_share_pct']}% of the year's revenue."
			),
			"decision": "When to stock up and staff for the summer peak, and when a promotion is needed to lift slow months.",
		},
		{
			"id": "category_refunds",
			"title": "Refunded share of revenue by category",
			"kpi": "Refund rate by product category",
			"shows": (
				f"For each category, the share of its revenue on orders that were later refunded. "
				f"{wc['category_name']} loses {wc['refunded_pct']:.1f}% of its revenue to refunds "
				f"({wc['refunded_orders']} of {wc['orders']} orders), against {bc['refunded_pct']:.1f}% for "
				f"{bc['category_name']}."
			),
			"decision": "Which product lines need better descriptions, sizing guides or a supplier review before we buy more stock.",
		},
		{
			"id": "delivery_time",
			"title": "Delivery time by carrier and shipping method",
			"kpi": "Service response time: average days from shipped to delivered",
			"shows": (
				f"Average delivery time for each carrier and shipping method, counted once per delivered order. "
				f"On Standard shipping, {fs['carrier_name']} averages {fs['avg_days']:.2f} days while "
				f"{bs['carrier_name']}, which carries the most Standard orders ({bs['delivered_orders']}), averages "
				f"{bs['avg_days']:.2f} days."
			),
			"decision": "Which carrier should be the default for each shipping method.",
		},
		{
			"id": "carrier_refunds",
			"title": "Refund rate by carrier",
			"kpi": "Share of paid orders refunded, by carrier",
			"shows": (
				f"The share of each carrier's orders that ended in a refund. {wr['carrier_name']} orders are refunded "
				f"{wr['refund_rate_pct']:.1f}% of the time ({wr['refunded_orders']} of {wr['orders']}), against "
				f"{br['refund_rate_pct']:.1f}% for {br['carrier_name']} and {k['refund_rate_pct']:.1f}% across all orders."
			),
			"decision": "Whether a carrier's damage or late-delivery problems are costing us refunds, as input to the carrier choice.",
		},
	]
	recommendations = [
		(
			f"Make {fs['carrier_name']} the default carrier for Standard shipping.",
			f"Standard orders reach customers in {fs['avg_days']:.2f} days with {fs['carrier_name']} against "
			f"{bs['avg_days']:.2f} days with {bs['carrier_name']}, which handles the most Standard orders: "
			f"{d['standard_gap_days']:.2f} days faster. {fs['carrier_name']} also has the lowest refund rate "
			f"({fs_refund(data, fs['carrier_name']):.1f}%), while {wr['carrier_name']} has the highest "
			f"({wr['refund_rate_pct']:.1f}%), so reduce {wr['carrier_name']} volume first.",
		),
		(
			f"Review {wc['category_name']} before the next reorder.",
			f"{wc['refunded_pct']:.1f}% of {wc['category_name']} revenue is refunded, the highest of any category and "
			f"{wc['refunded_pct'] / bc['refunded_pct']:.1f}x the rate for {bc['category_name']} "
			f"({bc['refunded_pct']:.1f}%). Add a fit and sizing guide to those product pages and check the "
			f"refund reasons with the supplier.",
		),
		(
			"Order summer stock by May and run a promotion in February and March.",
			f"June to August brought in {money(d['jun_aug_revenue'])} ({d['jun_aug_share_pct']}% of revenue), with "
			f"{p['label']} the peak at {money(p['revenue'])}. February and March together brought in only "
			f"{money(d['feb_mar_revenue'])}.",
		),
	]
	return charts, recommendations


def fs_refund(data, carrier):
	return next(r["refund_rate_pct"] for r in data["carrier_refunds"] if r["carrier_name"] == carrier)


# ---------------------------------------------------------------- page

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Aria sales and service dashboard</title>
<script src="https://cdn.plot.ly/plotly-{plotly_js}.min.js"></script>
<style>
	:root {{ --text: {text}; --text-2: {text_2}; --line: {grid}; --bg: #f6f6f4; --card: #ffffff; }}
	* {{ box-sizing: border-box; }}
	body {{ margin: 0; background: var(--bg); color: var(--text); font-family: {font}; line-height: 1.5; }}
	main {{ max-width: 1180px; margin: 0 auto; padding: 40px 24px 64px; }}
	header p {{ color: var(--text-2); margin: 4px 0 0; }}
	h1 {{ font-size: 28px; font-weight: 600; margin: 0; letter-spacing: -0.01em; }}
	h2 {{ font-size: 17px; font-weight: 600; margin: 0 0 2px; }}
	.kpis {{ display: grid; grid-template-columns: repeat(5, 1fr); gap: 12px; margin: 28px 0; }}
	.kpi {{ background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 16px 18px; }}
	.kpi .label {{ font-size: 13px; color: var(--text-2); }}
	.kpi .value {{ font-size: 26px; font-weight: 600; margin-top: 4px; font-variant-numeric: tabular-nums; }}
	.kpi .note {{ font-size: 12px; color: var(--text-2); }}
	.grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
	.card {{ background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 20px 20px 16px; }}
	.card .kpi-name {{ font-size: 13px; color: var(--text-2); margin-bottom: 8px; }}
	.card dl {{ margin: 12px 0 0; font-size: 14px; }}
	.card dt {{ font-weight: 600; margin-top: 8px; }}
	.card dd {{ margin: 0; color: var(--text-2); }}
	.recs {{ margin-top: 16px; }}
	.recs ol {{ margin: 8px 0 0; padding-left: 20px; }}
	.recs li {{ margin-top: 12px; }}
	.recs li span {{ display: block; color: var(--text-2); font-size: 14px; }}
	footer {{ margin-top: 24px; font-size: 12px; color: var(--text-2); }}
	@media (max-width: 900px) {{ .grid {{ grid-template-columns: 1fr; }} .kpis {{ grid-template-columns: repeat(2, 1fr); }} }}
</style>
</head>
<body>
<main>
<header>
	<h1>Aria sales and service dashboard</h1>
	<p>{period}. Paid orders from the Aria data warehouse. All data is synthetic.</p>
</header>
<section class="kpis" id="kpis">{kpi_tiles}</section>
<section class="grid">{cards}</section>
<section class="card recs">
	<h2>Recommendations</h2>
	<ol>{recs}</ol>
</section>
<footer>Built by build_dashboard.py from the dw schema, ETL run {run_id}, {generated}. Hover a bar for its exact values.</footer>
</main>
</body>
</html>
"""


def kpi_tiles(data):
	k = data["kpis"]
	tiles = [
		("Revenue", money(k["revenue"]), "products, before shipping and tax"),
		("Paid orders", f"{k['paid_orders']:,}", "payment captured"),
		("Average order", f"${k['avg_order_value']:,.2f}", "revenue per paid order"),
		("Refund rate", f"{k['refund_rate_pct']:.1f}%", f"{k['refunded_orders']} orders refunded"),
		("Delivery time", f"{k['avg_delivery_days']:.2f} days", f"average of {k['delivered_orders']} delivered orders"),
	]
	return "".join(
		f'<div class="kpi"><div class="label">{a}</div><div class="value">{b}</div><div class="note">{c}</div></div>'
		for a, b, c in tiles
	)


def build(data, write_png):
	d = derive(data)
	charts, recommendations = texts(data, d)
	figs = {
		"monthly_revenue": chart_monthly(data, d),
		"category_refunds": chart_category(data, d),
		"delivery_time": chart_delivery(data),
		"carrier_refunds": chart_carrier_refunds(data, d),
	}
	config = {"displayModeBar": False, "responsive": True}
	cards = []
	for c in charts:
		div = figs[c["id"]].to_html(full_html=False, include_plotlyjs=False, config=config, div_id=c["id"])
		cards.append(
			f'<article class="card"><h2>{html.escape(c["title"])}</h2>'
			f'<div class="kpi-name">{html.escape(c["kpi"])}</div>{div}'
			f'<dl><dt>What it shows</dt><dd>{html.escape(c["shows"])}</dd>'
			f'<dt>Decision it supports</dt><dd>{html.escape(c["decision"])}</dd></dl></article>'
		)
	recs = "".join(f"<li><strong>{html.escape(a)}</strong><span>{html.escape(b)}</span></li>" for a, b in recommendations)
	months = data["monthly"]
	period = f"{months[0]['label']} to {months[-1]['label']}"
	page = PAGE.format(
		plotly_js=plotly_js_version(), text=TEXT, text_2=TEXT_2, grid=GRID, font=FONT,
		period=period, kpi_tiles=kpi_tiles(data), cards="".join(cards), recs=recs,
		run_id=data["source"]["etl_run_id"], generated=data["source"]["generated_utc"],
	)
	(HERE / "dashboard.html").write_text(page, encoding="utf-8")

	numbers = {"source": data["source"], "period": period, **{k: data[k] for k in
		("kpis", "monthly", "category", "delivery", "carrier_refunds")}, "derived": d,
		"charts": charts, "recommendations": [{"action": a, "evidence": b} for a, b in recommendations]}
	(HERE / "dashboard_numbers.json").write_text(json.dumps(numbers, indent="\t", default=str), encoding="utf-8")

	if write_png:
		shots = HERE / "screenshots"
		shots.mkdir(exist_ok=True)
		for i, c in enumerate(charts, start=1):
			fig = figs[c["id"]]
			fig.update_layout(title={"text": f"<b>{c['title']}</b>", "x": 0.01, "font": {"size": 16, "color": TEXT}})
			fig.update_layout(margin={"t": fig.layout.margin.t + 44})
			fig.write_image(shots / f"{i}_{c['id']}.png", width=900, height=(fig.layout.height or 360) + 44, scale=2)
	return page


def plotly_js_version():
	from plotly.offline import get_plotlyjs_version
	return get_plotlyjs_version()


def main():
	parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	parser.add_argument("--no-png", action="store_true", help="skip writing the chart screenshots")
	args = parser.parse_args()
	data = load_data()
	build(data, write_png=not args.no_png)
	print(f"Wrote {HERE / 'dashboard.html'} and dashboard_numbers.json (ETL run {data['source']['etl_run_id']})")
	if not args.no_png:
		print(f"Wrote screenshots to {HERE / 'screenshots'}")


if __name__ == "__main__":
	main()
