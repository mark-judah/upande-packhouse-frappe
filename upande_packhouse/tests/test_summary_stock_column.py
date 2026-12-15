from typing import ClassVar
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api.v2 import allocation_teams as at


class TestSummaryStock(UnitTestCase):
	"""The Confirmation Summary's Stock column: free stems at the line's length and every longer one."""

	STOCK: ClassVar[dict] = {
		"Moonwalk": [(42, 200.0), (52, 300.0), (62, 100.0), (72, 50.0)],
		"Aqua": [(52, 80.0)],
	}

	def test_its_length_and_longer(self):
		self.assertEqual(at._stock_from(self.STOCK, "Moonwalk", "52cm"), 450.0)
		self.assertEqual(at._stock_from(self.STOCK, "Moonwalk", "42cm"), 650.0)
		self.assertEqual(at._stock_from(self.STOCK, "Moonwalk", "72cm"), 50.0)

	def test_the_hover_lists_each_length_from_the_lines_up(self):
		self.assertEqual(
			at._stock_by_length(self.STOCK, "Moonwalk", "52cm"),
			[["Moonwalk-52cm", 300], ["Moonwalk-62cm", 100], ["Moonwalk-72cm", 50]],
		)
		self.assertEqual(at._stock_by_length(self.STOCK, "Moonwalk", "82cm"), [])

	def test_shorter_stems_and_other_varieties_do_not_count(self):
		self.assertEqual(at._stock_from(self.STOCK, "Moonwalk", "82cm"), 0)
		self.assertEqual(at._stock_from(self.STOCK, "Aqua", "62cm"), 0)
		self.assertEqual(at._stock_from(self.STOCK, "Wham", "52cm"), 0)

	def test_free_stock_leaves_out_allocated_and_aged_stems(self):
		rows = [
			frappe._dict(variety="Aqua", stem_length="52cm", free=100.0, aged_stems=0.0),
			frappe._dict(variety="Aqua", stem_length="62cm", free=60.0, aged_stems=60.0),
		]
		frappe.local.pg_summary_shelf_stock = None
		with (
			patch("upande_packhouse.api.v2.core.stock.bucket_rows", return_value=rows),
			patch(
				"upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2._get_production_config",
				return_value={"farms_by_location": {"Kapkolia": ["Kapkolia"]}},
			),
		):
			got = at._shelf_stock("Kapkolia")
		frappe.local.pg_summary_shelf_stock = None
		self.assertEqual(dict(got), {"Aqua": [(52, 100.0)]})

	def test_a_range_lists_each_day(self):
		self.assertEqual(
			at._days_between("2026-12-14", "2026-12-16"), ["2026-12-14", "2026-12-15", "2026-12-16"]
		)
		self.assertEqual(at._days_between("2026-12-16", "2026-12-14"), ["2026-12-16"])
