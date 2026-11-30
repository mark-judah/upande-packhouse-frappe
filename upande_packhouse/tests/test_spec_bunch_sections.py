"""Sales Allocation shows a mix the way its box is packed: each line in its spec bunch (COOP-00152-12: mixed
bunches 6 and 7, mono bunches 1-5), with its slot's primary and the spec's other varieties for it."""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

SPEC = "COOP-00152-12  42CM"
BOX = [
	("6", "Mixed Bunch", 1),
	("7", "Mixed Bunch", 5),
	("1", "Mono Bunch", 9),
	("4", "Mono Bunch", 12),
]
VARS = [
	("6", "Aqua", "Pink", 1),
	("6", "Athena", "White", 1),
	("7", "Furiosa", "Red", 1),
	("7", "Moonwalk", "Yellow", 1),
	("1", "Furiosa", "Red", 1),
	("4", "Tropical Amazon", "Orange", 1),
	("4", "Copacabana", "Orange", 0),
]
COLOURS = {"Red Calypso": "Red", "Furiosa": "Red", "Copacabana": "Orange", "Tropical Amazon": "Orange"}


def _line(idx, item, bunch_group=None, mix_group=None):
	return {
		"sales_order_item": f"L{idx}",
		"idx": idx,
		"item_code": item,
		"specification": SPEC,
		"custom_mixed_bunch": 1 if bunch_group else 0,
		"custom_mixed_box": 1,
		"custom_bunch_group": bunch_group,
		"custom_mix_group": mix_group or "M1",
	}


def _get_all(doctype, filters=None, fields=None, order_by=None):
	if doctype == "Spec Box Item":
		return [frappe._dict(parent=SPEC, idx=i, bunch_id=b, bunch_type=t, length="42cm") for b, t, i in BOX]
	if doctype == "Spec Approved Variety":
		return [
			frappe._dict(parent=SPEC, idx=n, bunch_id=b, variety=v, colour=c, is_primary=p)
			for n, (b, v, c, p) in enumerate(VARS, 1)
		]
	return [frappe._dict(name=k, custom_color=v) for k, v in COLOURS.items()]


class UnitTestSpecBunchSections(UnitTestCase):
	def _run(self, items):
		with (
			patch.object(sa.frappe, "get_all", side_effect=_get_all),
			patch("upande_packhouse.spec_autofill._crop_of", return_value="standard"),
		):
			sa._spec_bunches(items)
		return {i["sales_order_item"]: i for i in items}

	def test_lines_sit_in_their_spec_bunch(self):
		out = self._run(
			[
				_line(1, "Aqua", f"{SPEC}::6"),
				_line(2, "Furiosa", f"{SPEC}::7"),
				_line(3, "Furiosa"),
				_line(4, "Tropical Amazon"),
			]
		)
		self.assertEqual([out[k]["spec_bunch"] for k in ("L1", "L2", "L3", "L4")], ["6", "7", "1", "4"])
		self.assertEqual(out["L3"]["spec_bunch_type"], "Mono Bunch")
		self.assertEqual(out["L4"]["spec_alts"], ["Copacabana"])

	def test_an_alternate_shows_the_primary_it_replaces(self):
		out = self._run([_line(1, "Copacabana")])
		self.assertEqual(out["L1"]["spec_bunch"], "4")
		self.assertEqual(out["L1"]["spec_primary"], "Tropical Amazon")

	def test_a_variety_the_spec_does_not_list(self):
		# substituted on mixed bunch 7: the Red slot; added beside mono Furiosa: Furiosa's bunch
		out = self._run(
			[
				_line(1, "Red Calypso", f"{SPEC}::7"),
				_line(2, "Furiosa"),
				_line(3, "Red Calypso"),
			]
		)
		self.assertEqual(out["L1"]["spec_bunch"], "7")
		self.assertEqual(out["L1"]["spec_primary"], "Furiosa")
		self.assertEqual(out["L3"]["spec_bunch"], "1")

	def test_a_substitute_takes_the_mono_bunch_left_free(self):
		out = self._run([_line(1, "Red Calypso"), _line(2, "Tropical Amazon")])
		self.assertEqual(out["L1"]["spec_bunch"], "1")
		self.assertEqual(out["L2"]["spec_bunch"], "4")
