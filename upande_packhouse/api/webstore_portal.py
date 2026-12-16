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
