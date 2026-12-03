"""A downgrade approved after Allocate all completes its mixed box.

Allocate all leaves out a mixed box it cannot fill whole (B - TEPLO 54826-05666: Giselle 62cm had no exact
stems, only longer ones needing a reason). Approving Giselle's downgrade added Giselle alone; nothing went
back for the box's other lines, so the box stayed 0/1. apply_downgrades now plans the orders it touched again
on top of what they hold.

The downgrade was then saved on its own before the box's other lines were planned, and a save holds only
complete boxes: a mixed box the downgrade does not complete alone was dropped with the reason given (XPOL COOP
54926-05784). It is now planned as held and saved with the rest of its box.
"""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da


def _line(soi, variety, per_box, held=0, stock=0):
	return {
		"sales_order_item": soi,
		"name": soi,
		"parent": "SO-T",
		"item_code": variety,
		"custom_length": "62cm",
		"required_length": "62cm",
		"custom_number_of_boxes": 1,
		"custom_mixed_box": 1,
		"custom_mix_group": "1",
		"custom_mixed_bunch": 0,
		"custom_bunch_group": "",
		"custom_mix_name": "TEPLO",
		"custom_packrate_mixed_box": per_box,
		"pending_stock_qty": per_box,
		"original_stock_qty": per_box,
		"total_allocated_qty": held,
		"conversion_factor": 10,
		"uom": "Bunch",
		"stock_uom": "Stem",
		"batches": [
			{
				"bucket_id": "B-" + soi,
				"available_qty": stock,
				"stem_length": "62cm",
				"length_status": "exact",
				"is_sales_shelf": 1,
				"warehouse": "W",
			}
		]
		if stock
		else [],
	}


class UnitTestDowngradeCompletesBox(UnitTestCase):
	def _plan(self, items, prior):
		order = frappe._dict(name="SO-T", customer="C", delivery_date="2026-11-27")
		rules = {"partial_allocation": True, "enforce_plan": False}
		with (
			patch.object(da.sa, "prefetch_orders"),
			patch.object(da.sa, "get_sales_order_items_with_buckets", return_value=items),
			patch.object(da.sa, "_ac_rows", return_value={}),
			patch.object(da.sa, "_planned_teams", return_value={}),
			patch.object(da.sa, "bypass_cut_stage_default", return_value=1),
		):
			out, _e, _l, _t = da._plan_orders(
				"Kapkolia", None, None, (), [order], False, prior, {}, (), rules
			)
		return out

	def _box(self):
		return [
			_line("DB", "Dima Bombastic", 50, stock=50),
			_line("SO", "Sofie", 70, stock=160),
			_line("GI", "Giselle", 50, stock=0),
			_line("DI", "Dinara", 30, stock=430),
		]

	def test_without_the_downgrade_the_box_is_left_out(self):
		self.assertEqual(self._plan(self._box(), {}), [])

	def test_with_the_downgrade_held_the_other_lines_fill_the_box(self):
		out = self._plan(self._box(), {"GI": 50})
		self.assertEqual(len(out), 1)
		got = {}
		for a in out[0]["allocations"]:
			got[a["sales_order_item"]] = got.get(a["sales_order_item"], 0) + a["qty"]
		self.assertEqual(got, {"DB": 50, "SO": 70, "DI": 30})
		self.assertEqual(out[0]["boxes"], 1)

	def test_apply_downgrades_plans_the_touched_orders_again(self):
		line = frappe._dict(
			parent="SO-T", item_code="Giselle", uom="Bunch", stock_uom="Stem", conversion_factor=10
		)
		view = [
			{
				"item_code": "Giselle",
				"batches": [
					{"bucket_id": "L82", "stem_length": "72cm", "available_qty": 70, "is_sales_shelf": 1}
				],
			}
		]
		with (
			patch.object(da.frappe, "get_all", return_value=["Amber"]),
			patch.object(da, "_slots_of_rows", return_value={}),
			patch.object(da.frappe.db, "get_value", return_value=line),
			patch.object(da.sa, "get_sales_order_items_with_buckets", return_value=view) as view_of,
			patch.object(da, "_left_on_buckets", return_value={("L82", "Giselle", "72cm"): 70}),
			patch.object(da.sa, "_required_stems_for_so_item", return_value=50),
			patch.object(da, "_held_stems", return_value=0),
			patch.object(da, "_allocate_more", return_value=(200, 1)) as more,
			patch.object(da.frappe.db, "commit"),
			patch.object(da, "_proposal", return_value=[]),
			patch.object(da, "_summary", return_value={}),
		):
			out = da.apply_downgrades(
				"Kapkolia",
				"2026-11-27",
				picks=[
					{
						"sales_order_item": "GI",
						"bucket_id": "L82",
						"length": "72cm",
						"qty": 50,
						"reason": "Amber",
					}
				],
				bypass_cut_stage=1,
			)
		# the step offered the bucket whatever its cut stage: apply reads it the same way
		self.assertEqual(view_of.call_args.kwargs.get("bypass_cut_stage"), 1)
		more.assert_called_once()
		# the downgrade goes in with the rest of its box, its reason kept: saved alone first, a box it does not
		# complete by itself was dropped (only complete boxes are held)
		given = more.call_args.kwargs["given"]
		self.assertEqual(list(given), ["SO-T"])
		self.assertEqual(
			[(r["bucket_id"], r["qty"], r["downgrade_reason"]) for r in given["SO-T"]], [("L82", 50, "Amber")]
		)
		# the run's bypass goes on to the boxes planned again on top
		self.assertEqual(more.call_args.args[5], 1)
		self.assertEqual(out["downgraded"], 50)
		self.assertEqual(out["stems"], 200)

	def test_allocate_more_saves_the_downgrade_with_its_box(self):
		order = frappe._dict(name="SO-T", customer="C", delivery_date="2026-11-27")
		given = {
			"SO-T": [
				{
					"sales_order_item": "GI",
					"item_code": "Giselle",
					"bucket_id": "L82",
					"stem_length": "72cm",
					"qty": 50,
					"length_status": "downgrade",
					"downgrade_reason": "Amber",
				}
			]
		}
		planned = [{"sales_order_item": "DB", "item_code": "Dima Bombastic", "bucket_id": "B-DB", "qty": 50}]
		with (
			patch.object(da, "_orders", return_value=[order]),
			patch.object(da.frappe, "get_all", return_value=["GI", "DB"]),
			patch.object(da, "_pending_stems", return_value=0),
			patch.object(
				da, "_plan_day", return_value=([{"sales_order": "SO-T", "allocations": planned}], {}, {}, {})
			) as plan,
			patch.object(
				da, "_add_checked", side_effect=lambda loc, so, rows, farms: sum(r["qty"] for r in rows)
			) as add,
		):
			held, n = da._allocate_more("Kapkolia", "2026-11-27", None, set(), None, given=given)
		# planned as already held: the line counts it, and its bucket's stems are not offered again
		self.assertEqual(plan.call_args.kwargs["prior"]["GI"], 50)
		self.assertEqual(plan.call_args.kwargs["taken"], {("L82", "Giselle", "72cm"): 50})
		# one save, the downgrade and the box's other lines together
		add.assert_called_once()
		self.assertEqual([r["bucket_id"] for r in add.call_args.args[2]], ["L82", "B-DB"])
		self.assertEqual((held, n), (100, 1))
