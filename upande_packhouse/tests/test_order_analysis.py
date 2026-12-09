from unittest.mock import patch

from frappe.tests import UnitTestCase

from upande_packhouse.api.v2 import order_analysis as oa

# Order Analysis merges Orders & Workflow's order lines (demand, planned, allocated) with Avails' shelves (on shelf)
# per variety and length. The two pages' data is mocked.

OW = {
	"sections": [
		{
			"rows": [
				# one order line split over two pick lists: its demand counts once, its picks add up
				{
					"soi": "L1",
					"sales_order": "SO1",
					"variety": "Athena",
					"length": "52cm",
					"primary": True,
					"ordered_stems": 400,
					"plan_stems": 400,
					"picked_stems": 200,
				},
				{
					"soi": "L1",
					"sales_order": "SO1",
					"variety": "Athena",
					"length": "52cm",
					"primary": False,
					"ordered_stems": 400,
					"plan_stems": 0,
					"picked_stems": 100,
				},
				{
					"soi": "L2",
					"sales_order": "SO2",
					"variety": "Athena",
					"length": "62cm",
					"primary": True,
					"ordered_stems": 300,
					"plan_stems": 0,
					"picked_stems": 0,
				},
			]
		}
	]
}
AV = {
	"rows": [
		{
			"variety": "Athena",
			"cells": [
				{"variety": "Athena", "length": "52cm", "farm": "Kapkolia", "stems": 50},
				{"variety": "Athena", "length": "52cm", "farm": "Chepsito", "stems": 30},
				{"variety": "Athena", "length": "62cm", "farm": "Kapkolia", "stems": 500},
				{"variety": "Athena", "length": "72cm", "farm": "Kapkolia", "stems": 900},
			],
		},
	],
	"farms": ["Kapkolia", "Chepsito"],
}


class UnitTestOrderAnalysis(UnitTestCase):
	def setUp(self):
		with (
			patch.object(oa.orders_workflow, "get_orders_workflow", return_value=OW),
			patch.object(oa.avails_mod, "get_avails", return_value=AV),
		):
			self.r = oa.get_order_analysis(from_date="2026-12-10")
		self.by = {(c["variety"], c["length"]): c for c in self.r["rows"]}

	def test_demand_counts_a_split_line_once_and_picks_add_up(self):
		c = self.by[("Athena", "52cm")]
		self.assertEqual((c["demand"], c["planned"], c["allocated"]), (400, 400, 300))

	def test_on_shelf_adds_the_farms(self):
		self.assertEqual(self.by[("Athena", "52cm")]["on_shelf"], 80)

	def test_short_of_the_shelves(self):
		self.assertEqual(self.by[("Athena", "52cm")]["short"], 100)
		self.assertEqual(self.by[("Athena", "52cm")]["shelf_short"], 20)
		self.assertEqual(self.by[("Athena", "62cm")]["shelf_short"], 0)

	def test_stock_nobody_ordered_is_left_out(self):
		self.assertNotIn(("Athena", "72cm"), self.by)

	def test_totals(self):
		self.assertEqual(self.r["totals"]["demand"], 700)
		self.assertEqual(self.r["totals"]["lines"], 2)
