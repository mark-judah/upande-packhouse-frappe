from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api.v2 import order_analysis as oa

# Order Analysis merges Orders & Workflow's order lines (demand, planned, allocated) with the live stock rows (on shelf)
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


def _stock(variety, length, farm, stems, too_old=False, held=False):
	return frappe._dict(
		variety=variety,
		stem_length=length,
		shelf_farm=farm,
		stems=stems,
		too_old=too_old,
		in_discard_request=held,
	)


# the live stock rows: two farms of Athena 52cm, one past its discard age, one held on a discard request
STOCK = [
	_stock("Athena", "52cm", "Kapkolia", 50),
	_stock("Athena", "52cm", "Chepsito", 30),
	_stock("Athena", "52cm", "Kapkolia", 70, too_old=True),
	_stock("Athena", "62cm", "Kapkolia", 500),
	_stock("Athena", "62cm", "Kapkolia", 40, held=True),
	_stock("Athena", "72cm", "Kapkolia", 900),
	_stock("Wham", "52cm", "Kapkolia", 60),
	_stock("Wham", "52cm", "Kapkolia", 40),
	_stock("Wham", "62cm", "Kapkolia", 25, too_old=True),
]


class UnitTestOrderAnalysis(UnitTestCase):
	def setUp(self):
		with (
			patch.object(oa.orders_workflow, "get_orders_workflow", return_value=OW),
			patch("upande_packhouse.api.v2.core.stock.bucket_rows", return_value=STOCK),
			patch.object(oa.avails_mod, "_colours", return_value={}),
		):
			self.r = oa.get_order_analysis(from_date="2026-12-10")
		self.by = {(c["variety"], c["length"]): c for c in self.r["rows"]}

	def test_demand_counts_a_split_line_once_and_picks_add_up(self):
		c = self.by[("Athena", "52cm")]
		self.assertEqual((c["demand"], c["planned"], c["allocated"]), (400, 400, 300))

	def test_on_shelf_adds_the_farms(self):
		self.assertEqual(self.by[("Athena", "52cm")]["on_shelf"], 80)

	def test_stock_past_its_discard_age_or_held_is_not_usable(self):
		self.assertEqual(self.by[("Athena", "52cm")]["on_shelf_aged"], 70)
		self.assertEqual(
			(self.by[("Athena", "62cm")]["on_shelf"], self.by[("Athena", "62cm")]["on_shelf_aged"]), (500, 40)
		)

	def test_short_of_the_shelves(self):
		self.assertEqual(self.by[("Athena", "52cm")]["short"], 100)
		# short of the shelves: demand the usable stock cannot cover (400 ordered, 80 usable)
		self.assertEqual(self.by[("Athena", "52cm")]["shelf_short"], 320)
		self.assertEqual(self.by[("Athena", "62cm")]["shelf_short"], 0)

	def test_stock_nobody_ordered_is_left_out(self):
		self.assertNotIn(("Athena", "72cm"), self.by)

	def test_non_moving_is_usable_stock_nobody_ordered(self):
		nm = {(n["variety"], n["length"]): n for n in self.r["non_moving"]}
		self.assertEqual((nm[("Wham", "52cm")]["stems"], nm[("Wham", "52cm")]["buckets"]), (100, 2))
		self.assertNotIn(("Wham", "62cm"), nm)  # past its discard age
		self.assertNotIn(("Athena", "72cm"), nm)  # its variety is ordered

	def test_totals(self):
		self.assertEqual(self.r["totals"]["demand"], 700)
		self.assertEqual(self.r["totals"]["lines"], 2)


class UnitTestOrderAnalysisDays(UnitTestCase):
	def test_sold_tomorrow_what_is_harvested_today(self):
		days = oa._harvest_days("2026-12-10", "2026-12-11")
		self.assertEqual(
			days[0], {"delivery": "2026-12-10", "today": "2026-12-09", "yesterday": "2026-12-08"}
		)
		self.assertEqual(len(days), 2)

	def test_a_long_range_is_capped(self):
		self.assertEqual(len(oa._harvest_days("2026-12-01", "2026-12-31")), oa.SUPPLY_DAYS)
