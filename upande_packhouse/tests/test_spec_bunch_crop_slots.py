from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import spec_autofill

# A bunch's slots are a colour of one crop: a white rose and white gypsophila in the same bunch are both in it
# (CARHY bunch 2: Athena + Xlence), never one substituting for the other. Two white roses still substitute.

GROUPS = {
	"Athena": "Standard Roses - Intermediate",
	"Snowstorm": "Standard Roses - Intermediate",
	"Xlence": "Gypsophila",
}


def _spec(avs, bis):
	return SimpleNamespace(
		approved_varieties=[
			frappe._dict(name=f"av{i}", bunch_id="2", variety=v, colour="White", is_primary=p)
			for i, (v, p) in enumerate(avs)
		],
		box_items=[
			frappe._dict(bunch_id="2", bunch_type="Mixed Bunch", stems_per_bunch=st, pack_rate=pr)
			for st, pr in bis
		],
	)


class UnitTestSpecBunchCropSlots(UnitTestCase):
	def _shape(self, doc):
		frappe.flags.spec_crop_of = {}
		with (
			patch.object(spec_autofill.frappe.db, "get_value", side_effect=lambda dt, n, f: GROUPS.get(n)),
			patch(
				"upande_packhouse.api.v2.core.rose.rose_type",
				side_effect=lambda g: "standard" if g and g.startswith("Standard") else None,
			),
		):
			return spec_autofill._bunch_shape(doc)

	def test_a_white_rose_and_white_gypsophila_are_both_in_the_bunch(self):
		_aware, bunches, issues = self._shape(_spec([("Athena", 1), ("Xlence", 0)], [(10, 90), (2, 18)]))
		self.assertEqual(issues, [])
		slots = bunches[0]["slots"]
		self.assertEqual([[c.variety for c in s["candidates"]] for s in slots], [["Athena"], ["Xlence"]])
		self.assertEqual([s["box_item"].pack_rate for s in slots], [90, 18])

	def test_two_white_roses_still_substitute(self):
		_aware, bunches, _issues = self._shape(_spec([("Athena", 1), ("Snowstorm", 0)], [(10, 90)]))
		self.assertEqual(
			[[c.variety for c in s["candidates"]] for s in bunches[0]["slots"]], [["Athena", "Snowstorm"]]
		)
