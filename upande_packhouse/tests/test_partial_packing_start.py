from types import SimpleNamespace
from unittest.mock import patch

from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa


def _start(min_boxes, boxes, grouped=False):
	settings = SimpleNamespace(get=lambda k: {"partial_packing_min_boxes": min_boxes}.get(k))
	with (
		patch.object(sa.frappe, "get_cached_doc", return_value=settings),
		patch.object(sa.frappe, "get_all", return_value=boxes),
	):
		return sa.partial_packing_start(["line"] * len(boxes), grouped=grouped)


class TestPartialPackingStart(UnitTestCase):
	def test_an_order_smaller_than_the_minimum_starts_from_one_box(self):
		self.assertEqual(_start(5, [3]), 1)
		self.assertEqual(_start(5, [1, 2, 1]), 1)  # straight lines: 4 boxes in all

	def test_an_order_with_the_minimum_or_more_waits_for_the_minimum(self):
		self.assertEqual(_start(5, [5]), 5)
		self.assertEqual(_start(5, [8]), 5)
		self.assertEqual(_start(5, [3, 4]), 5)  # 7 straight boxes

	def test_a_mix_counts_its_shared_boxes_once(self):
		self.assertEqual(_start(5, [4, 4, 4], grouped=True), 1)
		self.assertEqual(_start(5, [6, 6], grouped=True), 5)

	def test_blank_or_zero_minimum_is_one_box(self):
		self.assertEqual(_start(0, [8]), 1)
		self.assertEqual(_start(None, [8]), 1)
