"""Airport trucks: the day's planned boxes, their volume, and the trucks that carry them."""

import frappe
from frappe import _dict
from frappe.tests import IntegrationTestCase, UnitTestCase

from upande_packhouse.api.v2 import airport_trucks as at

FLEET = [
	{"truck": "KCF 700Z", "provider": "Karen Roses", "capacity": 70.0, "cost": 0.0},
	{"truck": "KDE 138P", "provider": "Jambo Frame Trade", "capacity": 38.0, "cost": 30000.0},
	{"truck": "KCH 121B", "provider": "Jambo Frame Trade", "capacity": 38.0, "cost": 30000.0},
	{"truck": "KBF 149N", "provider": "Jambo Frame Trade", "capacity": 28.0, "cost": 30000.0},
	{"truck": "KCV 150R", "provider": "Pramukh Transporters", "capacity": 35.0, "cost": 30300.0},
	{"truck": "KAR 025H", "provider": "Pramukh Transporters", "capacity": 30.0, "cost": 30300.0},
]


def _line(name, stems, boxes, box_type="Flower Pack Pro", allocated=0, packrate=200, mix=None):
	return _dict(
		name=name,
		parent="SO-1",
		ordered_stems=stems,
		allocated_stems=allocated,
		custom_number_of_boxes=boxes,
		custom_box_type=box_type,
		custom_packrate=packrate,
		custom_packrate_mixed_box=packrate if mix else 0,
		custom_mixed_box=1 if mix else 0,
		custom_mixed_bunch=0,
		custom_mix_group=mix,
		custom_bunch_group=None,
	)


def _pt(name, m3, boxes):
	return {"delivery_point": name, "m3": m3, "boxes": boxes}


