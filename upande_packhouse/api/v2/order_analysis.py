# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt

"""Order Analysis v2 (www/order-analysis-v2.html): per variety and stem length, for the delivery dates picked --
what is ordered, what is on the shelves, what Allocation Planning planned and what was allocated to pick lists.

Sources (the same numbers the other pages show, merged by variety and length)
    Demand, planned, allocated   Orders & Workflow's order lines (orders_workflow.get_orders_workflow): ordered
                                 stems, plan stems (Allocation Planning) and picked stems (on pick lists).
    On shelf                     Avails (avails.get_avails): stems on shelves at the farms in scope.
"""

from typing import Any

import frappe

from upande_packhouse.api.v2 import avails as avails_mod
from upande_packhouse.api.v2 import orders_workflow


@frappe.whitelist()
def get_order_analysis(
	from_date: Any = None, to_date: Any = None, region: Any = None, farm: Any = None, crop: Any = None
):
	"""Rows per (variety, length) with demand, planned, allocated and on-shelf stems, plus totals."""
	from_date = from_date or frappe.utils.today()
	to_date = to_date or from_date
	if from_date > to_date:
		from_date, to_date = to_date, from_date

	cells = {}

	def cell(variety, length):
		key = (variety or "", length or "")
		if key not in cells:
			cells[key] = {
				"variety": key[0],
				"length": key[1],
				"demand": 0.0,
				"planned": 0.0,
				"allocated": 0.0,
				"on_shelf": 0.0,
				"orders": set(),
				"lines": 0,
			}
		return cells[key]

	ow = orders_workflow.get_orders_workflow(from_date=from_date, to_date=to_date, region=region, farm=farm)
	for section in ow.get("sections") or []:
		for r in section.get("rows") or []:
			if not r.get("soi"):
				continue
			c = cell(r.get("variety"), r.get("length"))
			# an order line split over several pick lists repeats its ordered stems: counted on its primary row
			if r.get("primary") is not False:
				c["demand"] += frappe.utils.flt(r.get("ordered_stems"))
				c["lines"] += 1
				if r.get("sales_order"):
					c["orders"].add(r["sales_order"])
			c["planned"] += frappe.utils.flt(r.get("plan_stems"))
			c["allocated"] += frappe.utils.flt(r.get("picked_stems"))

	av = avails_mod.get_avails(from_date=from_date, to_date=to_date, region=region, farm=farm, crop=crop)
	for row in av.get("rows") or []:
		for c_av in row.get("cells") or []:
			c = cell(c_av.get("variety") or row.get("variety"), c_av.get("length"))
			c["on_shelf"] += frappe.utils.flt(c_av.get("stems"))

	rows = []
	for c in cells.values():
		if not (c["demand"] or c["planned"] or c["allocated"]):
			continue  # stock nobody ordered: Avails shows it
		c["order_ids"] = sorted(c["orders"])  # the Variety view counts an order on several lengths once
		c["orders"] = len(c["orders"])
		c["short"] = max(0.0, c["demand"] - c["allocated"])
		c["shelf_short"] = max(0.0, c["demand"] - c["allocated"] - c["on_shelf"])
		rows.append(c)
	rows.sort(key=lambda c: (c["variety"].lower(), _length_key(c["length"])))

	totals = {
		k: sum(c[k] for c in rows)
		for k in ("demand", "planned", "allocated", "on_shelf", "short", "shelf_short")
	}
	totals["varieties"] = len({c["variety"] for c in rows})
	totals["lines"] = sum(c["lines"] for c in rows)
	return {
		"success": True,
		"from_date": str(from_date),
		"to_date": str(to_date),
		"rows": rows,
		"totals": totals,
		"farms": av.get("farms"),
		"colours": av.get("colours") or {},
	}


def _length_key(length):
	digits = "".join(ch for ch in str(length or "") if ch.isdigit())
	return int(digits) if digits else 0
