from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.mobile import api
from upande_packhouse.upande_packhouse.page.sales_allocation import sales_allocation as sa1

# OPL-2026-11730: 1,614 of a 2,352-stem Pink Ice line, every bucket issued, the rest of the line not allocated yet.
# Issued in full, it is submitted: the rest of the line follows on a later pick list. The database is mocked.


def _opl(rows, **kw):
	return frappe._dict(name="OPL-1", sales_order="SO-1", table_ytkc=[frappe._dict(r) for r in rows], **kw)


class TestSubmitFullyIssued(UnitTestCase):
	def _blockers(self, opl, lines_follow, mixed=False, short=("5r2k3j42qm (2014/2352 stems)",)):
		with (
			patch.object(sa1.frappe, "get_all", return_value=["L1"] if mixed else []),
			patch.object(sa1, "opl_short_lines", return_value=list(short)),
			patch(
				"upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2.not_found_blockers",
				return_value=[],
			),
		):
			return sa1.opl_submit_blockers(opl, lines_follow=lines_follow)

	def test_a_short_line_waits_while_buckets_are_left(self):
		opl = _opl([{"bucket": "B1", "issued": 1}])
		self.assertEqual(len(self._blockers(opl, lines_follow=False)), 1)

	def test_issued_in_full_the_rest_follows(self):
		opl = _opl([{"bucket": "B1", "issued": 1}])
		self.assertEqual(self._blockers(opl, lines_follow=True), [])

	def test_a_mixed_box_waits_for_its_whole_mix(self):
		opl = _opl([{"bucket": "B1", "issued": 1, "sales_order_item": "L1"}])
		self.assertEqual(len(self._blockers(opl, lines_follow=True, mixed=True)), 1)

	def test_a_mix_group_on_the_pick_list_waits_too(self):
		opl = _opl([{"bucket": "B1", "issued": 1}], mix_group="1")
		self.assertEqual(len(self._blockers(opl, lines_follow=True)), 1)

	def test_a_mix_with_its_not_found_bucket_replaced_goes_on(self):
		# 2927ac not found on OPL-2026-11925, replaced with KYFU2Q: the row now holds KYFU2Q, not flagged, and
		# its allocation moved with it -- the mix is full
		opl = _opl(
			[{"bucket": "KYFU2Q", "issued": 1, "not_found": 0, "sales_order_item": "L1"}], mix_group="1"
		)
		self.assertEqual(self._blockers(opl, lines_follow=True, short=()), [])

	def test_a_bucket_on_a_truck_still_waits(self):
		opl = _opl([{"bucket": "B1", "in_transit": 1}])
		self.assertTrue(self._blockers(opl, lines_follow=True))

	def _submit(self, progress):
		doc = MagicMock()
		doc.flags = frappe._dict()
		with (
			patch.object(api.frappe.db, "get_value", return_value=0),
			patch.object(api, "_pack_waiting_min_pct", return_value=100),
			patch.object(
				api,
				"_issued_stems",
				return_value={"OPL-1": {"issued": 1614, "total": 1614, "pct": 100, "moving": 0}},
			),
			patch.object(api, "_issue_progress", return_value={"OPL-1": progress}),
			patch.object(api.frappe, "get_doc", return_value=doc),
			patch.object(sa1, "opl_submit_blockers", return_value=[]) as blk,
			patch.object(api.frappe.db, "commit"),
		):
			api._submit_for_packing(["OPL-1"])
		return doc, blk

	def test_issued_in_full_is_submitted(self):
		doc, blk = self._submit({"total": 3, "issued": 3})
		self.assertTrue(blk.call_args.kwargs["lines_follow"])
		self.assertTrue(doc.flags.ignore_opl_submit_checks)
		doc.submit.assert_called_once()

	def test_complete_boxes_issued_while_another_waits_stay_open(self):
		# boxes 1-2 complete and issued, box 3's bucket still on a truck: the pick list stays a draft, so the
		# complete boxes are packed now (Progressive Issuing) and the third is issued when it arrives
		doc = MagicMock()
		doc.flags = frappe._dict()
		with (
			patch.object(api.frappe.db, "get_value", return_value=0),
			patch.object(api, "_pack_waiting_min_pct", return_value=100),
			patch.object(
				api,
				"_issued_stems",
				return_value={"OPL-1": {"issued": 400, "total": 600, "pct": 67, "moving": 1}},
			),
			patch.object(api, "_issue_progress", return_value={"OPL-1": {"total": 3, "issued": 2}}),
			patch.object(api.frappe, "get_doc", return_value=doc),
		):
			api._submit_for_packing(["OPL-1"])
		doc.submit.assert_not_called()
