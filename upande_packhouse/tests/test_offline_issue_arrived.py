from types import SimpleNamespace as NS
from unittest.mock import patch

from frappe.tests import UnitTestCase

from upande_packhouse.api import offline_issue as oi


def _row(bucket, **kw):
	base = dict(
		bucket=bucket,
		issued=0,
		issued_offline=0,
		item_code="Athena",
		stem_length="62cm",
		stock_qty=100,
		shelf=None,
		not_found=0,
		in_transit=1,
		loaded_in_trolley=1,
		source_warehouse="Torongo Receiving Cold Store - KR",
		warehouse=None,
		farm="Torongo",
		arrived_at=None,
	)
	base.update(kw)
	r = NS(**base)
	r.get = lambda k, d=None: getattr(r, k, d)
	return r


class TestIssuingListArrived(UnitTestCase):
	def _list(self, rows, events=(), shelved=None):
		def get_all(doctype, **kw):
			if doctype == "Pick List Item":
				return rows
			if doctype == "Bucket Transfer Event":
				return list(events)
			return []

		with (
			patch.object(oi.frappe, "get_all", side_effect=get_all),
			patch.object(oi.frappe.db, "has_column", return_value=True),
			patch.object(
				oi.frappe.db, "get_value", side_effect=lambda dt, f, fld: (shelved or {}).get(f["bucket_id"])
			),
			patch("upande_packhouse.api.transfer_control.is_sales_farm", return_value=True),
		):
			return {b["bucket"]: b for b in oi.offline_issue_buckets("OPL-X")["buckets"]}

	def test_on_the_truck_still_on_the_way(self):
		b = self._list([_row("T1")])["T1"]
		self.assertTrue(b["in_transit"])
		self.assertFalse(b["arrived"])

	def test_arrived_stamp_is_off_the_truck(self):
		b = self._list([_row("A1", arrived_at="2026-12-15 18:27:12")])["A1"]
		self.assertFalse(b["in_transit"])
		self.assertTrue(b["arrived"])

	def test_arrived_event_is_off_the_truck(self):
		b = self._list([_row("A2")], events=["a2"])["A2"]
		self.assertFalse(b["in_transit"])
		self.assertTrue(b["arrived"])

	def test_shelved_after_arrival_shows_its_shelf(self):
		b = self._list([_row("A3", arrived_at="2026-12-15 18:27:12")], shelved={"A3": "KPK-I40T"})["A3"]
		self.assertFalse(b["in_transit"])
		self.assertFalse(b["arrived"])
		self.assertEqual(b["shelf"], "KPK-I40T")
