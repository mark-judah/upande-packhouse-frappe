from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import shelving_fill
from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa


def _row(bucket, total, allocated=0.0, item="Moonwalk"):
	return frappe._dict(
		bucket_id=bucket,
		item_code=item,
		stem_length="52cm",
		total_qty=total,
		allocated_qty=allocated,
		available_qty=max(0.0, total - allocated),
	)


class UnitTestAllocationListGoneStems(UnitTestCase):
	"""N4JBK7: rejected at the packhouse with its shelf row left behind. The list offered its 200 stems, and allocating
	them was refused: "Over-allocation on bucket N4JBK7: 0.0 available, 200.0 requested"."""

	def _listed(self, rows, left):
		with patch.object(shelving_fill, "fill_left", return_value=left):
			sa._take_off_gone_stems(rows)
		return [(r.total_qty, r.available_qty) for r in rows]

	def test_a_rejected_bucket_offers_nothing(self):
		self.assertEqual(self._listed([_row("N4JBK7", 200.0)], {("N4JBK7", "Moonwalk"): 0.0}), [(0, 0)])

	def test_a_part_issued_bucket_offers_what_is_left(self):
		# D9AB48: 100 shelved, 50 issued, and 60 were allocated from it
		self.assertEqual(self._listed([_row("D9AB48", 100.0)], {("D9AB48", "Moonwalk"): 50.0}), [(50, 50)])

	def test_what_other_orders_hold_still_comes_off(self):
		rows = [_row("D9AB48", 100.0, allocated=30.0)]
		self.assertEqual(self._listed(rows, {("D9AB48", "Moonwalk"): 50.0}), [(50, 20)])

	def test_a_bucket_nothing_has_left_is_unchanged(self):
		self.assertEqual(self._listed([_row("70FMOV", 200.0, allocated=25.0)], {}), [(200, 175)])


class UnitTestFillLeftBucketCase(UnitTestCase):
	def test_a_bucket_id_in_the_other_case_is_the_same_bucket(self):
		frappe.local.request_cache.pop("shelving_fill_left", None)
		self.addCleanup(frappe.local.request_cache.pop, "shelving_fill_left", None)
		with patch.object(shelving_fill.frappe.db, "sql", return_value=[("n4jbk7", "Moonwalk", 200, 200)]):
			self.assertEqual(shelving_fill.fill_left(["N4JBK7"]), {("N4JBK7", "Moonwalk"): 0.0})
