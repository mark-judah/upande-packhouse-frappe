# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Production vs Sales (www/production-vs-sales-v2.html): per flower variety, its stems along the way -- harvested,
received, quarantined, shelved, sold -- the revenue they made, and production and revenue per square metre.

- harvested: submitted Harvesting Stock Entries, by posting date (core/harvest's definition)
- received: submitted Receiving, Late Receipt and Receiving Quarantined Stock Entries, by posting date
- quarantine: submitted Receiving Quarantined Stock Entries, by posting date
- shelved: Shelving Log, each bucket's first shelving for a harvest, by shelving date
- sold / revenue: submitted Sales Orders, by delivery date; revenue in USD, from company currency at the USD rate
  of the range's last day
- area: the variety's planted m2 across greenhouses (upande_production's Greenhouse Variety)

A year of these is a big read, so they are summed a month at a time: a past month is kept a day (warmed each
night), the current month two hours (re-read every hour), part months of a custom range two hours.
"""

from collections import defaultdict
from datetime import date

import frappe
from frappe.utils import add_days, add_months, date_diff, flt, get_first_day, get_last_day, getdate, nowdate

from upande_packhouse.api.v2.core import rose as rose_core

QUARANTINE_TYPE = "Receiving Quarantined"
RECEIVED_TYPES = ("Receiving", "Late Receipt", QUARANTINE_TYPE)
STAGES = ("harvested", "received", "quarantine", "shelved")
#: a harvest's first shelving is looked for this far before the month (a bucket's cycle is far shorter)
SHELF_LOOKBACK_DAYS = 30
REVENUE_CURRENCY = "USD"
FLOWERS_ROOT = "Cut Flowers"
CACHE_KEY = "upande_packhouse:pvs_stages"
PAST_MONTH_TTL = 24 * 3600
RECENT_TTL = 2 * 3600


@frappe.whitelist()
def get_production_vs_sales(date_from: str | None = None, date_to: str | None = None):
	date_to = getdate(date_to or nowdate())
	date_from = getdate(date_from or get_first_day(date_to))
	if date_from > date_to:
		return {"success": False, "error": "The start date is after the end date."}
	days = date_diff(date_to, date_from) + 1

	flowers = set(_flower_items())
	stages = _stages(date_from, date_to)
	received = stages["received"]
	sold, revenue = _sales(date_from, date_to)
	area = _area()

	codes = {c for c in flowers if sold.get(c) or any(stages[k].get(c) for k in STAGES)}
	items = {
		i.name: i
		for i in frappe.get_all(
			"Item", filters={"name": ["in", list(codes) or [""]]}, fields=["name", "item_name", "item_group"]
		)
	}
	rows = []
	for code in codes:
		item = items[code]
		stems_in, stems_out, money, m2 = (
			received.get(code, 0.0),
			sold.get(code, 0.0),
			revenue.get(code, 0.0),
			area.get(code, 0.0),
		)
		rows.append(
			{
				"class": _class_of(item.item_group),
				"item_code": code,
				"variety": item.item_name or code,
				"harvested": round(stages["harvested"].get(code, 0.0)),
				"received": round(stems_in),
				"quarantine": round(stages["quarantine"].get(code, 0.0)),
				"shelved": round(stages["shelved"].get(code, 0.0)),
				"sold": round(stems_out),
				"sold_ratio": (stems_out / stems_in) if stems_in else None,
				"price_per_stem": (money / stems_out) if stems_out else None,
				"revenue": round(money, 2),
				"production_per_sqm": (stems_in / m2) if m2 else None,
				"revenue_per_sqm": (money / m2) if m2 else None,
				"area_sqm": round(m2, 1),
			}
		)
	rows.sort(key=lambda r: -r["revenue"])
	return {
		"success": True,
		"rows": rows,
		"days": days,
		"currency": REVENUE_CURRENCY,
		"date_from": str(date_from),
		"date_to": str(date_to),
	}


def _flower_items():
	"""Every Item under Cut Flowers (roses, Gypsophilla, fillers)."""
	groups = rose_core._subtree(FLOWERS_ROOT)
	if not groups:
		return []
	return frappe.get_all("Item", filters={"item_group": ["in", groups]}, pluck="name")


# ----------------------------------------------------------------------------------------------- stages


def _stages(date_from, date_to):
	"""{stage: {item: stems}} over the range, summed from month pieces."""
	total = {stage: defaultdict(float) for stage in STAGES}
	for start, end in _pieces(date_from, date_to):
		for stage, by_item in _stage_piece(start, end).items():
			for item, stems in by_item.items():
				total[stage][item] += stems
	return total


def _pieces(date_from, date_to):
	"""The range cut at month ends: [(start, end)]."""
	out, start = [], date_from
	while start <= date_to:
		end = min(getdate(get_last_day(start)), date_to)
		out.append((start, end))
		start = add_days(end, 1)
	return out


def _stage_piece(start, end):
	whole_month = start == getdate(get_first_day(start)) and end == getdate(get_last_day(start))
	past = end < getdate(get_first_day(nowdate()))
	key = f"{CACHE_KEY}:{start}:{end}"
	cached = frappe.cache.get_value(key)
	if cached is not None:
		return cached
	frappe.db.sql("SET SESSION SQL_BIG_SELECTS = 1")
	stems = {
		"harvested": _read_harvested(start, end),
		**_read_received(start, end),
		"shelved": _read_shelved(start, end),
	}
	frappe.cache.set_value(
		key, stems, expires_in_sec=PAST_MONTH_TTL if (whole_month and past) else RECENT_TTL
	)
	return stems


def _read_harvested(start, end):
	from upande_packhouse.api.v2.core import harvest

	return {r["item_code"]: flt(r["stems"]) for r in harvest.harvest(date_from=start, date_to=end)}


def _read_received(start, end):
	"""{"received": {item: stems}, "quarantine": {item: stems}}: a quarantined receipt is received too."""
	received, quarantine = defaultdict(float), defaultdict(float)
	for item, entry_type, stems in frappe.db.sql(
		"""SELECT STRAIGHT_JOIN sed.item_code, se.stock_entry_type, SUM(sed.transfer_qty)
		FROM `tabStock Entry` se FORCE INDEX (stock_entry_type_docstatus_posting_date_index)
		INNER JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.stock_entry_type IN %(types)s AND se.docstatus = 1 AND se.posting_date BETWEEN %(f)s AND %(t)s
		GROUP BY sed.item_code, se.stock_entry_type""",
		{"types": RECEIVED_TYPES, "f": start, "t": end},
	):
		received[item] += flt(stems)
		if entry_type == QUARANTINE_TYPE:
			quarantine[item] += flt(stems)
	return {"received": dict(received), "quarantine": dict(quarantine)}


def _read_shelved(start, end):
	"""Stems shelved: each bucket's first shelving for a harvest (Shelving Log's bucket + harvest date), so a move
	between shelves or a remote transfer is not counted again, nor a cycle that began the month before."""
	if not frappe.db.exists("DocType", "Shelving Log"):
		return {}
	out = defaultdict(float)
	for variety, stems in frappe.db.sql(
		"""SELECT variety, SUM(stem_qty) FROM (
			SELECT sl.variety, sl.stem_qty, sl.shelved_on,
				ROW_NUMBER() OVER (PARTITION BY sl.bucket_id, sl.harvest_date ORDER BY sl.shelved_on) AS n
			FROM `tabShelving Log` sl
			WHERE sl.shelved_on BETWEEN %(back)s AND %(t)s AND IFNULL(sl.bucket_id, '') != ''
		) cycles WHERE n = 1 AND shelved_on >= %(f)s GROUP BY variety""",
		{
			"back": f"{add_days(start, -SHELF_LOOKBACK_DAYS)} 00:00:00",
			"f": f"{start} 00:00:00",
			"t": f"{end} 23:59:59",
		},
	):
		if variety:
			out[variety] += flt(stems)
	return dict(out)


def warm_received():
	"""Daily: this year's past months read ahead, so the page opens on year to date at once."""
	today = getdate(nowdate())
	month = date(today.year, 1, 1)
	while month < getdate(get_first_day(today)):
		_stage_piece(month, getdate(get_last_day(month)))
		month = getdate(add_months(month, 1))
	warm_current_month()


