from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api import offline_issue as oi
from upande_packhouse.mobile import api


class UnitTestNotFoundReplacementFarm(UnitTestCase):
	"""A bucket missing at Simotwo for a Kapkolia order: a replacement anywhere but Kapkolia is requested from its
	farm for a truck (Simotwo's own too), one at Kapkolia is ready there."""

	def _replace(self, new_farm, missing_at="Simotwo"):
		anchor = frappe._dict(item_code="Athena", bucket="W")
		sql = MagicMock(side_effect=lambda q, *a, **k: [(new_farm,)] if "SELECT s.farm" in q else None)
		swap = MagicMock(return_value={"success": True})
		with (
			patch.object(oi, "_anchor_row", return_value="PLI-1"),
			patch.object(oi.sa, "_requested_bucket_rows", return_value=(anchor, [], missing_at)),
			patch.object(oi.sa, "_order_sales_farm", return_value="Kapkolia"),
			patch.object(oi, "_remote_farms", return_value=["Kapkolia", "Chepsito", "Simotwo"]),
			patch.object(oi.frappe.db, "get_value", return_value=frappe._dict(not_found=1)),
			patch.object(oi.frappe.db, "sql", sql),
			patch.object(oi, "_swap", swap),
		):
			oi.replace_for_issuing("OPL-1", "W", "N", farm=missing_at)
		kw = swap.call_args.kwargs
		return kw["farm"], kw["to_remote"]

	def test_from_another_farm_it_is_requested_there(self):
		self.assertEqual(self._replace("Chepsito"), ("Chepsito", True))

	def test_from_the_same_remote_farm_it_still_comes_by_truck(self):
		self.assertEqual(self._replace("Simotwo"), ("Simotwo", True))

	def test_at_the_sales_farm_it_is_ready_there(self):
		self.assertEqual(self._replace("Kapkolia"), ("Kapkolia", False))


class UnitTestCompleteShortReleases(UnitTestCase):
	"""A not-found bucket keeps its allocation for a replacement; completing the order short lets it go."""

	def test_completing_short_releases_the_not_found_allocations(self):
		rows = [
			frappe._dict(name="R1", bucket="W", not_found=1, issued=0, stock_qty=100),
			frappe._dict(name="R2", bucket="X", not_found=0, issued=1, stock_qty=200),
		]
		opl = MagicMock(docstatus=1, short_accepted=0, table_ytkc=rows, order_name="SO-1")
		opl.flags = frappe._dict()
		with (
			patch.object(api.frappe.db, "exists", return_value=True),
			patch.object(api.frappe, "get_doc", return_value=opl),
			patch.object(api.frappe.db, "commit"),
			patch("upande_packhouse.allocation_plan.release_not_found") as release,
		):
			out = api.completeOplShort("OPL-1")
		self.assertTrue(out["success"])
		release.assert_called_once_with(["R1"], "completed short")


class UnitTestNotFoundNeverBackToAllocation(UnitTestCase):
	"""Completing short lets the missing bucket's allocation go; the order line is never allocated again."""

	def test_the_line_stays_as_it_is(self):
		from upande_packhouse import allocation_plan

		row = frappe._dict(
			name="R1",
			parent="OPL-1",
			bucket="W",
			item_code="Wham",
			stem_length="52cm",
			stock_qty=100,
			sales_order_item="SOI-1",
		)
		bas = MagicMock(bucket_allocations=[frappe._dict(sales_order_item="SOI-1", cancelled=0, issued=0)])
		bas.flags = frappe._dict()
		with (
			patch.object(allocation_plan.frappe, "get_all", side_effect=[[row], ["BAS-W"]]),
			patch.object(allocation_plan.frappe, "get_doc", return_value=bas),
			patch.object(allocation_plan.frappe.db, "set_value") as set_value,
			patch.object(allocation_plan.frappe.db, "get_value", return_value="SO-1"),
			patch.object(allocation_plan, "resync_fulfilment") as resync,
			patch(
				"upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation.recompute_bas_quantities",
				return_value=True,
			),
			patch("upande_packhouse.allocation_log.log"),
		):
			allocation_plan.release_not_found(["R1"], "completed short")
		self.assertEqual(bas.bucket_allocations[0].cancelled, 1)
		set_value.assert_not_called()
		resync.assert_not_called()
