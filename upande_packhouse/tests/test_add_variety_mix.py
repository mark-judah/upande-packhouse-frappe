"""Add variety on a mixed box or bunch: the new variety takes the line's remainder beside it in the same boxes
(A + B = the line's stems), whole bunches of each in every box, and both are held at once. The mix is never
split. Not one bunch a box left for the line's own variety: the variety takes the whole line.

XPOL 54826 (26-11): adding Madam Red for Furiosa split mix 1 into 13 + 8 boxes and mixed bunch ::7 into
20 + 1 (::8), and the new boxes were never filled.
"""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da


def _sub(splittable, needed=400, held=380, own_free=7, free=100):
	return {
		"variety": "Furiosa",
		"splittable": splittable,
		"needed": needed,
		"held": held,
		"own_free": own_free,
		"add_stems": 20,
		"per_box": 20,
		"options": [{"variety": "Madam Red", "adds": 20, "free": free, "mode": "boxes"}],
		"color_options": [],
	}


class UnitTestAddVarietyMix(UnitTestCase):
	def _add(self, sub, boxes=1, bunch=1):
		row = frappe._dict(parent="SO-T", custom_number_of_boxes=boxes, conversion_factor=bunch)
		with (
			patch.object(da, "get_shortage_substitutes", return_value=sub),
			patch.object(da.frappe.db, "get_value", return_value=row),
			patch.object(da.frappe.db, "commit"),
			patch.object(
				da,
				"_share_split",
				return_value={"parts": [{"sales_order_item": "NEW", "variety": "Madam Red", "stems": 13}]},
			) as share,
			patch.object(da, "_hold_lines", return_value=20) as hold,
			patch.object(da, "_split_commit"),
			patch.object(
				da.sa, "substitute_variety", return_value={"success": True, "sales_order_item": "SOI"}
			) as substitute,
			patch.object(da, "split_substitute") as split,
			patch.object(da, "_split_mix") as mix,
		):
			out = da.add_variety("SOI", "Kapkolia", "Madam Red")
		return out, share, hold, substitute, split, mix

	def test_the_new_variety_takes_the_remainder_in_the_same_boxes(self):
		out, share, hold, substitute, split, mix = self._add(_sub(False))
		# one box of single stems: 380 held + 7 free stay Furiosa; Madam Red takes 13
		share.assert_called_once_with("SOI", "Madam Red", 13, message=out["summary"])
		hold.assert_called_once_with("Kapkolia", "SO-T", ["SOI", "NEW"])
		self.assertEqual(
			out["summary"],
			"Added Madam Red 13 stems to Furiosa, which required 400: Furiosa fills 387, Madam Red fills the remaining 13.",
		)
		substitute.assert_not_called()
		split.assert_not_called()
		mix.assert_not_called()

	def test_each_box_keeps_whole_bunches_of_both(self):
		# 20 boxes, 5 stems a bunch: Furiosa's 950 free keep 9 bunches a box (900), Madam Red takes 1,100
		out, share, *_ = self._add(
			_sub(False, needed=2000, held=0, own_free=950, free=1500), boxes=20, bunch=5
		)
		share.assert_called_once_with("SOI", "Madam Red", 1100, message=out["summary"])
		self.assertEqual(out["adds"], 1100)

	def test_stems_already_held_stay_in_whole_bunches(self):
		# 380 held of 400 over 20 boxes of single stems: Furiosa keeps 380, Madam Red the last 20
		out, share, *_ = self._add(_sub(False, held=380, own_free=7, free=100), boxes=20, bunch=1)
		share.assert_called_once_with("SOI", "Madam Red", 20, message=out["summary"])

	def test_not_one_bunch_a_box_left_takes_the_whole_line(self):
		# 40 Furiosa over 21 boxes of 5-stem bunches is not a bunch a box: Red Calypso takes the line
		out, share, hold, substitute, split, mix = self._add(
			_sub(False, needed=420, held=0, own_free=40, free=500), boxes=21, bunch=5
		)
		substitute.assert_called_once_with("SO-T", "SOI", "Madam Red")
		share.assert_not_called()
		hold.assert_called_once_with("Kapkolia", "SO-T", ["SOI"])
		self.assertEqual(out["kept"], 0)

	def test_not_enough_of_the_new_variety_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._add(_sub(False, free=10))

	def test_a_line_that_fills_itself_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._add(_sub(False, held=390, own_free=20))

	def test_a_straight_line_still_splits(self):
		with (
			patch.object(da, "get_shortage_substitutes", return_value=_sub(True)),
			patch.object(da, "_share_split") as share,
			patch.object(da, "split_substitute", return_value={}) as split,
		):
			da.add_variety("SOI", "Kapkolia", "Madam Red")
		split.assert_called_once_with("SOI", "Kapkolia", [{"variety": "Madam Red", "stems": 20}])
		share.assert_not_called()

	def test_picks_can_end_off_a_whole_bunch(self):
		item = {
			"sales_order_item": "NEW",
			"sales_order": "SO-T",
			"item_code": "Madam Red",
			"conversion_factor": 5,
			"batches": [
				{"bucket_id": "B1", "available_qty": 9, "stem_length": "42cm", "is_sales_shelf": 1},
				{"bucket_id": "B2", "available_qty": 9, "stem_length": "42cm", "is_sales_shelf": 1},
			],
		}
		with patch.object(da, "_downgrade_reason", return_value=""):
			picks, left = da._fifo_pick(item, 13, {}, whole_bunches=False)
		self.assertEqual([p["qty"] for p in picks], [9, 4])
		self.assertEqual(left, 0)