def warm_current_month():
	"""Hourly: this month so far read again, so the page shows the last hour's harvest and receiving at once."""
	today = getdate(nowdate())
	start = getdate(get_first_day(today))
	for end in {today, getdate(get_last_day(today))}:
		frappe.cache.delete_value(f"{CACHE_KEY}:{start}:{end}")
		_stage_piece(start, end)


# ----------------------------------------------------------------------------------------------- sales


def _sales(date_from, date_to):
	"""({item: stems sold}, {item: revenue in USD}) from submitted Sales Orders delivered in the range."""
	rows = frappe.db.sql(
		"""SELECT STRAIGHT_JOIN soi.item_code, so.company, SUM(soi.stock_qty) AS stems, SUM(soi.base_net_amount) AS base
		FROM `tabSales Order` so
		INNER JOIN `tabSales Order Item` soi ON soi.parent = so.name
		WHERE so.docstatus = 1 AND so.delivery_date BETWEEN %(f)s AND %(t)s
		GROUP BY soi.item_code, so.company""",
		{"f": date_from, "t": date_to},
		as_dict=True,
	)
	sold, revenue, rates = defaultdict(float), defaultdict(float), {}
	for r in rows:
		if r.company not in rates:
			rates[r.company] = _usd_rate(r.company, date_to)
		sold[r.item_code] += flt(r.stems)
		if rates[r.company]:
			revenue[r.item_code] += flt(r.base) / rates[r.company]
	return sold, revenue


