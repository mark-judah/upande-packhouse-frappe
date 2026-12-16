# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import so_update_items as su


def _so(*lines):
	return SimpleNamespace(
		items=[frappe._dict(name=n, idx=i + 1, item_code=c) for i, (n, c) in enumerate(lines)]
	)


class UnitTestVarietySwap(UnitTestCase):
	"""Update Items: a line that keeps its place but names another variety takes it while nothing holds the line."""

	def test_an_unallocated_line_takes_the_new_variety(self):
		so = _so(("L1", "Athena"), ("L2", "Moonwalk"))
		items = [{"docname": "L1", "item_code": "Explorer"}, {"docname": "L2", "item_code": "Moonwalk"}]
		with patch.object(su, "_allocated", return_value=None):
			self.assertEqual(su.variety_swaps(so, items), {"L1": "Explorer"})

	def test_an_allocated_line_is_refused(self):
		so = _so(("L1", "Athena"))
		with patch.object(su, "_allocated", return_value="stems are allocated to it"):
			with self.assertRaises(frappe.ValidationError):
				su.variety_swaps(so, [{"docname": "L1", "item_code": "Explorer"}])

	def test_new_lines_and_unchanged_lines_are_not_swaps(self):
		so = _so(("L1", "Athena"))
		items = [{"docname": "L1", "item_code": "Athena"}, {"item_code": "Explorer"}]
		with patch.object(su, "_allocated", side_effect=AssertionError("not asked")):
			self.assertEqual(su.variety_swaps(so, items), {})
