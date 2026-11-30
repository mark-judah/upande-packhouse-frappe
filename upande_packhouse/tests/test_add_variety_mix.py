"""Add variety on a mixed box or bunch: the line's own variety keeps all it holds and has free, the added variety
(the same slot's, packed in the same bunches stem for stem) takes the exact rest -- all of its free stock when that
is less, the rest staying short -- and both are held at once. The mix is never split.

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
	def _add(self, sub):
		with (
			patch.object(da, "get_shortage_substitutes", return_value=sub),
			patch.object(da.frappe.db, "get_value", return_value="SO-T"),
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
		# 380 held + 7 free stay Furiosa; Madam Red takes the exact 13, not a whole bunch
		share.assert_called_once_with("SOI", "Madam Red", 13, message=out["summary"])
		hold.assert_called_once_with("Kapkolia", "SO-T", ["SOI", "NEW"])
		self.assertEqual(
			out["summary"],
			"Added Madam Red 13 stems to Furiosa, which required 400: Furiosa fills 387, Madam Red fills the remaining 13.",
		)
		substitute.assert_not_called()
		split.assert_not_called()
		mix.assert_not_called()

	def test_all_of_the_new_varietys_stock_goes_in_the_rest_stays_short(self):
		# Furiosa 40 of 3,690, Madam Red 1,750 free: Madam Red adds all 1,750, 1,900 stay short on Furiosa
		out, share, hold, *_ = self._add(_sub(False, needed=3690, held=0, own_free=40, free=1750))
		share.assert_called_once_with("SOI", "Madam Red", 1750, message=out["summary"])
		hold.assert_called_once_with("Kapkolia", "SO-T", ["SOI", "NEW"])
		self.assertIn("1900 stems are still short", out["summary"])

	def test_nothing_of_its_own_the_variety_takes_the_whole_line(self):
		out, share, hold, substitute, split, mix = self._add(
			_sub(False, needed=420, held=0, own_free=0, free=500)
		)
		substitute.assert_called_once_with("SO-T", "SOI", "Madam Red")
		share.assert_not_called()
		hold.assert_called_once_with("Kapkolia", "SO-T", ["SOI"])
		self.assertEqual(out["kept"], 0)

	def test_a_variety_with_nothing_free_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._add(_sub(False, free=0))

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


class UnitTestMixLineCapacity(UnitTestCase):
	"""Furiosa 40 + Red Calypso 380 over 21 boxes: pack rates 2 and 18 (whole stems), the boxes hold every stem."""

	def _line(self, stems, rate, boxes=21):
		return frappe._dict(
			stock_qty=stems, custom_packrate_mixed_box=rate, custom_number_of_boxes=boxes, custom_mixed_box=1
		)

	def test_the_boxes_hold_the_lines_stems(self):
		self.assertEqual(da.sa._line_capacity(self._line(380, 18)), 380)
		self.assertEqual(da.sa._line_capacity(self._line(40, 2)), 40)
		self.assertEqual(da.sa._line_capacity(self._line(420, 20)), 420)

	def test_the_pick_list_fits_every_stem(self):
		from upande_packhouse.server_scripts.create_mixed_box_picklist import mix_stems_per_box

		self.assertEqual(mix_stems_per_box(self._line(380, 18)), 19)
		self.assertEqual(mix_stems_per_box(self._line(40, 2)), 2)
		self.assertEqual(mix_stems_per_box(self._line(420, 20)), 20)
