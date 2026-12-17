# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt

"""Every night: what Stock Visibility's Release stale allocations / Release stale transfers would release is
released -- buckets held for an export order that is cancelled or whose delivery date has been reached, and buckets
marked in transit that no order wants. The bucket comes off the order's pick list and stays on its shelf, free to
allocate again. A transfer still on its way is left to arrive and is released once shelved at the sales farm.
Quality B orders (Shopping Cart) are left as they are."""

from collections import defaultdict

import frappe


def run():
	"""Scheduler entry: the work goes to the long queue, one run at a time."""
	frappe.enqueue(
		"upande_packhouse.nightly_release.release_past_delivery",
		queue="long",
		timeout=3600,
		job_id="nightly_release_past_delivery",
		deduplicate=True,
	)


def _quality_b(sales_orders):
	if not sales_orders:
		return set()
	return set(
		frappe.db.sql_list(
			"""SELECT name FROM `tabSales Order`
			   WHERE name IN %(s)s AND IFNULL(order_type, '') = 'Shopping Cart'""",
			{"s": tuple(sales_orders)},
		)
	)


def groups_to_release(kind=None):
	"""The releasable groups (sales order item, bucket, length), the same as Stock Visibility's release lists, but
	never for a Quality B order. kind "transfers" is the stale transfers, else the stale allocations."""
	from upande_packhouse.api.v2 import stock_truth

	groups, _skipped = stock_truth._release_groups(stock_truth._args({}), kind=kind)
	qb = _quality_b({g["sales_order"] for g in groups if g.get("sales_order_item")})
	return [g for g in groups if g["sales_order"] not in qb]


def release_past_delivery():
	from upande_packhouse.api.v2 import stock_truth

	out = {"released": 0, "stems": 0.0, "failed": 0}
	for kind in (None, "transfers"):
		labels = stock_truth.TRANSFER_LABEL if kind == "transfers" else stock_truth.STALE_LABEL
		orders = defaultdict(float)
		for g in groups_to_release(kind):
			try:
				res = stock_truth.release_group(g, kind)
			except Exception as e:
				frappe.db.rollback()
				res = {"success": False, "message": str(e)}
			if res.get("success"):
				frappe.db.commit()  # nosemgrep: frappe-manual-commit -- each release stands on its own
				if g.get("sales_order_item"):
					orders[(g["sales_order"], labels.get(g["reason"], g["reason"]))] += g["qty"]
				out["released"] += 1
				out["stems"] += g["qty"]
			else:
				out["failed"] += 1
				frappe.log_error(
					f"{g['sales_order']} {g['bucket_id']} {g['stem_length']}: {res.get('message') or ''}"[
						:1000
					],
					"Nightly stale release",
				)
		what = "transfer" if kind == "transfers" else "allocation"
		for (so, why), qty in orders.items():
			try:
				frappe.get_doc("Sales Order", so).add_comment(
					"Info",
					f"Stale {what} released by the nightly release: {int(qty):,} stems ({why.lower()}).",
				)
				frappe.db.commit()  # nosemgrep: frappe-manual-commit
			except Exception:
				frappe.log_error(frappe.get_traceback(), "Nightly stale release comment")
	try:
		frappe.cache.delete_keys("stock_truth_outlook:*")
	except Exception:
		pass
	return out
