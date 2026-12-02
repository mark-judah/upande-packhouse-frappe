# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Sea freight truck loads for Bucket Logistics v2 (remote-transfer-v2?tab=logistics).

Reads Sea Freight Transfer rows: the ones loaded or arrived on the day, and every
bucket still Loaded (on the road) whatever its day. Reads only: nothing here writes.
"""

import frappe
from frappe.utils import get_fullname, getdate, today


@frappe.whitelist(methods=["GET"])
def get_sea_freight_transfers(date: str | None = None):
	day = str(getdate(date or today()))
	order_name = (
		"COALESCE(NULLIF(so.custom_order_name, ''), sft.sales_order)"
		if frappe.db.has_column("Sales Order", "custom_order_name")
		else "sft.sales_order"
	)
	# nosemgrep: frappe-sql-format-injection -- `order_name` is fixed SQL; the day is bound
	rows = frappe.db.sql(
		f"""
		SELECT sft.name, sft.bucket_id AS bucket, sft.status, sft.sales_order,
			{order_name} AS order_name, sft.variety, sft.stems,
			sft.from_farm, sft.to_farm, sft.loaded_at, sft.loaded_by,
			sft.arrived_at, sft.arrived_by
		FROM `tabSea Freight Transfer` sft
		LEFT JOIN `tabSales Order` so ON so.name = sft.sales_order
		WHERE sft.status = 'Loaded'
			OR DATE(sft.loaded_at) = %(day)s
			OR DATE(sft.arrived_at) = %(day)s
		ORDER BY sft.from_farm, sft.to_farm, sft.loaded_at, sft.bucket_id
		""",
		{"day": day},
		as_dict=True,
	)

	names = {}

	def who(user):
		if not user:
			return ""
		if user not in names:
			names[user] = get_fullname(user)
		return names[user]

	routes, keys = {}, []
	totals = {"loaded_buckets": 0, "loaded_stems": 0, "arrived_buckets": 0, "arrived_stems": 0}
	for r in rows:
		r.stems = float(r.stems or 0)
		r.loaded_at = str(r.loaded_at) if r.loaded_at else ""
		r.arrived_at = str(r.arrived_at) if r.arrived_at else ""
		r.loaded_by_name = who(r.loaded_by)
		r.arrived_by_name = who(r.arrived_by)
		key = (r.from_farm or "", r.to_farm or "")
		if key not in routes:
			routes[key] = {
				"from_farm": key[0],
				"to_farm": key[1],
				"loaded_buckets": 0,
				"loaded_stems": 0,
				"arrived_buckets": 0,
				"arrived_stems": 0,
			}
			keys.append(key)
		state = "arrived" if r.status == "Arrived" else "loaded"
		for target in (routes[key], totals):
			target[state + "_buckets"] += 1
			target[state + "_stems"] += r.stems

	return {"date": day, "routes": [routes[k] for k in keys], "totals": totals, "rows": rows}
