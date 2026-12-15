from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import packing_guide as pg


def _row(stems, per_bunch=10):
	return {
		"box_kind": "Straight Box",
		"sales_order_item": "SOI-QB",
		"variety": "Moonwalk",
		"stems_per_bunch": per_bunch,
		"bunches": stems // per_bunch,
		"stems": stems,
		"pack_rate": stems,
		"box_type": "Quality B Box",
	}


class TestQualityBBoxes(UnitTestCase):
	"""A Quality B line packs its variety alone in boxes of the webstore box's stems; the last box holds the rest."""

	def _boxes(self, stems, per_bunch=10, box=1000, on_opl=None):
		opl = frappe._dict(table_ytkc=on_opl or [])
		with patch.object(pg, "_quality_b_box_stems", return_value=box):
			return pg._quality_b_boxes(opl, _row(stems, per_bunch), [frappe._dict(name="SOI-QB")])

	def test_full_boxes_then_the_rest(self):
		got = [(r["box_number"], r["stems"]) for r in self._boxes(1450)]
		self.assertEqual(got, [(1, 1000), (2, 450)])

	def test_a_line_that_fits_one_box_is_left_to_the_usual_guide(self):
		self.assertIsNone(self._boxes(400))
		self.assertIsNone(self._boxes(1000))

	def test_boxes_hold_whole_bunches(self):
		# 13-stem bunches: a 1000-stem box takes 76 bunches (988 stems)
		got = [r["stems"] for r in self._boxes(2015, per_bunch=13)]
		self.assertEqual(got, [988, 988, 39])

	def test_an_export_line_is_not_split(self):
		self.assertIsNone(self._boxes(1450, box=0))

	def test_split_follows_the_stems_on_this_pick_list(self):
		on_opl = [frappe._dict(sales_order_item="SOI-QB", stock_qty=1200)]
		got = [r["stems"] for r in self._boxes(1450, on_opl=on_opl)]
		self.assertEqual(got, [1000, 200])
