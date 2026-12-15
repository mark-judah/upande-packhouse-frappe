from datetime import datetime
from unittest.mock import patch

from frappe.tests import UnitTestCase

from upande_packhouse.api.v2 import allocation_revise as ar


def t(s):
	return datetime.strptime(s, "%Y-%m-%d %H:%M")


class TestBucketTimes(UnitTestCase):
	"""A bucket on its way to the shelf on the shortages: when this fill was harvested, and received."""

	def _times(self, rows):
		with patch.object(ar.frappe.db, "sql", return_value=rows):
			return ar.bucket_times({"B1"}, "2026-12-01")["B1"]

	def test_received_fill_times(self):
		got = self._times(
			[
				# the previous fill, harvested and received
				("B1", "Harvesting", t("2026-12-10 07:00")),
				("B1", "Receiving", t("2026-12-10 15:00")),
				# this fill: two harvest scans, then received
				("B1", "Harvesting", t("2026-12-14 08:15")),
				("B1", "Harvesting", t("2026-12-14 09:40")),
				("B1", "Receiving", t("2026-12-14 15:14")),
			]
		)
		self.assertEqual(got, {"harvested_at": "2026-12-14 08:15:00", "received_at": "2026-12-14 15:14:00"})

	def test_quarantine_counts_as_received(self):
		got = self._times(
			[("B1", "Harvesting", t("2026-12-14 08:15")), ("B1", "Receiving Quarantined", t("2026-12-14 16:00"))]
		)
		self.assertEqual(got["received_at"], "2026-12-14 16:00:00")

	def test_harvested_not_received_has_no_receipt(self):
		got = self._times(
			[
				("B1", "Harvesting", t("2026-12-10 07:00")),
				("B1", "Receiving", t("2026-12-10 15:00")),
				("B1", "Harvesting", t("2026-12-15 10:05")),
			]
		)
		self.assertEqual(got, {"harvested_at": "2026-12-15 10:05:00", "received_at": ""})
