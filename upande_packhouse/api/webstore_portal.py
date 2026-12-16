# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""What upande_webstore's customer portal shows of the packhouse: how far each delivery day's orders are packed."""

from collections import defaultdict

import frappe
from frappe.utils import add_days, flt, today

#: Delivery days shown: from this many days back (an order delivered yesterday may still be on its way)
DAYS_BACK = 1


def packing_progress(customer):
	"""upande_webstore's `webstore_packing_progress` hook: [{delivery_date, orders, ordered, packed, pct}] for the
	customer's open orders, by delivery date -- stems packed (the packhouse's own count, as Order Analysis reads it)
	of stems ordered."""
	from upande_packhouse.api.v2.core import pipeline

	if not customer:
		return []
	sos = frappe.get_all(
		"Sales Order",
		filters={
			"customer": customer,
			"docstatus": 1,
			"status": ("not in", ("Completed", "Closed", "Cancelled")),
			"delivery_date": (">=", add_days(today(), -DAYS_BACK)),
		},
		pluck="name",
	)
	if not sos:
		return []
	lines = pipeline.fetch_lines(sales_orders=sos, business_unit=None)
	pipeline.attach_pipeline(lines)
	days = defaultdict(lambda: {"orders": set(), "ordered": 0.0, "packed": 0.0})
	for ln in lines:
		day = days[str(ln.delivery_date)]
		day["orders"].add(ln.parent)
		day["ordered"] += flt(ln.ordered_stems)
		day["packed"] += min(flt(ln.packed_stems), flt(ln.ordered_stems))
	out = []
	for date in sorted(days):
		d = days[date]
		out.append(
			{
				"delivery_date": date,
				"orders": len(d["orders"]),
				"ordered": round(d["ordered"]),
				"packed": round(d["packed"]),
				"pct": round(100 * d["packed"] / d["ordered"]) if d["ordered"] else 0,
			}
		)
	return out


def packing_board(customer, delivery_date):
	"""upande_webstore's `webstore_packing_board` hook: the customer's orders for one delivery day as the packhouse
	packs them -- each order's varieties (stems ordered, stems packed on its Farm Pack Lists) and its packed boxes, a
	box holding one variety being mono and more than one mixed. Read only."""
	from upande_packhouse.api.v2.core import pipeline

	if not (customer and delivery_date):
		return []
	sos = frappe.get_all(
		"Sales Order",
		filters={
			"customer": customer,
			"docstatus": 1,
			"status": ("not in", ("Closed", "Cancelled")),
			"delivery_date": delivery_date,
		},
		fields=["name", "customer", "customer_name", "delivery_date"],
		order_by="name asc",
	)
	if not sos:
		return []
	lines = pipeline.fetch_lines(sales_orders=[so.name for so in sos], business_unit=None)
	opls = pipeline.attach_pipeline(lines)
	# a pick list's boxes, from its Farm Pack Lists: box -> {variety: stems}
	opl_order = {}
	for ln in lines:
		for opl in ln.opls or []:
			opl_order[opl] = ln.parent
	box_rows = defaultdict(lambda: defaultdict(float))
	names = {}
	if opls:
		for r in frappe.db.sql(
			"""SELECT fpl.order_pick_list AS opl, fpi.box_id, fpi.item_code, fpi.stock_qty
			FROM `tabFarm Packlist Item` fpi
			INNER JOIN `tabFarm Pack List` fpl ON fpl.name = fpi.parent
			WHERE fpl.docstatus < 2 AND fpl.order_pick_list IN %(o)s
			ORDER BY fpl.creation, fpi.idx""",
			{"o": list(opls)},
			as_dict=True,
		):
			order = opl_order.get(r.opl)
			if not order:
				continue
			box_rows[(order, r.opl, pipeline._box_no(r.box_id) or 1)][r.item_code] += flt(r.stock_qty)
	by_order = defaultdict(list)
	for ln in lines:
		by_order[ln.parent].append(ln)
	out = []
	for so in sos:
		varieties = defaultdict(lambda: {"ordered": 0.0, "packed": 0.0})
		for ln in by_order[so.name]:
			v = varieties[ln.item_code]
			v["item_code"] = ln.item_code
			v["item_name"] = ln.item_name or ln.item_code
			names.setdefault(ln.item_code, v["item_name"])
			v["ordered"] += flt(ln.ordered_stems)
			v["packed"] += min(flt(ln.packed_stems), flt(ln.ordered_stems))
		rows = [
			{**v, "ordered": round(v["ordered"]), "packed": round(v["packed"])} for v in varieties.values()
		]
		boxes = []
		for (order, _opl, _box), contents in box_rows.items():
			if order != so.name:
				continue
			items = [
				{"item_name": names.get(code, code), "stems": round(stems)}
				for code, stems in contents.items()
			]
			boxes.append(
				{
					"box_no": len(boxes) + 1,
					"box_kind": "Mono" if len(items) == 1 else "Mixed",
					"total_stems": sum(i["stems"] for i in items),
					"items": items,
				}
			)
		ordered = sum(r["ordered"] for r in rows)
		packed = sum(r["packed"] for r in rows)
		out.append(
			{
				**so,
				"varieties": rows,
				"boxes": boxes,
				"ordered": ordered,
				"packed": packed,
				"pct": round(100 * packed / ordered) if ordered else 0,
				"mono": sum(1 for b in boxes if b["box_kind"] == "Mono"),
				"mixed": sum(1 for b in boxes if b["box_kind"] == "Mixed"),
			}
		)
	return out
