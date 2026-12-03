"""Allocate takes a straight line's stems only in complete boxes, as it does a mixed box.

A straight line took every stem the shelves had for it, complete box or not, and the save then held only its
complete boxes. NASAYIM AL ZAHAR 54926-06255 (Marisa 62cm, 2 boxes of 260) took the 200 stems of 62cm on the
shelves, short of a box, so nothing was held -- and SQ SHARBATLY - RIYADH 54926-06270 after it (Marisa 52cm, one
box of 280) was left without the 62cm stems it needed for its box, so it got nothing either.
"""

import copy
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da


def _line(so, soi, length, stems, boxes=1):
	return {
		"sales_order_item": soi,
		"name": soi,
		"parent": so,
		"item_code": "Marisa",
		"required_length": length,
		"custom_length": length,
		"custom_number_of_boxes": boxes,
		"custom_mixed_box": 0,
		"custom_mixed_bunch": 0,
		"custom_packrate": stems / boxes,
		"pending_stock_qty": stems,
		"original_stock_qty": stems,
		"total_allocated_qty": 0,
		"conversion_factor": 10,
		"batches": [],
	}


def _bucket(bucket, length, stems, status):
	return {
		"bucket_id": bucket,
		"available_qty": stems,
		"stem_length": length,
		"length_status": status,
		"downgrade_approval": "amber_expired" if status == "downgrade" else "",
		"is_sales_shelf": 1,
		"warehouse": "W",
	}


class UnitTestStraightLineWholeBoxes(UnitTestCase):
	def _plan(self, orders, items):
		rules = {"partial_allocation": True, "enforce_plan": False}
		with (
			patch.object(da, "_rules", return_value=rules),
			patch.object(da.sa, "prefetch_orders"),
			patch.object(
				da.sa,
				"get_sales_order_items_with_buckets",
				side_effect=lambda so, *a, **k: copy.deepcopy(items[so]),
			),
			patch.object(da.sa, "_ac_rows", return_value={}),
			patch.object(da.sa, "_planned_teams", return_value={}),
			patch.object(da.sa, "bypass_cut_stage_default", return_value=1),
			patch.object(da.sa, "end_planning_memo"),
		):
			out, _e, _l, _t = da._plan_day("Kapkolia", "2026-12-04", None, None, orders=orders)
		got = {}
		for o in out:
			for a in o["allocations"]:
				got[a["sales_order_item"]] = got.get(a["sales_order_item"], 0) + a["qty"]
		return got

	def _orders(self):
		return [frappe._dict(name="SO-NA", customer="C"), frappe._dict(name="SO-SQ", customer="C")]

	def _items(self):
		na = _line("SO-NA", "NA", "62cm", 520, boxes=2)
		sq = _line("SO-SQ", "SQ", "52cm", 280)
		na["batches"] = [
			_bucket("K8", "62cm", 40, "exact"),
			_bucket("8P", "62cm", 100, "exact"),
			_bucket("A5", "62cm", 60, "exact"),
		]
		sq["batches"] = [
			_bucket("K8", "62cm", 40, "downgrade"),
			_bucket("8P", "62cm", 100, "downgrade"),
			_bucket("P4", "52cm", 100, "exact"),
			_bucket("A5", "62cm", 60, "downgrade"),
		]
		return {"SO-NA": [na], "SO-SQ": [sq]}

	def test_stems_short_of_a_box_stay_for_the_next_order(self):
		self.assertEqual(self._plan(self._orders(), self._items()), {"SQ": 280})

	def test_a_line_takes_its_complete_boxes(self):
		items = self._items()
		items["SO-NA"][0]["batches"].append(_bucket("X1", "62cm", 100, "exact"))
		self.assertEqual(self._plan(self._orders(), items), {"NA": 260})

	def test_the_last_part_box_goes_when_it_completes_the_line(self):
		items = self._items()
		line = items["SO-NA"][0]
		line["total_allocated_qty"] = 400
		self.assertEqual(self._plan(self._orders()[:1], {"SO-NA": [line]}), {"NA": 120})
