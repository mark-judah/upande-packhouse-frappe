from datetime import date
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api.v2 import allocation_revise as ar


def _cut(bucket, day, stems=40):
	return frappe._dict(
		bucket_id=bucket,
		stock_entry_type="Harvesting",
		posting_date=day,
		creation=f"{day} 10:31:25",
		farm="Simotwo",
		warehouse="Simotwo GH 03 - KR",
		variety="Ariya",
		stems=stems,
		stem_length="52cm",
	)


class TestOldHarvestNotComing(UnitTestCase):
	"""f1ad94: 40 Ariya 52cm harvested at Simotwo GH 03 on 4 Dec, never received. Shelving refuses a receiving
	more than a day after the harvest, so on 15 Dec it is not stock on its way."""

	def _stages(self, rows):
		with (
			patch.object(ar, "today", return_value="2026-12-15"),
			patch.object(ar.pg, "_stock_farms", return_value=["Simotwo"]),
			patch.object(ar.stock, "bucket_rows", return_value=[]),
			patch.object(ar.received, "received_unshelved", return_value=[]),
			patch.object(ar, "_cycle_rows", return_value=rows),
			patch.object(ar.stock, "_config", return_value={"discard_age": 14}),
			patch(
				"upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2.longest_discard_age",
				return_value=14,
			),
			patch.object(ar.frappe.db, "sql", return_value=[]),
			patch.object(ar, "bucket_times", return_value={}),
		):
			places = {}
			out = ar.stock_stages("Kapkolia", {"Ariya"}, places=places)
		return out[("Ariya", "52cm")]["harvested"], places

	def test_an_eleven_day_old_harvest_is_not_coming(self):
		harvested, places = self._stages([_cut("f1ad94", date(2026, 12, 4))])
		self.assertEqual(harvested, 0)
		self.assertEqual(places, {})

	def test_today_and_yesterday_are(self):
		harvested, _ = self._stages(
			[_cut("NEW1", date(2026, 12, 15)), _cut("NEW2", date(2026, 12, 14), stems=60)]
		)
		self.assertEqual(harvested, 100)
