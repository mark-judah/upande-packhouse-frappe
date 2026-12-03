"""Allocate cuts a longer bucket still inside its amber time for a mixed box where it completes the box.

LERSUN 54926-06256 (4 Dec): Ariya had only 72cm stems two days old for a 62cm mix of five varieties, so Allocate
left the whole mix empty though Eyeliner's 40 (the scarcest) and every other variety filled one box.
"""

import copy
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da


def _line(so, soi, variety, stems, mixed=True, idx=1):
	return {
		"sales_order_item": soi,
		"name": soi,
		"parent": so,
		"idx": idx,
		"item_code": variety,
		"required_length": "62cm",
		"custom_length": "62cm",
		"custom_number_of_boxes": 2,
		"custom_mixed_box": 1 if mixed else 0,
		"custom_mixed_bunch": 0,
		"custom_mix_group": "1" if mixed else None,
		"custom_packrate_mixed_box": 40,
		"custom_packrate": 40,
		"pending_stock_qty": stems,
		"original_stock_qty": stems,
		"total_allocated_qty": 0,
		"conversion_factor": 10,
		"batches": [],
	}


def _bucket(bucket, length, stems, approval=""):
	return {
		"bucket_id": bucket,
		"available_qty": stems,
		"stem_length": length,
		"length_status": "downgrade" if length != "62cm" else "exact",
		"downgrade_approval": approval,
		"is_sales_shelf": 1,
		"warehouse": "W",
	}


class UnitTestMixedBoxDowngrade(UnitTestCase):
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
		got, reasons = {}, {}
		for o in out:
			for a in o["allocations"]:
				got[a["sales_order_item"]] = got.get(a["sales_order_item"], 0) + a["qty"]
				if a.get("downgrade_reason"):
					reasons[a["sales_order_item"]] = a["downgrade_reason"]
		return got, reasons

	def _mix(self):
		eyeliner = _line("SO-1", "EYE", "Eyeliner", 80, idx=1)
		ariya = _line("SO-1", "ARI", "Ariya", 80, idx=2)
		eyeliner["batches"] = [_bucket("E72", "72cm", 40, "amber_expired")]
		ariya["batches"] = [_bucket("A72", "72cm", 160, "requires_approval")]
		return eyeliner, ariya

	def test_a_young_downgrade_completes_the_box_the_scarcest_variety_allows(self):
		eyeliner, ariya = self._mix()
		got, reasons = self._plan([frappe._dict(name="SO-1", customer="C")], {"SO-1": [eyeliner, ariya]})
		self.assertEqual(got, {"EYE": 40, "ARI": 40})
		self.assertEqual(reasons.get("ARI"), "Completes the box")
		self.assertEqual(reasons.get("EYE"), "Amber time expired")

	def test_no_box_completes_and_nothing_is_taken(self):
		eyeliner, ariya = self._mix()
		eyeliner["batches"] = []
		got, _r = self._plan([frappe._dict(name="SO-1", customer="C")], {"SO-1": [eyeliner, ariya]})
		self.assertEqual(got, {})

	def test_a_straight_line_still_waits_for_the_amber_time(self):
		line = _line("SO-1", "STR", "Ariya", 80, mixed=False)
		line["batches"] = [_bucket("A72", "72cm", 160, "requires_approval")]
		got, _r = self._plan([frappe._dict(name="SO-1", customer="C")], {"SO-1": [line]})
		self.assertEqual(got, {})
