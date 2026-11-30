"""A variety and the one added beside it count as one slot everywhere; a line emptied by Substitute packs nothing;
a pick list's complete boxes are its own."""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import packing_guide
from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da
from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa


def _item(soi, idx, slot_key="", spec_slot=None, box="box|1"):
	return {"sales_order_item": soi, "idx": idx, "slot_key": slot_key, "spec_slot": spec_slot, "box_key": box}


class UnitTestSlotUnits(UnitTestCase):
	def test_slot_key_pools_lines_with_no_spec(self):
		units = da._units([_item("A", 1, "s1"), _item("B", 2, "s1"), _item("C", 3)])
		self.assertEqual([[i["sales_order_item"] for i in u] for u in units], [["A", "B"], ["C"]])

	def test_spec_slot_still_pools_without_slot_key(self):
		units = da._units([_item("A", 1, spec_slot="3:X"), _item("B", 2, spec_slot="3:X")])
		self.assertEqual(len(units), 1)

	def test_slot_trim_keeps_the_added_varietys_part_bunch(self):
		rows = [
			{"sales_order_item": "A", "qty": 93, "conversion_factor": 10, "bucket_id": "B1"},
			{"sales_order_item": "B", "qty": 7, "conversion_factor": 10, "bucket_id": "B2"},
		]
		kept, off = da._trim_to_bunches(rows, {"A": 1, "B": 1})
		self.assertEqual([r["qty"] for r in kept], [93, 7])
		self.assertEqual(off, [])


class UnitTestEmptiedLine(UnitTestCase):
	def test_line_with_no_stems_is_left_out_of_the_packing_guide(self):
		gone = frappe._dict(
			name="X", stock_qty=0, custom_mixed_box=1, custom_packrate_mixed_box=0, custom_number_of_boxes=5
		)
		with patch("upande_packhouse.box_groups.box_keys", side_effect=AssertionError("built")):
			self.assertIsNone(packing_guide.sync_packing_guide(frappe._dict(), [gone]))


class UnitTestOwnCompleteBoxes(UnitTestCase):
	def _rows(self):
		return [
			frappe._dict(
				name="A",
				stock_qty=93,
				custom_number_of_boxes=5,
				custom_packrate=None,
				custom_packrate_mixed_box=19,
				custom_mixed_box=1,
				custom_mixed_bunch=0,
			)
		]

	def test_counts_the_given_stems_not_every_pick_list(self):
		with (
			patch.object(sa.frappe, "get_all", return_value=self._rows()),
			patch.object(sa, "_cumulative_allocated_stems", return_value=93),
		):
			self.assertEqual(sa.complete_boxes(["A"], grouped=True, stems={"A": 0})[0], 0)

	def test_a_rounded_share_rate_counts_the_actual_stems(self):
		with patch.object(sa.frappe, "get_all", return_value=self._rows()):
			self.assertEqual(sa.complete_boxes(["A"], grouped=True, stems={"A": 93})[0], 5)
