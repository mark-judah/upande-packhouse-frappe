from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa


def _so(size=10):
	return SimpleNamespace(items=[frappe._dict(name="L1", item_code="Sweet Magic", conversion_factor=size)])


def _a(bucket, qty):
	return {"sales_order_item": "L1", "bucket_id": bucket, "qty": qty}


class UnitTestTrimmedToWholeBunches(UnitTestCase):
	"""SAL-ORD-2026-07455: fitting a mixed box cut Sweet Magic to 152 stems, then the bunch check refused the cut
	the page itself made ("152 stems is not whole bunches of 10")."""

	def _run(self, allocations, sent, placed=0, size=10):
		with patch.object(sa, "_cumulative_allocated_stems", return_value=placed):
			return sa._trimmed_to_whole_bunches(_so(size), allocations, sent)

	def test_a_cut_line_is_floored_off_its_youngest_bucket(self):
		out, notes = self._run([_a("OLD", 80), _a("MID", 52), _a("NEW", 20)], {"L1": 180})
		self.assertEqual([(a["bucket_id"], a["qty"]) for a in out], [("OLD", 80), ("MID", 52), ("NEW", 18)])
		self.assertEqual(len(notes), 1)

	def test_stems_already_on_pick_lists_count(self):
		# 40 placed + 154 = 194: 190 is whole, 4 come off
		out, _notes = self._run([_a("OLD", 100), _a("NEW", 54)], {"L1": 200}, placed=40)
		self.assertEqual(sum(a["qty"] for a in out), 150)

	def test_a_line_sent_as_it_is_is_left_for_the_check(self):
		out, notes = self._run([_a("OLD", 152)], {"L1": 152})
		self.assertEqual(out[0]["qty"], 152)
		self.assertEqual(notes, [])

	def test_whole_bunches_already(self):
		out, notes = self._run([_a("OLD", 80), _a("NEW", 70)], {"L1": 200})
		self.assertEqual(sum(a["qty"] for a in out), 150)
		self.assertEqual(notes, [])

	def test_stems_are_not_bunched(self):
		out, _notes = self._run([_a("OLD", 152)], {"L1": 200}, size=1)
		self.assertEqual(out[0]["qty"], 152)

	def test_then_the_check_passes(self):
		out, _notes = self._run([_a("OLD", 80), _a("NEW", 72)], {"L1": 200})
		with patch.object(sa, "_cumulative_allocated_stems", return_value=0):
			sa._check_whole_bunches(_so(), out)
