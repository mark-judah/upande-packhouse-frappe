"""Progressive Issuing: a draft pick list of a partly allocated mix (WR03 COOL MIX, 20 of 28 boxes allocated, 15
on the shelf, 5 still coming) issues its complete boxes -- its lines being short of the boxes still to allocate
no longer closes it, with or without Allow Partial Packing."""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import progressive
from upande_packhouse.upande_packhouse.page.sales_allocation import sales_allocation as sa1
from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa


class UnitTestProgressivePartialPacking(UnitTestCase):
	def _short(self, partial, complete=20):
		opl = frappe._dict(mix_group="1", bunch_group=None, short_accepted=0, table_ytkc=[])
		with (
			patch.object(progressive.frappe, "get_doc", return_value=opl),
			patch.object(sa, "_box_lines_of", return_value={"L1", "L2", "L3"}),
			patch.object(sa, "partial_packing_on", return_value=partial),
			patch.object(sa, "complete_boxes", return_value=(complete, complete * 720.0)),
			patch.object(sa1, "opl_short_lines", return_value=["L1 (5760/8064 stems)"]),
		):
			return progressive._short("OPL-T")

	def test_partial_packing_issues_the_complete_boxes(self):
		self.assertFalse(self._short(partial=True))

	def test_without_partial_packing_the_complete_boxes_issue_too(self):
		self.assertFalse(self._short(partial=False))

	def test_no_complete_box_allocated_still_waits(self):
		self.assertTrue(self._short(partial=True, complete=0))
