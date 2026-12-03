"""Substitute on a spec line: a spec variety of another colour that no other line of the order carries stands
in for the ordered variety (FLAMINGO UK's BRIGHT MIX: Madam Cerise ordered, the spec's Wendy Kristy is Pink Bi).
Same-colour spec varieties still come first and alone when there are any."""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api.v2 import allocation_playground as pg
from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da

COLOUR = {
	"Madam Red": "Red",
	"Copacabana": "Orange",
	"Onfire": "Orange",
	"Green Dragon": "Green",
	"Madam Cerise": "Cerise",
	"Wendy Kristy": "Pink Bi",
	"Alicia": "Cerise",
}
LINE = frappe._dict(
	parent="SO-T",
	item_code="Madam Cerise",
	custom_length="52cm",
	custom_line="BRIGHT MIX",
	item_group="Standard Roses",
	stock_qty=1400,
	custom_number_of_boxes=10,
	conversion_factor=7,
	custom_mixed_box=0,
	custom_mixed_bunch=1,
)


def _offered(spec, slots=()):
	looked = []

	def stock_of(farms, names):
		looked.append(list(names))
		return []

	def get_all(doctype, filters=None, fields=None, pluck=None, **kw):
		if doctype == "Sales Order Item":
			return ["Madam Red", "Copacabana", "Green Dragon"]
		if doctype == "Spec Approved Variety":
			return [frappe._dict(variety=v, colour=c) for v, c in slots]
		return []

	approved = [frappe._dict(variety=v, is_primary=1) for v in spec]
	with (
		patch.object(da, "_sub_memo", return_value=None),
		patch.object(da.frappe.db, "get_value", side_effect=[LINE, "FLAMINGO UK"]),
		patch.object(da.sa, "_get_production_config", return_value={"farms_by_location": {"K": ["K"]}}),
		patch.object(da.sa, "_cumulative_allocated_stems", return_value=0),
		patch.object(da.frappe, "get_cached_value", side_effect=lambda dt, n, f: COLOUR.get(n, "")),
		patch.object(da, "_crops", return_value={}),
		patch.object(da.sa, "approved_varieties_for", return_value=("spec", approved)),
		patch.object(
			da,
			"_item_info",
			side_effect=lambda items=None, groups=None: {v: {"color": COLOUR[v]} for v in items or []},
		),
		patch.object(da.frappe, "get_all", side_effect=get_all),
		patch.object(da, "_stock_of", side_effect=stock_of),
		patch.object(pg, "amber_from_days", return_value=5),
		patch.object(da, "_waiting_release", return_value=set()),
		patch.object(da, "_group_family", return_value=([], "")),
		patch.object(da, "_owned_elsewhere", return_value=set()),
		patch.object(da, "_add_stems", return_value=0),
		patch.object(da, "_pending_stems", return_value=0),
		patch.object(da, "_spec_varieties", return_value=[]),
		patch.object(da, "_option_specs", return_value=[]),
	):
		da.get_shortage_substitutes("soi-1", "K")
	return looked[0]


class UnitTestSpecSlotSubstitutes(UnitTestCase):
	def test_the_spec_variety_of_the_unordered_colour_is_offered(self):
		spec = ["Madam Red", "Copacabana", "Green Dragon", "Madam Cerise", "Wendy Kristy", "Onfire"]
		self.assertEqual(_offered(spec), ["Madam Cerise", "Wendy Kristy"])

	def test_a_same_colour_spec_variety_is_offered_alone(self):
		spec = ["Madam Red", "Madam Cerise", "Alicia", "Wendy Kristy"]
		self.assertEqual(_offered(spec), ["Madam Cerise", "Alicia"])


class UnitTestSpecRowColour(UnitTestCase):
	def test_a_variety_the_spec_puts_in_the_cerise_slot_is_offered_alone(self):
		spec = ["Madam Red", "Madam Cerise", "Wendy Kristy", "Alicia", "Onfire"]
		self.assertEqual(
			_offered(spec, slots=[("Wendy Kristy", "Cerise")]), ["Madam Cerise", "Wendy Kristy", "Alicia"]
		)


class UnitTestAddOnTop(UnitTestCase):
	"""Add variety on top: the added variety takes all the line does not hold yet, whatever its own variety
	still has free (Copacabana holds 700 of 1,400 with 1,250 free; Onfire's 380 go in beside it)."""

	def _add(self, keeps_free):
		sub = {
			"needed": 1400,
			"held": 700,
			"own_free": 1250,
			"keeps_free": keeps_free,
			"variety": "Copacabana",
		}
		with (
			patch.object(da.frappe.db, "get_value", return_value="SO-T"),
			patch.object(da, "_share_split", return_value={"parts": [{"sales_order_item": "new"}]}) as share,
			patch.object(da, "_hold_lines", return_value=1),
			patch.object(da, "_split_commit"),
		):
			da._add_remainder("soi-1", "K", "Onfire", sub, {"free": 380})
		return share.call_args.args[2]

	def test_on_top_the_variety_takes_its_free_stems(self):
		self.assertEqual(self._add(0), 380)

	def test_without_on_top_a_line_that_fills_itself_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._add(1250)


class TestSpecRowColourShown(UnitTestCase):
	def test_spec_varieties_carry_the_row_colour(self):
		from unittest.mock import patch

		from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da

		rows = [frappe._dict(variety="Wendy Kristy", is_primary=0, idx=5, colour="Cerise")]
		with (
			patch.object(da.frappe, "get_all", return_value=rows),
			patch.object(da.frappe, "get_cached_value", return_value="Pink Bi"),
		):
			self.assertEqual(da._spec_varieties_read("S")[0]["color"], "Cerise")
