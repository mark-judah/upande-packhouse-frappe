import datetime
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api.v2 import shelving_performance as sp

TUNNEL = "Kapkolia  GH Tunnel - KR"


def _row(bucket, gh, variety, source="Receiving", farm="Kapkolia", minute=0):
	return frappe._dict(
		bucket=bucket,
		farm=farm,
		source=source,
		received_by="justine",
		greenhouse_wh=gh,
		at=datetime.datetime(2026, 12, 16, 15, 45 + minute),
		variety=variety,
		stems=50,
	)


class UnitTestReceivingControlPoint(UnitTestCase):
	"""Kapkolia's tunnel is QC'd at Kapkolia and kept in Chepsito's cold room: its receipts count at Chepsito, once
	even when the bucket also arrived there by a transfer the same day; other greenhouses stay where they are."""

	def setUp(self):
		if "upande_quality" not in frappe.get_installed_apps():
			self.skipTest("needs upande_quality (Production Settings, Grade B, receiving points)")
		super().setUp()

	def _receipts(self, rows, farms=None):
		points = [frappe._dict(greenhouse=TUNNEL, item_group=None, receiving_farm="Chepsito")]
		a = {"from_date": "2026-12-16", "to_date": "2026-12-16", "greenhouses": []}
		with (
			patch.object(sp.frappe.db, "sql", return_value=rows),
			patch.object(sp, "_control_points", return_value=points),
			patch.object(sp, "_greenhouse_of", return_value={}),
			patch.object(sp.frappe, "get_cached_value", return_value="Fillers"),
		):
			return sp._receipts(a, farms)

	def test_the_tunnel_counts_at_chepsito(self):
		out = self._receipts([_row("A", TUNNEL, "Veronica"), _row("B", "Kapkolia GH 01 - KR", "Athena")])
		self.assertEqual({r["bucket"]: r["farm"] for r in out}, {"A": "Chepsito", "B": "Kapkolia"})

	def test_kapkolia_no_longer_lists_them(self):
		out = self._receipts([_row("A", TUNNEL, "Veronica")], farms={"Kapkolia"})
		self.assertEqual(out, [])

	def test_a_transfer_into_chepsito_the_same_day_is_the_same_receipt(self):
		out = self._receipts(
			[
				_row("A", TUNNEL, "Veronica"),
				_row(
					"A", "Kapkolia Receiving Cold Store - KR", "Veronica", "Remote Transfers", "Chepsito", 12
				),
			]
		)
		self.assertEqual(len(out), 1)
		self.assertEqual(out[0]["source"], "Receiving")
