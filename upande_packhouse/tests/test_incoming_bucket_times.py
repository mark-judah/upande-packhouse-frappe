from datetime import datetime
from unittest.mock import patch

from frappe.tests import UnitTestCase

from upande_packhouse.api.v2 import allocation_revise as ar


def t(s):
	return datetime.strptime(s, "%Y-%m-%d %H:%M")


class TestBucketTimes(UnitTestCase):
	"""A bucket on its way to the shelf on the shortages: when this fill was harvested, and received."""

	def _times(self, rows, refused=()):
		def sql(query, *a, **kw):
			return list(refused) if "Shelving refused" in query else rows

		with (
			patch.object(ar.frappe.db, "sql", side_effect=sql),
			patch.object(ar.frappe.db, "table_exists", return_value=True),
			patch.object(ar.frappe.utils, "get_fullname", side_effect=lambda u: u.title()),
		):
			return ar.bucket_times({"B1"}, "2026-12-01")["B1"]

	def _refusal(self, at, reason="The shelf is full."):
		return ar.frappe._dict(
			bucket="b1", event_time=at, shelf="KPK-N2M", farm="Kapkolia", user="joel", details=reason
		)

	def test_latest_refused_shelving_of_this_fill(self):
		got = self._times(
			[("B1", "Harvesting", t("2026-12-14 08:15")), ("B1", "Receiving", t("2026-12-14 15:14"))],
			refused=[
				# the previous fill's refusal is not this one's
				self._refusal("2026-12-10 16:00:00", "old"),
				self._refusal("2026-12-14 16:00:00", "Duplicate"),
				self._refusal("2026-12-14 18:35:25"),
			],
		)
		self.assertEqual(
			got["refused"],
			{
				"at": "2026-12-14 18:35:25",
				"shelf": "KPK-N2M",
				"farm": "Kapkolia",
				"user": "Joel",
				"reason": "The shelf is full.",
			},
		)

	def test_never_refused(self):
		got = self._times([("B1", "Harvesting", t("2026-12-14 08:15"))])
		self.assertNotIn("refused", got)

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
			[
				("B1", "Harvesting", t("2026-12-14 08:15")),
				("B1", "Receiving Quarantined", t("2026-12-14 16:00")),
			]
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
