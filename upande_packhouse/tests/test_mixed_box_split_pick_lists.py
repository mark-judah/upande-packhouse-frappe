from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.mobile import api

LINES = ["peach", "rebecca", "lyrica", "bellalinda", "giselle"]  # one mixed box: 5 x 40 stems

# SAL-ORD-2026-07476: four varieties issued on OPL-2026-12253, Peach Dimension on OPL-2026-12292
ROWS = {
	"OPL-A": [
		frappe._dict(sales_order_item=x, stock_qty=40, issued=1, not_found=0)
		for x in ("rebecca", "lyrica", "bellalinda", "giselle")
	],
	"OPL-B": [frappe._dict(sales_order_item="peach", stock_qty=40, issued=1, not_found=0)],
}
OPL = frappe._dict(sales_order="SO-1", mix_group="1", bunch_group=None, short_accepted=0)
SO_ITEMS = [
	frappe._dict(
		name=x,
		stock_qty=40,
		custom_number_of_boxes=1,
		custom_packrate=0,
		custom_packrate_mixed_box=40,
		custom_mixed_box=1,
		custom_mixed_bunch=0,
	)
	for x in LINES
]


def _get_all(doctype, filters=None, fields=None, pluck=None, **kw):
	if doctype == "Pick List Item":
		parents = filters["parent"]
		parents = parents[1] if isinstance(parents, list) else [parents]
		return [r for p in parents for r in ROWS.get(p, [])]
	if doctype == "Sales Order Item":
		return LINES if pluck else SO_ITEMS
	if doctype == "Order Pick List":
		return ["OPL-B"] if filters.get("name") == ["!=", "OPL-A"] else ["OPL-A"]
	return []


class TestMixedBoxOverPickLists(UnitTestCase):
	"""A mixed box whose lines were released on two pick lists packs once all of it is issued, on either list."""

	def _full_boxes(self, opl):
		with (
			patch.object(api.frappe, "get_all", side_effect=_get_all),
			patch.object(api.frappe.db, "get_value", return_value=OPL),
		):
			return api._issued_full_boxes(opl)

	def test_each_pick_list_sees_the_whole_box(self):
		# before: OPL-B (Peach only) said "Full boxes only: 0 stems (0 box(es))", OPL-A could not fill it either
		self.assertEqual(self._full_boxes("OPL-B"), (1, 200))
		self.assertEqual(self._full_boxes("OPL-A"), (1, 200))

	def test_a_line_not_issued_yet_still_holds_the_box(self):
		ROWS["OPL-B"][0].issued = 0
		try:
			self.assertEqual(self._full_boxes("OPL-A")[0], 0)
		finally:
			ROWS["OPL-B"][0].issued = 1

	def _cap_error(self, opl, packed, incoming, packed_elsewhere=0):
		siblings = ["OPL-A", "OPL-B"] if opl == "OPL-A" else ["OPL-B", "OPL-A"]
		caps = {
			"OPL-A": {"issued": 160.0, "total": 160.0, "pct": 100, "moving": 0},
			"OPL-B": {"issued": 40.0, "total": 40.0, "pct": 100, "moving": 0},
		}
		with (
			patch.object(api, "_mix_siblings", return_value=siblings),
			patch.object(api, "_issued_stems", side_effect=lambda names: {n: caps[n] for n in names}),
			patch.object(api, "_packed_on", return_value=packed_elsewhere) as packed_on,
			patch.object(api, "_complete_boxes_error", return_value=None),
			patch.object(api, "_issued_full_boxes", return_value=(1, 200.0)),
			patch.object(api.frappe.db, "get_value", return_value=["1", None]),
		):
			got = api._issued_cap_error(opl, packed, incoming)
		packed_on.assert_called_once_with([s for s in siblings if s != opl])
		return got

	def test_the_whole_box_packs_on_the_pick_list_with_one_line(self):
		self.assertIsNone(self._cap_error("OPL-B", 0, 200))

	def test_a_box_packed_on_the_other_pick_list_is_not_packed_again(self):
		why = self._cap_error("OPL-A", 0, 40, packed_elsewhere=200)
		self.assertIn("Full boxes only: 200 stems", why)


class TestMixSiblings(UnitTestCase):
	def test_a_straight_pick_list_is_on_its_own(self):
		with patch.object(
			api.frappe.db,
			"get_value",
			return_value=frappe._dict(sales_order="SO-1", mix_group=None, bunch_group=None),
		):
			self.assertEqual(api._mix_siblings("OPL-A"), ["OPL-A"])

	def test_the_orders_live_pick_lists_of_the_same_mix(self):
		with (
			patch.object(api.frappe.db, "get_value", return_value=OPL),
			patch.object(api.frappe, "get_all", return_value=["OPL-B"]) as ga,
		):
			self.assertEqual(api._mix_siblings("OPL-A"), ["OPL-A", "OPL-B"])
		f = ga.call_args.kwargs["filters"]
		self.assertEqual(f["sales_order"], "SO-1")
		self.assertEqual(f["mix_group"], "1")
		self.assertEqual(f["docstatus"], ["!=", 2])