def _usd_rate(company, on):
	"""Company currency per USD on `on`; 1 when the company keeps its books in USD."""
	currency = frappe.get_cached_value("Company", company, "default_currency")
	if not currency or currency == REVENUE_CURRENCY:
		return 1.0
	from erpnext.setup.utils import get_exchange_rate

	return flt(get_exchange_rate(REVENUE_CURRENCY, currency, on))


# ----------------------------------------------------------------------------------------------- area


def _area():
	"""{variety: planted m2} across greenhouses; empty without upande_production."""
	if not frappe.db.exists("DocType", "Greenhouse Variety"):
		return {}
	return {
		variety: flt(m2)
		for variety, m2 in frappe.db.sql(
			"""SELECT variety, SUM(area_m2) FROM `tabGreenhouse Variety`
			WHERE parenttype = 'Greenhouse' AND IFNULL(variety, '') != '' GROUP BY variety"""
		)
	}


def _class_of(item_group):
	"""Standard Roses / Spray Roses, else the group just under Cut Flowers (Gypsophilla, Fillers ...)."""
	kind = rose_core.rose_type(item_group) if item_group else None
	if kind:
		return rose_core.ROOTS[kind]
	group = item_group
	while group:
		parent = frappe.get_cached_value("Item Group", group, "parent_item_group")
		if not parent or parent in (FLOWERS_ROOT, "All Item Groups"):
			return group
		group = parent
	return item_group or ""


# ----------------------------------------------------------------------------------------------- buckets

BUCKET_LIMIT = 500


@frappe.whitelist()
def get_stage_buckets(stage: str, item_code: str, date_from: str, date_to: str):
	"""One variety's buckets at one stage over the range, as the tiles count them: [{bucket, date, farm, stems, ...}],
	newest first, at most BUCKET_LIMIT (with the full count)."""
	date_from, date_to = getdate(date_from), getdate(date_to)
	reader = {
		"harvested": lambda: _entry_buckets(("Harvesting",), item_code, date_from, date_to),
		"received": lambda: _entry_buckets(RECEIVED_TYPES, item_code, date_from, date_to),
		"quarantine": lambda: _entry_buckets((QUARANTINE_TYPE,), item_code, date_from, date_to),
		"shelved": lambda: _shelved_buckets(item_code, date_from, date_to),
		"sold": lambda: _sold_buckets(item_code, date_from, date_to),
	}.get(stage)
	if not reader:
		return {"success": False, "error": "Unknown stage."}
	frappe.db.sql("SET SESSION SQL_BIG_SELECTS = 1")
	rows = reader()
	return {
		"success": True,
		"rows": rows[:BUCKET_LIMIT],
		"total": len(rows),
		"truncated": len(rows) > BUCKET_LIMIT,
	}


