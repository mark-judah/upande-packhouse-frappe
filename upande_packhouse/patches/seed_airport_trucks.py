"""The airport (dispatch) trucks and their capacity, provider and cost per trip, and the sizes of the box types, from
Trucks Capacities.xlsx. Only blanks are filled: a truck or box type already set up keeps what it has."""

import frappe

# registration, capacity (m3), service provider, cost per trip (KES, less VAT)
TRUCKS = [
	("KCF 700Z", 70, "Karen Roses", 0),
	("KDE 138P", 38, "Jambo Frame Trade", 30000),
	("KDM 029E", 38, "Jambo Frame Trade", 30000),
	("KCF 437E", 38, "Jambo Frame Trade", 30000),
	("KBZ 924L", 38, "Jambo Frame Trade", 30000),
	("KCH 121B", 38, "Jambo Frame Trade", 30000),
	("KBF 149N", 28, "Jambo Frame Trade", 30000),
	("KCV 150R", 35, "Pramukh Transporters", 30300),
	("KCV 151R", 35, "Pramukh Transporters", 30300),
	("KCG 780Q", 35, "Pramukh Transporters", 30300),
	("KCG 373F", 35, "Pramukh Transporters", 30300),
	("KCG 374F", 35, "Pramukh Transporters", 30300),
	("KCG 860R", 35, "Pramukh Transporters", 30300),
	("KBJ 911J", 35, "Pramukh Transporters", 30300),
	("KBP 180Q", 35, "Pramukh Transporters", 30300),
	("KCS 925S", 35, "Pramukh Transporters", 30300),
	("KCS 937S", 35, "Pramukh Transporters", 30300),
	("KBX 454E", 35, "Pramukh Transporters", 30300),
	("KCE 595V", 35, "Pramukh Transporters", 30300),
	("KCF 483T", 35, "Pramukh Transporters", 30300),
	("KBG 984E", 35, "Pramukh Transporters", 30300),
	("KAR 025H", 30, "Pramukh Transporters", 30300),
	("KCK 032V", 30, "Pramukh Transporters", 30300),
	("KBY 391A", 30, "Pramukh Transporters", 30300),
]

# box type: length, width, height (cm)
BOXES = {
	"Flower Pack Pro": (100, 39, 25),
	"Standard": (100, 33, 20),
	"XPOL BOX": (100, 38.5, 20.5),
	"CARGOLITE BOX": (98, 39, 25),
}


def execute():
	if not frappe.db.has_column("Vehicle", "custom_capacity_m3"):
		return
	for plate, m3, provider, cost in TRUCKS:
		name = frappe.db.get_value("Vehicle", {"license_plate": plate}) or (
			plate if frappe.db.exists("Vehicle", plate) else None
		)
		if not name:
			doc = frappe.new_doc("Vehicle")
			doc.license_plate = plate
			doc.make = provider
			doc.model = "Airport truck"
			doc.custom_dispatch_truck = 1
			doc.custom_capacity_m3 = m3
			doc.custom_service_provider = provider
			doc.custom_trip_cost = cost
			doc.flags.ignore_mandatory = True
			doc.insert(ignore_permissions=True)
			continue
		have = frappe.db.get_value(
			"Vehicle",
			name,
			["custom_capacity_m3", "custom_service_provider", "custom_trip_cost"],
			as_dict=True,
		)
		values = {}
		if not have.custom_capacity_m3:
			values["custom_capacity_m3"] = m3
		if not have.custom_service_provider:
			values["custom_service_provider"] = provider
		if not have.custom_trip_cost:
			values["custom_trip_cost"] = cost
		if values:
			frappe.db.set_value("Vehicle", name, values, update_modified=False)
	if not frappe.db.exists("DocType", "Box Type"):
		return
	for box, (length, width, height) in BOXES.items():
		dims = frappe.db.get_value("Box Type", box, ["length_cm", "width_cm", "height_cm"], as_dict=True)
		if dims and not (dims.length_cm or dims.width_cm or dims.height_cm):
			frappe.db.set_value(
				"Box Type",
				box,
				{"length_cm": length, "width_cm": width, "height_cm": height},
				update_modified=False,
			)
