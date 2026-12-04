"""A bucket still on an earlier day's trip for its order (the trip left the farm and was closed at midnight with
the bucket never shelved) is never recorded as a load of a later day: it made a phantom trip at the farm that held
the farm against every other truck (BRT-2026-12-04-1834465)."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, today

from upande_packhouse.api.remote_transfer import transfer_scheduling as tc

TRUCK = "KDG 076V"
OPL = "OPL-ZZ-CARRY"
BUCKET = "ZZCARRY1"


class _Selected(Exception):
	"""record_truck_load found rows to record (it locks the planner first)."""


class TestLoadNotCarriedToNextDay(IntegrationTestCase):
	def setUp(self):
		if not frappe.db.exists("Vehicle", TRUCK):
			self.skipTest("no truck " + TRUCK)
		frappe.db.sql(
			"INSERT INTO `tabOrder Pick List` (name, docstatus, creation, modified) VALUES (%s, 0, NOW(), NOW())",
			OPL,
		)
		self.pli = frappe.generate_hash(length=10)
		frappe.db.sql(
			"""INSERT INTO `tabPick List Item` (name, parent, parenttype, parentfield, bucket, farm, transit_truck,
			   loaded_in_trolley, in_transit, shelved, issued, creation, modified)
			   VALUES (%s, %s, 'Order Pick List', 'items', %s, 'Torongo', %s, 1, 1, 0, 0, NOW(), NOW())""",
			(self.pli, OPL, BUCKET, TRUCK),
		)

	def tearDown(self):
		frappe.db.rollback()

	def _trip(self, day, **row):
		doc = frappe.new_doc("Bucket Request Trip")
		doc.vehicle, doc.trip_date, doc.farm, doc.status = TRUCK, day, "Torongo", "Received"
		doc.append("trip_buckets", dict({"bucket": BUCKET, "order_pick_list": OPL, "farm": "Torongo"}, **row))
		doc.flags.ignore_links = doc.flags.ignore_validate = doc.flags.ignore_mandatory = True
		doc.insert(ignore_permissions=True)

	def _selected(self):
		with patch.object(tc, "_plan_lock", side_effect=_Selected):
			try:
				tc.record_truck_load([self.pli])
			except _Selected:
				return True
		return False

	def test_a_new_load_is_recorded(self):
		self.assertTrue(self._selected())

	def test_a_bucket_left_on_yesterdays_trip_is_no_load_today(self):
		self._trip(add_days(today(), -1))
		self.assertFalse(self._selected())
		with patch.object(tc, "record_truck_load", return_value=[]) as rec, patch.object(frappe.db, "commit"):
			tc.record_missed_loads()
		self.assertNotIn(self.pli, [n for c in rec.call_args_list for n in c.args[0]])

	def test_a_bucket_taken_off_yesterdays_truck_can_load_again(self):
		self._trip(add_days(today(), -1), off_truck=1)
		self.assertTrue(self._selected())

	def test_todays_rescan_still_counts(self):
		self._trip(today())
		self.assertTrue(self._selected())
