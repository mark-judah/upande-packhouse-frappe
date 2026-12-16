# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Remote Transfers — Bucket Analytics tab: the buckets requested from the remote farms
# for one delivery date, as they stand when the page is viewed, per variety and per farm.
# The buckets are the ones Bucket Logistics counts (getBucketLogistics): pick rows flagged
# for transfer whose stock is not already at their order's sales farm.

import frappe

from upande_packhouse.api.remote_transfer.bucket_logistics import BKT, FARM_EXPR, transfer_cond


def _where(delivery_date, farm=None, kind=None):
	from upande_packhouse.api.remote_transfer.transfer_scheduling import not_at_hub_sql

	conds = [
		"opl.docstatus < 2",
		"pli.parenttype = 'Order Pick List'",
		"so.delivery_date = %(d)s",
		transfer_cond(),
		not_at_hub_sql(FARM_EXPR),
	]
	params = {"d": delivery_date}
	if farm:
		conds.append(FARM_EXPR + " = %(farm)s")
		params["farm"] = farm
	if kind in ("export", "qualityb") and frappe.db.has_column("Order Pick List", "quality_b"):
		conds.append("IFNULL(opl.quality_b, 0) = " + ("1" if kind == "qualityb" else "0"))
	return " AND ".join(conds), params


_FROM = """
	FROM `tabPick List Item` pli
	JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
	JOIN `tabSales Order` so ON so.name = opl.sales_order
"""


@frappe.whitelist()
def get_bucket_analytics(delivery_date=None, farm=None, kind=None):
	"""Buckets requested for `delivery_date` (default tomorrow): totals, per variety, per farm."""
	delivery_date = delivery_date or frappe.utils.add_days(frappe.utils.today(), 1)
	where, params = _where(delivery_date, farm, kind)

	totals = frappe.db.sql(
		"SELECT COUNT(DISTINCT " + BKT + ") AS buckets, IFNULL(SUM(pli.stock_qty), 0) AS stems,"
		" COUNT(DISTINCT pli.item_code) AS varieties, COUNT(DISTINCT opl.name) AS orders,"
		" COUNT(DISTINCT " + FARM_EXPR + ") AS farms" + _FROM + " WHERE " + where,
		params,
		as_dict=True,
	)[0]

	varieties = frappe.db.sql(
		"SELECT pli.item_code AS variety, COUNT(DISTINCT " + BKT + ") AS buckets,"
		" IFNULL(SUM(pli.stock_qty), 0) AS stems, COUNT(DISTINCT opl.name) AS orders,"
		" GROUP_CONCAT(DISTINCT "
		+ FARM_EXPR
		+ " ORDER BY 1 SEPARATOR ', ') AS farms"
		+ _FROM
		+ " WHERE "
		+ where
		+ " GROUP BY pli.item_code ORDER BY buckets DESC, pli.item_code",
		params,
		as_dict=True,
	)

	farms = frappe.db.sql(
		"SELECT " + FARM_EXPR + " AS farm, COUNT(DISTINCT " + BKT + ") AS buckets,"
		" IFNULL(SUM(pli.stock_qty), 0) AS stems, COUNT(DISTINCT pli.item_code) AS varieties"
		+ _FROM
		+ " WHERE "
		+ where
		+ " GROUP BY 1 ORDER BY buckets DESC, 1",
		params,
		as_dict=True,
	)

	def ints(row, keys):
		for k in keys:
			row[k] = int(row.get(k) or 0)
		return row

	return {
		"delivery_date": str(delivery_date),
		"as_of": str(frappe.utils.now_datetime().replace(microsecond=0)),
		"totals": ints(dict(totals), ("buckets", "stems", "varieties", "orders", "farms")),
		"varieties": [ints(dict(r), ("buckets", "stems", "orders")) for r in varieties],
		"farms": [ints(dict(r), ("buckets", "stems", "varieties")) for r in farms],
	}


@frappe.whitelist()
def get_bucket_analytics_buckets(delivery_date=None, farm=None, variety=None, kind=None):
	"""The requested buckets behind a By farm / By variety row: each bucket with its stems."""
	delivery_date = delivery_date or frappe.utils.add_days(frappe.utils.today(), 1)
	where, params = _where(delivery_date, farm, kind)
	if variety:
		where += " AND pli.item_code = %(variety)s"
		params["variety"] = variety
	rows = frappe.db.sql(
		"SELECT " + BKT + " AS bucket, " + FARM_EXPR + " AS farm,"
		" GROUP_CONCAT(DISTINCT pli.item_code ORDER BY pli.item_code SEPARATOR ', ') AS variety,"
		" IFNULL(SUM(pli.stock_qty), 0) AS stems,"
		" GROUP_CONCAT(DISTINCT COALESCE(NULLIF(opl.order_name, ''), opl.name) ORDER BY 1 SEPARATOR ', ') AS orders,"
		" MAX(IFNULL(pli.issued, 0) = 1 OR IFNULL(pli.custom_ready_for_packing, 0) = 1) AS ready,"
		" MAX(IFNULL(pli.shelved, 0)) AS shelved, MAX(IFNULL(pli.in_transit, 0)) AS transit,"
		" MAX(IFNULL(pli.loaded_in_trolley, 0) = 1 OR IFNULL(pli.trolley_id, '') != '') AS trolley,"
		" MAX(IFNULL(pli.not_found, 0)) AS not_found"
		+ _FROM
		+ " WHERE "
		+ where
		+ " GROUP BY 1, 2 ORDER BY 2, 3, 1",
		params,
		as_dict=True,
	)
	out = []
	for r in rows:
		stage = (
			"Not found"
			if r.not_found
			else "Ready"
			if r.ready
			else "Shelved"
			if r.shelved
			else "In transit"
			if r.transit
			else "On trolley"
			if r.trolley
			else "Awaiting"
		)
		out.append(
			{
				"bucket": r.bucket,
				"farm": r.farm,
				"variety": r.variety,
				"stems": int(r.stems or 0),
				"orders": r.orders,
				"stage": stage,
			}
		)
	return {"buckets": out, "stems": sum(x["stems"] for x in out)}