class UnitTestAirportTrucks(UnitTestCase):
	def plan(self, m3):
		chosen, short = at.plan_trucks(m3, FLEET)
		return [t["truck"] for t in chosen], short

	def test_the_own_truck_takes_a_small_day(self):
		self.assertEqual(self.plan(20), (["KCF 700Z"], 0))

	def test_the_rest_goes_on_the_cheapest_truck_that_takes_it_all(self):
		# 70 on the own truck, 30 left: a 38 m3 Jambo truck (30,000) before a 30 m3 Pramukh one (30,300)
		self.assertEqual(self.plan(100), (["KCF 700Z", "KCH 121B"], 0))

	def test_cheapest_per_m3_fills_first(self):
		trucks, short = self.plan(180)
		self.assertEqual(trucks[:3], ["KCF 700Z", "KCH 121B", "KDE 138P"])
		self.assertEqual(short, 0)

	def test_more_than_the_fleet_is_reported_short(self):
		trucks, short = self.plan(300)
		self.assertEqual(len(trucks), len(FLEET))
		self.assertAlmostEqual(short, 300 - sum(t["capacity"] for t in FLEET))

	def test_nothing_planned_needs_no_truck(self):
		self.assertEqual(self.plan(0), ([], 0))

	def test_planned_boxes_count_whole_boxes_of_what_is_planned(self):
		lines = [
			_line("a", 1000, 5, allocated=300),  # 300 allocated + 150 confirmed = 450 stems -> 3 boxes
			_line("b", 400, 2, box_type="Standard"),  # nothing planned
			_line("m1", 400, 4, packrate=100, mix="1"),  # a mix of 4 boxes, half planned -> 2 boxes
			_line("m2", 400, 4, packrate=100, mix="1"),
		]
		planned = {"a": {"expected": 150}, "m1": {"real": 200}}
		got = {r["box_type"]: (r["boxes"], r["ordered_boxes"]) for r in at.planned_boxes(lines, planned)}
		self.assertEqual(got, {"Flower Pack Pro": (5, 9), "Standard": (0, 2)})

	def test_picked_trucks_take_whole_delivery_points(self):
		pts = [_pt("A", 20, 200), _pt("B", 15, 150), _pt("C", 10, 100)]
		got, short = at.load_trucks(pts, [FLEET[4], FLEET[1]])  # 35 and 38 m3
		by = {t["truck"]: sorted(t["points"]) for t in got["trucks"]}
		# the 38 m3 truck is filled first (A + B = 35 m3, 92%), the rest goes on the next
		self.assertEqual(by, {"KDE 138P": ["A", "B"], "KCV 150R": ["C"]})
		self.assertEqual(short, 0)
		self.assertEqual(at.load_trucks([_pt("A", 40, 1)], [FLEET[4]])[1], 40.0)

	def test_boxes_grouped_by_delivery_point(self):
		lines = [
			_line("a", 400, 2),
			_line("b", 400, 2, box_type="Standard"),
			_line("c", 200, 1),
		]
		lines[0].custom_delivery_point = lines[1].custom_delivery_point = "AIRFLO"
		lines[2].custom_delivery_point = "DHL"
		lines[2].parent = "SO-2"
		for ln in lines:
			ln.customer_name = "Buyer"
		parts = at.box_parts(lines, {"a": {"real": 400}, "b": {"expected": 200}, "c": {"real": 200}})
		vol = {"Flower Pack Pro": 0.1, "Standard": 0.05}
		points = {p["delivery_point"]: p for p in at.by_delivery_point(parts, vol)}
		self.assertEqual(
			(points["AIRFLO"]["boxes"], points["AIRFLO"]["ordered_boxes"], points["AIRFLO"]["m3"]),
			(3, 4, 0.25),
		)
		self.assertEqual((points["DHL"]["boxes"], points["DHL"]["m3"]), (1, 0.1))
		self.assertEqual([o["sales_order"] for o in points["AIRFLO"]["orders"]], ["SO-1"])

	def recs(self, pts, fleet=FLEET):
		return at.recommend(pts, fleet)

	def test_the_fullest_set_comes_first(self):
		# 37.1 m3: a 38 m3 truck alone is fuller than the 70 m3 one or any two trucks
		got = self.recs([_pt("A", 20, 200), _pt("B", 17.1, 171)])
		self.assertEqual([t["capacity"] for t in got[0]["trucks"]], [38.0])
		self.assertEqual(got[0]["pct"], 98)
		self.assertEqual([o["pct"] for o in got], sorted((o["pct"] for o in got), reverse=True))
		self.assertLessEqual(len(got), at.TOP)

	def test_every_box_goes_and_points_are_never_split(self):
		pts = [_pt("P%d" % i, v, int(v * 10)) for i, v in enumerate((14, 12, 10, 9, 8, 7))]  # 60 m3
		for o in self.recs(pts):
			carried = [p for t in o["trucks"] for p in t["points"]]
			self.assertEqual(sorted(carried), sorted(p["delivery_point"] for p in pts))
			self.assertEqual(sum(t["boxes"] for t in o["trucks"]), sum(p["boxes"] for p in pts))
			self.assertTrue(all(0 < t["load"] <= t["capacity"] for t in o["trucks"]))

	def test_nothing_carries_a_point_bigger_than_every_truck(self):
		self.assertEqual(self.recs([_pt("A", 80, 1)]), [])

	def test_cost_is_shared_by_the_space_each_order_takes(self):
		points = [
			{
				"delivery_point": "A",
				"orders": [
					{"sales_order": "SO-1", "customer": "Oasis", "boxes": 30, "m3": 3.0},
					{"sales_order": "SO-2", "customer": "Xpol", "boxes": 10, "m3": 1.0},
				],
			},
			{
				"delivery_point": "B",
				"orders": [{"sales_order": "SO-3", "customer": "Oasis", "boxes": 20, "m3": 2.0}],
			},
		]
		plan = [
			{"truck": "T1", "cost": 30000.0, "load": 4.0, "points": ["A"]},
			{"truck": "T2", "cost": 10000.0, "load": 2.0, "points": ["B"]},
		]
		got = {c["customer"]: c for c in at.cost_split(plan, points)}
		self.assertAlmostEqual(got["Oasis"]["cost"], 30000 * 3 / 4 + 10000)
		self.assertAlmostEqual(got["Xpol"]["cost"], 30000 * 1 / 4)
		self.assertAlmostEqual(sum(c["cost"] for c in got.values()), 40000)
		self.assertEqual([o["truck"] for o in got["Oasis"]["orders"]], ["T1", "T2"])  # dearest first

	def test_plan_rows_are_the_orders_each_truck_carries(self):
		from unittest.mock import patch

		parts = [
			{
				"sales_order": "SO-1",
				"customer_id": "Oasis",
				"delivery_point": "AIRFLO",
				"box_type": "FPP",
				"boxes": 30,
				"pickup": "Kapkolia",
			},
			{
				"sales_order": "SO-1",
				"customer_id": "Oasis",
				"delivery_point": "AIRFLO",
				"box_type": "FPP",
				"boxes": 4,
				"pickup": "Karen",
			},
			{
				"sales_order": "SO-2",
				"customer_id": "Xpol",
				"delivery_point": "DHL",
				"box_type": "XPOL",
				"boxes": 5,
				"pickup": "Kapkolia",
			},
			{
				"sales_order": "SO-3",
				"customer_id": "Xpol",
				"delivery_point": "",
				"box_type": "XPOL",
				"boxes": 2,
				"pickup": "Kapkolia",
			},
		]
		trucks = [{"truck": "T1", "points": ["AIRFLO", "DHL"]}]
		with patch.object(at.frappe, "get_all", return_value=[_dict(name="OPL-1", sales_order="SO-2")]):
			one = at.plan_rows(trucks, parts, ["Ravine"])
			both = at.plan_rows(trucks, parts, ["Ravine", "Karen"])
		rows = one[("T1", "Ravine")]
		# one location: both pickups of SO-1 on one row; DHL second on the truck; no delivery point: no row
		self.assertEqual(
			[(r["sales_order"], r["loading_position"], r["number_of_boxes"]) for r in rows],
			[("SO-1", 1, 34), ("SO-2", 2, 5)],
		)
		self.assertEqual(rows[1]["order_pick_list"], "OPL-1")
		# all: each pickup on the plan of its own location
		self.assertEqual([r["number_of_boxes"] for r in both[("T1", "Karen")]], [4])
		self.assertEqual([r["number_of_boxes"] for r in both[("T1", "Ravine")]], [30, 5])


class TestSwapTruck(IntegrationTestCase):
	def test_a_swapped_truck_takes_over_the_plan(self):
		day = "2030-01-07"
		old = frappe.get_doc(
			{"doctype": "Loading Plan", "delivery_date": day, "location": "Ravine", "vehicle": "KBF 149N"}
		).insert(ignore_links=True)  # a fresh site has no such Vehicle
		new = at.swap_truck(old.name, "KAR 025H", day, "Ravine")
		self.assertEqual(new, f"LP-{day}-Ravine-KAR 025H")
		self.assertEqual(frappe.db.get_value("Loading Plan", new, "vehicle"), "KAR 025H")
		self.assertFalse(frappe.db.exists("Loading Plan", old.name))
		self.assertEqual(frappe.db.count("Loading Plan", {"delivery_date": day}), 1)
