"""Delivery: what each planned truck carried to each delivery point, per customer -- the boxes its Loading Plan
planned, the boxes it left with (loaded on it, the truck dispatched) and the boxes confirmed delivered there."""

from collections import defaultdict

import frappe
from frappe import _

from upande_packhouse.mobile.api import (
	_station_location,
	dispatch_locations,
	dispatch_trucks,
	loaded_boxes_by_vehicle,
	location_sales_orders,
)


def _args():
	data = frappe.request.get_json(silent=True) if getattr(frappe.local, "request", None) else None
	return frappe._dict(data or frappe.form_dict)


def truck_boxes(delivery_date, location, vehicle, mine=None):
	"""The boxes loaded on `vehicle`: [{box, customer, customer_name, delivery_point, delivered}]."""
	items = loaded_boxes_by_vehicle(delivery_date, location, mine).get(vehicle, [])
	names = [it.box_label_link or it.box_label for it, _so in items if it.box_label_link or it.box_label]
	if not names:
		return []
	labels = frappe.get_all(
		"Box Label",
		filters={"name": ["in", names]},
		fields=[
			"name",
			"customer",
			"customer_name",
			"delivery_point",
			"delivered",
			"customer_purchase_order",
		],
	)
	so_dp = dict(
		frappe.get_all(
			"Sales Order",
			filters={
				"name": ["in", list({b.customer_purchase_order for b in labels if b.customer_purchase_order})]
			},
			fields=["name", "custom_delivery_point"],
			as_list=True,
		)
	)
	return [
		{
			"box": b.name,
			"customer": b.customer or "",
			"customer_name": b.customer_name or b.customer or "",
			"delivery_point": b.delivery_point or so_dp.get(b.customer_purchase_order) or "",
			"delivered": 1 if b.delivered else 0,
		}
		for b in labels
	]


def delivery_points(delivery_date, location, truck):
	"""[{delivery_point, planned, dispatched, delivered, customers: [{customer, customer_name, planned, dispatched,
	delivered}]}] of one truck, `truck` its dispatch_trucks entry."""
	rows = defaultdict(lambda: {"planned": 0, "dispatched": 0, "delivered": 0, "customer_name": ""})
	if truck.get("loading_plan"):
		for r in frappe.get_all(
			"Loading Plan Item",
			filters={"parent": truck["loading_plan"], "parenttype": "Loading Plan"},
			fields=["customer", "delivery_point", "number_of_boxes"],
		):
			rows[(r.delivery_point or "", r.customer or "")]["planned"] += r.number_of_boxes or 0
	if truck.get("dispatched"):
		for b in truck_boxes(delivery_date, location, truck["vehicle"]):
			row = rows[(b["delivery_point"], b["customer"])]
			row["dispatched"] += 1
			row["delivered"] += b["delivered"]
			row["customer_name"] = b["customer_name"]
	names = dict(
		frappe.get_all(
			"Customer",
			filters={"name": ["in", list({c for _dp, c in rows if c})]},
			fields=["name", "customer_name"],
			as_list=True,
		)
	)
	points = {}
	for (dp, customer), row in sorted(rows.items()):
		point = points.setdefault(
			dp, {"delivery_point": dp, "planned": 0, "dispatched": 0, "delivered": 0, "customers": []}
		)
		for k in ("planned", "dispatched", "delivered"):
			point[k] += row[k]
		point["customers"].append(
			{
				"customer": customer,
				"customer_name": row["customer_name"] or names.get(customer) or customer,
				"planned": row["planned"],
				"dispatched": row["dispatched"],
				"delivered": row["delivered"],
			}
		)
	return list(points.values())


def delivery_data(delivery_date, location, vehicle=""):
	trucks = dispatch_trucks(delivery_date, location) if location else []
	for t in trucks:
		t["points"] = delivery_points(delivery_date, location, t)
		for k in ("planned", "dispatched", "delivered"):
			t[k + "_boxes"] = sum(p[k] for p in t["points"])
	names = [t["vehicle"] for t in trucks]
	if vehicle not in names:
		vehicle = next((t["vehicle"] for t in trucks if t["dispatched"]), names[0] if names else "")
	return {
		"delivery_date": str(delivery_date),
		"location": location or "",
		"locations": dispatch_locations(),
		"vehicle": vehicle,
		"trucks": trucks,
	}


@frappe.whitelist()
def fetchDeliveryData():
	"""Param: delivery_date (default today), station or location, vehicle (default the first truck dispatched)."""
	args = _args()
	day = args.get("delivery_date") or frappe.utils.today()
	try:
		frappe.response["message"] = {
			"status": "success",
			"data": delivery_data(day, _station_location() or "", (args.get("vehicle") or "").strip()),
		}
	except Exception as e:
		frappe.log_error("fetchDeliveryData error: " + str(e))
		frappe.response["message"] = {"status": "error", "message": str(e), "data": {}}


@frappe.whitelist(methods=["POST"])
def confirmDelivery():
	"""Marks a dispatched truck's boxes delivered at a delivery point: every customer's there, or one customer's.
	Params: delivery_date, station or location, vehicle, delivery_point, customer (optional)."""
	args = _args()
	day = args.get("delivery_date") or frappe.utils.today()
	location = _station_location() or ""
	vehicle = (args.get("vehicle") or "").strip()
	point = args.get("delivery_point") or ""
	customer = args.get("customer") or ""
	truck = (
		next((t for t in dispatch_trucks(day, location) if t["vehicle"] == vehicle), None)
		if location
		else None
	)
	if not truck:
		frappe.throw(_("{0} has no boxes for {1} on {2}.").format(vehicle, location, day))
	if not truck["dispatched"]:
		frappe.throw(_("{0} has not been dispatched yet.").format(vehicle))
	boxes = [
		b["box"]
		for b in truck_boxes(day, location, vehicle, location_sales_orders(day, location))
		if b["delivery_point"] == point and (not customer or b["customer"] == customer) and not b["delivered"]
	]
	if boxes:
		frappe.db.sql(
			"UPDATE `tabBox Label` SET delivered = 1, modified = NOW() WHERE name IN %(n)s", {"n": boxes}
		)
	frappe.response["message"] = {
		"status": "success",
		"message": _("{0} box(es) delivered.").format(len(boxes)),
		"data": delivery_data(day, location, vehicle),
	}
