from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da


def _line(name, variety, idx):
	return frappe._dict(
		name=name,
		parent="SO-1",
		item_code=variety,
		idx=idx,
		stock_qty=200,
		qty=200,
		conversion_factor=1,
		custom_ordered_quantity=200,
		custom_number_of_boxes=2,
		custom_mixed_box=1,
		custom_mix_group="M1",
		custom_mix_name="Bright mix",
		custom_length="52cm",
	)


def _alloc(line, variety, qty):
	return {
		"sales_order_item": line,
		"item_code": variety,
		"bucket_id": "B-" + variety,
		"qty": qty,
		"conversion_factor": 1,
	}


class UnitTestMixFullBoxes(UnitTestCase):
	"""A mix releases only boxes every one of its varieties fills: 2 boxes of 100 Athena + 100 Moonwalk."""

	def _split(self, allocations):
		lines = [_line("L1", "Athena", 1), _line("L2", "Moonwalk", 2)]
		with (
			patch.object(da.frappe, "get_all", return_value=lines),
			patch.object(da.sa, "_line_capacity", side_effect=lambda it: flt(it.stock_qty)),
			patch.object(da.sa, "_placed_stems", return_value=0),
			patch.object(da.sa, "_slot_keys", return_value={}),
		):
			return da._split_release("SO-1", allocations)

	def test_one_variety_short_of_a_box_releases_nothing(self):
		release, keep, boxes = self._split([_alloc("L1", "Athena", 200), _alloc("L2", "Moonwalk", 60)])
		self.assertEqual(release, [])
		self.assertEqual(sum(boxes.values()), 0)

	def test_only_the_boxes_every_variety_fills(self):
		release, _keep, boxes = self._split([_alloc("L1", "Athena", 200), _alloc("L2", "Moonwalk", 150)])
		self.assertEqual({r["item_code"]: r["qty"] for r in release}, {"Athena": 100, "Moonwalk": 100})
		self.assertEqual(sum(boxes.values()), 1)


def flt(v):
	return float(v or 0)
