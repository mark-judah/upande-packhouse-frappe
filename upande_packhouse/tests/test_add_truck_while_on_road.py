"""Add to truck on Bucket Logistics sends a truck that is out on the road on the trip after the one it is
on: the new run is appended to its route (append_only), the run on the road untouched. Before, it was
refused ("is on the road") and orders allocated after the truck left a farm stayed under No truck yet."""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api import auto_transfer as at
from upande_packhouse.api.remote_transfer import truck_routes as tr

OK = {"status": "success", "route": "BLR-1", "run": 2, "name": "BLR-1"}


class UnitTestAddTruckWhileOnRoad(UnitTestCase):
	def test_add_truck_for_farm_appends_after_the_run_on_the_road(self):
		with (
			patch.object(at.truck_routes, "add_farm_run", return_value=OK) as add,
			patch.object(at, "distributeTrips", return_value={"status": "success"}),
			patch.object(at.frappe.db, "commit"),
		):
			out = at.addTruckForFarm("Torongo", "KDG 076V", sales_farm="Kapkolia")
		self.assertTrue(add.call_args.kwargs["while_on_road"])
		self.assertEqual(out["added"]["run"], 2)

	def test_add_truck_for_farms_appends_each_farm_and_the_combined_trip(self):
		common = [
			patch.object(at, "routed_vehicles", return_value=["KDG 076V"]),
			patch.object(at.tc, "open_trip_to_farm", return_value=None),
			patch.object(at, "distributeTrips", return_value={"status": "success"}),
			patch.object(at.frappe.db, "commit"),
		]
		for p in common:
			p.start()
		try:
			with patch.object(at.truck_routes, "add_farm_run", return_value=OK) as one:
				out = at.addTruckForFarms(["Torongo", "Chepsito"], "KDG 076V")
			self.assertEqual(one.call_count, 2)
			self.assertTrue(all(c.kwargs["while_on_road"] for c in one.call_args_list))
			self.assertEqual(out["refused"], [])
			with patch.object(at.truck_routes, "add_farms_run", return_value=OK) as many:
				at.addTruckForFarms(["Torongo", "Chepsito"], "KDG 076V", combine=1)
			self.assertTrue(many.call_args.kwargs["while_on_road"])
		finally:
			for p in common:
				p.stop()

	def test_add_farm_trip_appends_after_the_run_on_the_road(self):
		frappe.form_dict.update({"vehicle": "KDG 076V", "farm": "Torongo", "date": "2026-12-03"})
		try:
			with (
				patch.object(tr, "add_farm_run", return_value=OK) as add,
				patch.object(tr.frappe.db, "commit"),
			):
				tr.addFarmTrip()
		finally:
			for k in ("vehicle", "farm", "date"):
				frappe.form_dict.pop(k, None)
		self.assertTrue(add.call_args.kwargs["while_on_road"])

	def test_the_new_run_is_saved_append_only(self):
		with (
			patch.object(tr, "is_sales_farm", return_value=True),
			patch.object(tr, "open_trip_to_farm", return_value=None),
			patch.object(tr, "_road_between", return_value=["L1"]),
			patch.object(tr, "_route_legs", return_value=["L0"]),
			patch.object(tr, "route_hub_of", return_value="Kapkolia"),
			patch.object(tr, "_route_runs_by_name", return_value=[{}, {}]),
			patch.object(tr.frappe, "get_all", side_effect=[["BLR-1"], ["L0", "L0r"]]),
			patch.object(tr, "_save_route", return_value=dict(OK)) as save,
		):
			res = tr.add_farm_run("KDG 076V", "Torongo", "2026-12-03", hub="Kapkolia", while_on_road=True)
		self.assertEqual(res["status"], "success")
		self.assertTrue(save.call_args.kwargs["append_only"])
		self.assertEqual(save.call_args.kwargs["leg_names"], ["L0", "L0r", "L1", "L1"])

	def test_a_route_change_to_the_run_on_the_road_is_still_refused(self):
		doc = frappe._dict(legs=[frappe._dict(leg="L0", from_farm="Kapkolia", to_farm="Torongo")])
		appended = [
			{"leg": "L0", "from_farm": "Kapkolia", "to_farm": "Torongo"},
			{"leg": "L1", "from_farm": "Torongo", "to_farm": "Kapkolia"},
		]
		changed = [{"leg": "L9", "from_farm": "Kapkolia", "to_farm": "Chepsito"}, *appended[1:]]
		self.assertTrue(tr._appends_only(doc, appended))
		self.assertFalse(tr._appends_only(doc, changed))
