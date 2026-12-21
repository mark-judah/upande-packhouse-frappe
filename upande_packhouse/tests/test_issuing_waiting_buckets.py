from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api import offline_issue

# A bucket still at its remote farm (or on the truck) is replaced at issuing without scanning its shelf: the shelf
# is at that farm. One that is here still needs its shelf scanned.


def _row(**kw):
	base = dict(
		parent="OPL-1",
		issued=0,
		shelved=0,
		custom_ready_for_packing=0,
		awaiting_transfer=0,
		farm="Kapkolia",
		source_warehouse="Kapkolia Receiving Cold Store - KR",
	)
	base.update(kw)
	return frappe._dict(base)


class UnitTestNotArrivedReport(UnitTestCase):
	def _report(self, row, station="Kapkolia"):
		with patch.object(offline_issue.frappe.db, "get_value", return_value=row):
			return offline_issue._not_arrived_report("pli-1", station)

	def test_waiting_for_transfer_needs_no_shelf_scan(self):
		self.assertEqual(
			self._report(_row(awaiting_transfer=1, farm="Chepsito")), {"scanned_shelf": "", "shelf_photo": ""}
		)

	def test_still_at_another_farm_needs_no_shelf_scan(self):
		self.assertIsNotNone(
			self._report(_row(farm="Chepsito", source_warehouse="Chepsito Receiving Cold Store - KR"))
		)

	def test_here_needs_its_shelf_scanned(self):
		self.assertIsNone(self._report(_row()))

	def test_shelved_here_needs_its_shelf_scanned(self):
		self.assertIsNone(self._report(_row(awaiting_transfer=1, farm="Chepsito", shelved=1)))