def _entry_buckets(types, item_code, date_from, date_to):
	return frappe.db.sql(
		"""SELECT STRAIGHT_JOIN COALESCE(NULLIF(sed.custom_bucket_id, ''), se.custom_bucket_id) AS bucket,
			se.posting_date AS date, se.farm, se.stock_entry_type AS entry_type, se.name AS entry,
			SUM(sed.transfer_qty) AS stems
		FROM `tabStock Entry` se FORCE INDEX (stock_entry_type_docstatus_posting_date_index)
		INNER JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.stock_entry_type IN %(types)s AND se.docstatus = 1 AND se.posting_date BETWEEN %(f)s AND %(t)s
			AND sed.item_code = %(item)s
		GROUP BY se.name, bucket
		ORDER BY se.posting_date DESC, se.posting_time DESC""",
		{"types": tuple(types), "f": date_from, "t": date_to, "item": item_code},
		as_dict=True,
	)


def _shelved_buckets(item_code, date_from, date_to):
	if not frappe.db.exists("DocType", "Shelving Log"):
		return []
	return frappe.db.sql(
		"""SELECT bucket_id AS bucket, DATE(shelved_on) AS date, farm, shelf, harvest_date, stem_qty AS stems,
			shelved_by
		FROM (
			SELECT sl.*, ROW_NUMBER() OVER (PARTITION BY sl.bucket_id, sl.harvest_date ORDER BY sl.shelved_on) AS n
			FROM `tabShelving Log` sl
			WHERE sl.shelved_on BETWEEN %(back)s AND %(t)s AND IFNULL(sl.bucket_id, '') != ''
				AND sl.variety = %(item)s
		) cycles WHERE n = 1 AND shelved_on >= %(f)s
		ORDER BY shelved_on DESC""",
		{
			"back": f"{add_days(date_from, -SHELF_LOOKBACK_DAYS)} 00:00:00",
			"f": f"{date_from} 00:00:00",
			"t": f"{date_to} 23:59:59",
			"item": item_code,
		},
		as_dict=True,
	)


def _sold_buckets(item_code, date_from, date_to):
	"""The buckets picked for the variety's lines on orders delivered in the range (their pick lists), with whether
	each was issued and packed. A Farm Pack List row has no bucket, so a pick list's packed stems of the variety go to
	its issued buckets in pick order: a bucket is packed once those stems cover it."""
	rows = frappe.db.sql(
		"""SELECT pli.bucket, so.delivery_date AS date, o.farm, so.name AS sales_order, so.customer_name AS customer,
			pli.parent AS opl, MIN(pli.idx) AS idx,
			SUM(pli.stock_qty) AS stems, MAX(IF(pli.issued = 1 OR pli.issued_offline = 1, 1, 0)) AS issued
		FROM `tabSales Order` so
		INNER JOIN `tabSales Order Item` soi ON soi.parent = so.name AND soi.item_code = %(item)s
		INNER JOIN `tabPick List Item` pli ON pli.sales_order_item = soi.name
		INNER JOIN `tabOrder Pick List` o ON o.name = pli.parent AND o.docstatus < 2
		WHERE so.docstatus = 1 AND so.delivery_date BETWEEN %(f)s AND %(t)s AND IFNULL(pli.bucket, '') != ''
		GROUP BY pli.bucket, so.name, pli.parent
		ORDER BY so.delivery_date DESC, so.name""",
		{"f": date_from, "t": date_to, "item": item_code},
		as_dict=True,
	)
	opls = tuple({r.opl for r in rows})
	packed = defaultdict(float)
	if opls:
		for opl, stems in frappe.db.sql(
			"""SELECT fpl.order_pick_list, SUM(fpi.stock_qty)
			FROM `tabFarm Packlist Item` fpi
			INNER JOIN `tabFarm Pack List` fpl ON fpl.name = fpi.parent
			WHERE fpl.docstatus < 2 AND fpl.order_pick_list IN %(o)s AND fpi.item_code = %(item)s
			GROUP BY fpl.order_pick_list""",
			{"o": opls, "item": item_code},
		):
			packed[opl] += flt(stems)
	for r in sorted(rows, key=lambda r: (r.opl, -r.issued, r.idx)):
		left = packed[r.opl]
		r.packed = 1 if r.issued and left >= flt(r.stems) - 0.5 else 0
		if r.issued:
			packed[r.opl] = max(left - flt(r.stems), 0)
	for r in rows:
		r.pop("idx", None)
	return rows
