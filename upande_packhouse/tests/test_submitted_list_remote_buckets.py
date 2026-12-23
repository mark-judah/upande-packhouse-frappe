from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa


class UnitTestSubmittedListRemoteBuckets(UnitTestCase):
	"""OPL-2026-12744: 10 buckets on Kapkolia's shelves were submitted ending on a part box, and the line's other 20,
	still at Kaptumbo and Simotwo, went on the same pick list. The farms never saw them requested: their app lists a
	draft's buckets, and of a submitted pick list only the ones asked for ASAP."""

	def _added(self, allocs, quality_b=0):
		"""{bucket: (awaiting_transfer, transfer_priority)} of the rows added to a submitted pick list."""
		line = frappe._dict(name="L1", item_code="Fuchsiana", item_name="Fuchsiana", conversion_factor=1)
		rows = {}

		def sql(query, values=None, *args, **kwargs):
			if "INSERT INTO `tabPick List Item`" in query:
				rows[values["bucket"]] = (values["awaiting_transfer"], values["transfer_priority"])
			return [[0]]

		with (
			patch.object(sa.frappe.db, "sql", side_effect=sql),
			patch.object(sa.frappe.db, "get_value", return_value=quality_b),
			patch.object(sa.frappe, "get_all", return_value=[]),
			patch.object(sa, "_fetch_shelf_for_buckets", return_value={}),
			patch.object(sa, "_origin_warehouse", return_value=None),
			patch.object(
				sa, "_box_pieces", side_effect=lambda soi, old, new, opl: [(a, a["qty"], 1) for a in new]
			),
			patch.object(sa, "resync_submitted_guide"),
			patch.object(sa, "_try_submit_opl_if_complete"),
		):
			sa._append_rows_to_existing_opls(allocs, SimpleNamespace(name="SO-1", items=[line]), "Kapkolia")
		return rows

	def _alloc(self, bucket, here):
		return {
			"_existing_opl": "OPL-1",
			"bucket_id": bucket,
			"item_code": "Fuchsiana",
			"sales_order_item": "L1",
			"qty": 200,
			"_is_sales_shelf": here,
		}

	def test_a_bucket_at_another_farm_is_requested_asap(self):
		self.assertEqual(self._added([self._alloc("7M0TCF", 0)]), {"7M0TCF": (1, "ASAP")})

	def test_a_bucket_already_here_is_not(self):
		self.assertEqual(self._added([self._alloc("SCZX2E", 1)]), {"SCZX2E": (0, "")})

	def test_a_quality_b_order_keeps_off_the_trucks(self):
		self.assertEqual(self._added([self._alloc("7M0TCF", 0)], quality_b=1), {"7M0TCF": (1, "")})
