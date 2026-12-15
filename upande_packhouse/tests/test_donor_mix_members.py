from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da


def _m(name, item, stems, boxes=5):
	return frappe._dict(
		name=name,
		idx=0,
		item_code=item,
		item_name=item,
		custom_length="52cm",
		original_stock_qty=stems,
		custom_number_of_boxes=boxes,
		custom_mixed_box=1,
		custom_mixed_bunch=0,
		custom_packrate=0,
		custom_packrate_mixed_box=stems / boxes,
	)


class TestDonorMixMembers(UnitTestCase):
	"""A mixed donor line lists its box's varieties with stems held, ordered and per box."""

	def test_mixed_box_members(self):
		row = frappe._dict(
			parent="SO-1",
			custom_mixed_box=1,
			custom_mixed_bunch=0,
			custom_mix_group="M1",
			custom_bunch_group="",
		)
		held = {"a": 200, "b": 120}
		with (
			patch.object(
				da.frappe, "get_all", return_value=[_m("a", "Ariya", 200), _m("b", "Athena", 200)]
			) as ga,
			patch.object(da.sa, "_cumulative_allocated_stems", side_effect=lambda s: held[s]),
			patch.object(da, "_pending_stems", return_value=0),
		):
			got = da._donor_mix(row)
		self.assertEqual(ga.call_args.kwargs["filters"], {"parent": "SO-1", "custom_mix_group": "M1"})
		self.assertEqual(
			[(g["item_code"], g["held"], g["ordered"], g["per_box"]) for g in got],
			[("Ariya", 200, 200, 40), ("Athena", 120, 200, 40)],
		)

	def test_straight_line_has_no_mix(self):
		row = frappe._dict(parent="SO-1", custom_mixed_box=0, custom_mixed_bunch=0)
		self.assertEqual(da._donor_mix(row), [])
