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
					"allocated_stems": 200,
				},
				{
					"soi": "L1",
					"sales_order": "SO1",
					"variety": "Athena",
					"length": "52cm",
					"primary": False,
					"ordered_stems": 400,
					"plan_stems": 0,
					"picked_stems": 150,
					"not_found_stems": 50,
					"allocated_stems": 100,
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


def _stock(variety, length, farm, stems, too_old=False, held=False, free=None, age=0):
	return frappe._dict(
		variety=variety,
		stem_length=length,
		shelf_farm=farm,
		stems=stems,
		too_old=too_old,
		in_discard_request=held,
		free=stems if free is None else free,
		age_days=age,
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
	# nobody orders Lyrica for these dates: 70 of its 100 stems are allocated to another day's order
	_stock("Lyrica", "62cm", "Kapkolia", 100, free=30),
	_stock("Lyrica", "72cm", "Kapkolia", 50, free=0),
	# nobody orders Snowy either: 40 stems 7 days old, past the 6-day discard age
	_stock("Snowy", "52cm", "Kapkolia", 40, too_old=True, age=7),
]


class UnitTestOrderAnalysis(UnitTestCase):
	def setUp(self):
		with (
			patch.object(oa.orders_workflow, "get_orders_workflow", return_value=OW),
			patch("upande_packhouse.api.v2.core.stock.bucket_rows", return_value=STOCK),
			patch.object(oa.avails_mod, "_colours", return_value={}),
			patch.object(oa, "_orders_of_kind", return_value={"SO1", "SO2"}),
			patch(
				"upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2.variety_discard_ages",
				side_effect=lambda vs, d: {v: 6 for v in vs},
			),
			patch.object(oa, "_discarded_today", return_value=[]),
		):
			self.r = oa.get_order_analysis(from_date="2026-12-10")
		self.by = {(c["variety"], c["length"]): c for c in self.r["rows"]}

	def test_demand_counts_a_split_line_once_and_picks_add_up(self):
		# the second pick list's 150 includes 50 stems of buckets not found: 100 of it is allocated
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
		# short: what the order still needs past the free usable stock (400 ordered, 300 allocated, 80 free)
		self.assertEqual(self.by[("Athena", "52cm")]["shelf_short"], 20)
		self.assertEqual(self.by[("Athena", "62cm")]["shelf_short"], 0)

	def test_stock_nobody_ordered_is_left_out(self):
		self.assertNotIn(("Athena", "72cm"), self.by)

	def test_non_moving_is_usable_stock_nobody_ordered(self):
		nm = {(n["variety"], n["length"]): n for n in self.r["non_moving"]}
		self.assertEqual((nm[("Wham", "52cm")]["stems"], nm[("Wham", "52cm")]["buckets"]), (100, 2))
		self.assertNotIn(("Wham", "62cm"), nm)  # past its discard age
		# an ordered variety's stock past what its orders need: a length nobody ordered, and 62cm's 500 for 300
		self.assertEqual(nm[("Athena", "72cm")]["stems"], 900)
		self.assertEqual(nm[("Athena", "62cm")]["stems"], 200)
		self.assertNotIn(("Athena", "52cm"), nm)  # all of it is needed

	def test_non_moving_of_a_variety_nobody_ordered_is_its_free_stems(self):
		nm = {(n["variety"], n["length"]): n for n in self.r["non_moving"]}
		self.assertEqual((nm[("Lyrica", "62cm")]["stems"], nm[("Lyrica", "62cm")]["buckets"]), (30, 1))
		self.assertNotIn(("Lyrica", "72cm"), nm)  # all of it allocated

	def test_on_shelf_is_every_stem_ordered_or_not(self):
		sh = {(n["variety"], n["length"]): n for n in self.r["shelf"]}
		self.assertEqual(sh[("Athena", "72cm")]["stems"], 900)  # a length nobody ordered
		self.assertEqual(sh[("Wham", "52cm")]["stems"], 100)  # a variety nobody ordered
		self.assertEqual(sh[("Lyrica", "62cm")]["stems"], 100)  # allocated stems are still on the shelf
		self.assertEqual(sum(n["stems"] for n in sh.values()), 80 + 70 + 540 + 900 + 100 + 25 + 150 + 40)

	def test_on_shelf_splits_sellable_from_discards(self):
		sh = {(n["variety"], n["length"]): n for n in self.r["shelf"]}
		a62 = sh[("Athena", "62cm")]
		self.assertEqual((a62["sellable"], a62["discard_request"]), (500, 40))
		self.assertEqual(sh[("Snowy", "52cm")]["past_discard"], 40)  # 7 days old, discard age 6
		# past the farm's allocation age, not yet its discard age
		self.assertEqual(sh[("Athena", "52cm")]["past_allocation_age"], 70)
		self.assertEqual(sh[("Lyrica", "62cm")]["free"], 30)  # sellable 100, 70 of it allocated
		self.assertEqual(sum(n["sellable"] for n in sh.values()), 80 + 500 + 900 + 100 + 150)
		for n in sh.values():
			parts = n["sellable"] + n["past_discard"] + n["discard_request"] + n["past_allocation_age"]
			self.assertEqual(parts, n["stems"], n)

	def test_non_moving_is_never_more_than_sellable(self):
		sh = {(n["variety"], n["length"]): n["sellable"] for n in self.r["shelf"]}
		for n in self.r["non_moving"]:
			self.assertLessEqual(n["stems"], sh.get((n["variety"], n["length"]), 0), n)
		self.assertLessEqual(sum(n["stems"] for n in self.r["non_moving"]), sum(sh.values()))

	def test_another_kind_of_order_is_left_out(self):
		with (
			patch.object(oa.orders_workflow, "get_orders_workflow", return_value=OW),
			patch("upande_packhouse.api.v2.core.stock.bucket_rows", return_value=STOCK),
			patch.object(oa.avails_mod, "_colours", return_value={}),
			patch.object(oa, "_orders_of_kind", return_value={"SO2"}),
			patch("upande_packhouse.quality_b.quality_b_stock_farms", return_value=[]),
			patch("upande_packhouse.quality_b.shelf_stock", return_value={}),
		):
			r = oa.get_order_analysis(from_date="2026-12-10", order_kind="qualityb")
		self.assertEqual(r["totals"]["demand"], 300)

	def test_totals(self):
		self.assertEqual(self.r["totals"]["demand"], 700)
		self.assertEqual(self.r["totals"]["lines"], 2)


class UnitTestOrderKind(UnitTestCase):
	def test_export_is_every_other_order(self):
		self.assertEqual(oa._kinds(None), ["export"])
		self.assertEqual(oa._kinds("qualityb"), ["qualityb"])
		self.assertEqual(oa._kinds("seafreight"), ["seafreight"])
		self.assertEqual(oa._kinds("anything"), ["export"])
		self.assertEqual(oa._kinds("qualityb,export"), ["export", "qualityb"])
		self.assertEqual(oa._kinds("all"), ["export", "seafreight", "qualityb"])


class UnitTestOrderAnalysisDays(UnitTestCase):
	def test_sold_tomorrow_what_is_harvested_today(self):
		days = oa._harvest_days("2026-12-10", "2026-12-11")
		self.assertEqual(
			days[0], {"delivery": "2026-12-10", "today": "2026-12-09", "yesterday": "2026-12-08"}
		)
		self.assertEqual(len(days), 2)

	def test_a_long_range_is_capped(self):
		self.assertEqual(len(oa._harvest_days("2026-12-01", "2026-12-31")), oa.SUPPLY_DAYS)


class UnitTestVarietyCustomers(UnitTestCase):
	def test_each_variety_lists_its_buyers_biggest_first(self):
		rows = [
			frappe._dict(variety="Moonwalk", customer="C1", customer_name="A", stems=3000, orders=2),
			frappe._dict(variety="Moonwalk", customer="C2", customer_name="B", stems=5000, orders=1),
			frappe._dict(variety="Athena", customer="C2", customer_name="B", stems=200, orders=1),
		]
		with patch.object(oa.frappe.db, "sql", return_value=rows):
			got = oa.get_variety_customers()["varieties"]
		self.assertEqual([v["variety"] for v in got], ["Moonwalk", "Athena"])
		m = got[0]
		self.assertEqual((m["stems"], m["orders"]), (8000, 3))
		self.assertEqual([c["customer"] for c in m["customers"]], ["B", "A"])

	def test_a_buyers_history_is_its_orders_latest_first(self):
		rows = [
			frappe._dict(
				delivery_date="2026-12-09",
				sales_order="SO2",
				po_no="P2",
				status="To Deliver and Bill",
				lengths="52cm",
				stems=5000,
			),
			frappe._dict(
				delivery_date="2026-11-02",
				sales_order="SO1",
				po_no=None,
				status="Completed",
				lengths=None,
				stems=200,
			),
		]
		with patch.object(oa.frappe.db, "sql", return_value=rows) as sql:
			got = oa.get_customer_variety_history(customer="C2", variety="Moonwalk")["orders"]
		self.assertIn("ORDER BY so.delivery_date DESC", sql.call_args[0][0])
		self.assertEqual([o["sales_order"] for o in got], ["SO2", "SO1"])
		self.assertEqual((got[1]["po_no"], got[1]["lengths"]), ("", ""))


class UnitTestToAllocateByLine(UnitTestCase):
	def test_one_orders_allocation_never_covers_anothers(self):
		ow = {
			"sections": [
				{
					"rows": [
						# allocated past its confirmation (300 of 200) ...
						{
							"soi": "A",
							"sales_order": "S1",
							"variety": "Aqua",
							"length": "52cm",
							"primary": True,
							"ordered_stems": 300,
							"confirmed_stems": 200,
							"plan_stems": 200,
							"picked_stems": 300,
							"allocated_stems": 300,
						},
						# ... and another line with nothing allocated yet: it still has all 400 to get
						{
							"soi": "B",
							"sales_order": "S2",
							"variety": "Aqua",
							"length": "52cm",
							"primary": True,
							"ordered_stems": 400,
							"confirmed_stems": 400,
							"plan_stems": 400,
							"picked_stems": 0,
						},
					]
				}
			]
		}
		with (
			patch.object(oa.orders_workflow, "get_orders_workflow", return_value=ow),
			patch("upande_packhouse.api.v2.core.stock.bucket_rows", return_value=[]),
			patch.object(oa.avails_mod, "_colours", return_value={}),
			patch.object(oa, "_orders_of_kind", return_value={"S1", "S2"}),
		):
			r = oa.get_order_analysis(from_date="2026-12-01", to_date="2026-12-16")
		c = r["rows"][0]
		self.assertEqual(c["short"], 400)  # not 600 planned - 300 allocated = 300
		self.assertEqual(c["off_plan"], 100)  # A allocated 100 past its plan
		self.assertEqual(c["shelf_short"], 400)


class IntegrationTestDiscardedToday(UnitTestCase):
	def test_reads_todays_discards_per_variety_and_length(self):
		with (
			patch("frappe.utils.today", return_value="2026-12-16"),
			patch.object(frappe.db, "has_column", return_value=True),
			patch.object(
				frappe.db,
				"sql",
				return_value=[
					frappe._dict(variety="Athena", stem_length="52cm", stems=120, buckets=2),
					frappe._dict(variety="Athena", stem_length="52cm", stems=30, buckets=1),
				],
			) as sql,
		):
			out = oa._discarded_today(["Kapkolia"])
		self.assertEqual(sql.call_args[0][1]["types"], ("Discard", "Coldroom Rejects"))
		self.assertEqual(sql.call_args[0][1]["farms"], ("Kapkolia",))
		self.assertEqual(sql.call_args[0][1]["today"], "2026-12-16")
		self.assertEqual(len(out), 1)
		self.assertEqual((out[0]["stems"], out[0]["buckets"]), (150, 3))

	def test_no_farm_in_scope_reads_nothing(self):
		self.assertEqual(oa._discarded_today([]), [])

	def test_the_query_runs(self):
		if not frappe.db.has_column("Stock Entry Detail", "custom_stem_length"):
			self.skipTest("Stock Entry Detail has no custom_stem_length on this site")
		self.assertIsInstance(oa._discarded_today(None), list)
