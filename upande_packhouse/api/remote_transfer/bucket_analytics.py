# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Remote Transfers — Bucket Analytics tab: for one delivery date, as it stands when the page is
# viewed, the buckets requested from the remote farms and the buckets allocated from stock already
# at the orders' sales farms (Kapkolia, Karen), per variety and per farm.
# Requested buckets are the ones Bucket Logistics counts (getBucketLogistics): pick rows flagged
# for transfer whose stock is not already at their order's sales farm. The rest of the day's pick
# rows on a sales farm's own stock are the buckets that were there at allocation.

from typing import Any

import frappe

from upande_packhouse.api.remote_transfer.bucket_logistics import BKT, FARM_EXPR, transfer_cond

#: the buckets requested from the remote farms / the buckets already at the sales farm
REMOTE, SALES = "remote", "sales"


def _sales_farms():
	from upande_packhouse.api.remote_transfer.scheduler import _own_packing_farms
	from upande_packhouse.api.remote_transfer.transfer_scheduling import sales_farms

	return [f for f in dict.fromkeys([*sales_farms(), *_own_packing_farms()]) if f]


def _where(delivery_date, farm=None, kind=None, source=REMOTE):
	from upande_packhouse.api.remote_transfer.transfer_scheduling import not_at_hub_sql

	conds = [
		"opl.docstatus < 2",
		"pli.parenttype = 'Order Pick List'",
		"so.delivery_date = %(d)s",
	]
	params = {"d": delivery_date}
	if source == SALES:
		conds += ["NOT " + not_at_hub_sql(FARM_EXPR), FARM_EXPR + " IN %(sales_farms)s"]
		params["sales_farms"] = tuple(_sales_farms()) or ("",)
	else:
		conds += [transfer_cond(), not_at_hub_sql(FARM_EXPR)]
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


def _ints(row, keys):
	row = dict(row)
	for k in keys:
		row[k] = int(row.get(k) or 0)
	return row


def _summary(where, params):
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
	return (
		_ints(totals, ("buckets", "stems", "varieties", "orders", "farms")),
		[_ints(r, ("buckets", "stems", "orders")) for r in varieties],
		[_ints(r, ("buckets", "stems", "varieties")) for r in farms],
	)


@frappe.whitelist()
def get_bucket_analytics(delivery_date: Any = None, farm: Any = None, kind: Any = None):
	"""For `delivery_date` (default tomorrow): the buckets requested from the remote farms and the
	buckets already at the sales farms, in totals, per variety and per farm."""
	delivery_date = delivery_date or frappe.utils.add_days(frappe.utils.today(), 1)
	totals, varieties, farms = _summary(*_where(delivery_date, farm, kind, REMOTE))
	s_totals, s_varieties, s_farms = _summary(*_where(delivery_date, farm, kind, SALES))

	# one row per variety: requested and already at a sales farm side by side
	by_variety = {}
	for r in varieties:
		by_variety[r["variety"]] = dict(r, at_sales=0, at_sales_stems=0)
	for r in s_varieties:
		row = by_variety.setdefault(
			r["variety"], {"variety": r["variety"], "buckets": 0, "stems": 0, "orders": 0, "farms": ""}
		)
		row["at_sales"] = r["buckets"]
		row["at_sales_stems"] = r["stems"]
	rows = sorted(by_variety.values(), key=lambda x: (-x["buckets"], -x["at_sales"], x["variety"]))

	return {
		"delivery_date": str(delivery_date),
		"as_of": str(frappe.utils.now_datetime().replace(microsecond=0)),
		"totals": totals,
		"varieties": rows,
		"farms": farms,
		"sales": {"totals": s_totals, "farms": s_farms},
	}


@frappe.whitelist()
def get_bucket_analytics_buckets(
	delivery_date: Any = None,
	farm: Any = None,
	variety: Any = None,
	kind: Any = None,
	source: Any = REMOTE,
):
	"""The buckets behind a By farm / By variety row: each bucket with its stems. `source`: remote
	(requested from the remote farms) or sales (already at the sales farm)."""
	delivery_date = delivery_date or frappe.utils.add_days(frappe.utils.today(), 1)
	where, params = _where(delivery_date, farm, kind, SALES if source == SALES else REMOTE)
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
		if source == SALES:
			stage = "Issued" if r.ready else "Not found" if r.not_found else "At the farm"
		else:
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
