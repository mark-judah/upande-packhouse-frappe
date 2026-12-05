"""Airport trucks: the day's planned boxes, their volume, and the trucks that carry them."""

from frappe import _dict
from frappe.tests import UnitTestCase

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

	def test_picked_trucks_fill_the_biggest_first(self):
		picked = [FLEET[4], FLEET[1]]  # 35 and 38 m3
		trucks, short = at.load_trucks(50, picked)
		self.assertEqual([(t["truck"], t["load"]) for t in trucks], [("KDE 138P", 38.0), ("KCV 150R", 12.0)])
		self.assertEqual(short, 0)
		self.assertEqual(at.load_trucks(80, picked)[1], 7.0)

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

	def recs(self, m3, fleet=FLEET):
		return {o["key"]: o for o in at.recommend(m3, fleet, 400)}

	def test_one_truck_takes_everything_cheapest(self):
		o = self.recs(37.1)["one"]
		self.assertEqual([t["truck"] for t in o["trucks"]], ["KCF 700Z"])
		self.assertEqual(o["pct"], 53)
		self.assertFalse(self.recs(100)["one"]["possible"])

	def test_two_or_more_trucks_each_at_least_so_full(self):
		r = self.recs(60)
		for key, floor in (("share50", 50), ("share70", 70), ("share80", 80)):
			o = r[key]
			self.assertTrue(o["possible"], key)
			self.assertGreaterEqual(len(o["trucks"]), 2)
			self.assertGreaterEqual(o["capacity"], 60)
			self.assertTrue(all(t["pct"] >= floor for t in o["trucks"]), key)
			self.assertEqual(sum(t["boxes"] for t in o["trucks"]), 400)
		# 37.1 m3 cannot fill two trucks 70%: the smallest two hold 58 m3
		self.assertFalse(self.recs(37.1)["share70"]["possible"])

	def test_full_trucks_leave_the_rest_over(self):
		o = self.recs(37.1)["full"]
		self.assertEqual(o["capacity"], 35.0)
		self.assertTrue(all(t["pct"] == 100 for t in o["trucks"]))
		self.assertAlmostEqual(o["left_m3"], 2.1)
		self.assertFalse(self.recs(5)["full"]["possible"])
