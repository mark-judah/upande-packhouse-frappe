"""The airport (dispatch) trucks and their capacity, service provider (a Supplier) and cost per trip, and the sizes of
the box types, from Trucks Capacities.xlsx. Only blanks are filled: a truck or box type already set up keeps what it
has (a service provider that is not a Supplier counts as blank). Karen Roses' own truck has no supplier."""

import frappe

# registration, capacity (m3), service provider, cost per trip (KES, less VAT); "Karen Roses" is our own truck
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


# the Excel's provider -> the start of its Supplier's name
SUPPLIERS = {"Jambo Frame Trade": "Jambo Frame Trade", "Pramukh Transporters": "Pramukh Transport"}


def _supplier(provider):
	"""The Supplier the Excel's provider is, else None (our own truck, or not set up as a Supplier)."""
	start = SUPPLIERS.get(provider)
	if not start:
		return None
	return frappe.db.get_value("Supplier", {"name": ("like", start + "%")}, "name") or frappe.db.get_value(
		"Supplier", {"supplier_name": ("like", start + "%")}, "name"
	)


def _supplier_link():
	"""Supplier shows its trucks (Vehicle > Service Provider). Added here, not as a customization file: on a fresh
	install that file syncs before the Vehicle field exists and the install fails."""
	if not frappe.db.has_column("Vehicle", "custom_service_provider") or frappe.db.exists(
		"DocType Link",
		{"parent": "Supplier", "link_doctype": "Vehicle", "link_fieldname": "custom_service_provider"},
	):
		return
	frappe.get_doc(
		{
			"doctype": "DocType Link",
			"parent": "Supplier",
			"parenttype": "Customize Form",
			"parentfield": "links",
			"link_doctype": "Vehicle",
			"link_fieldname": "custom_service_provider",
			"group": "Fleet",
			"custom": 1,
		}
	).insert(ignore_permissions=True)
	frappe.clear_cache(doctype="Supplier")


def execute():
	if not frappe.db.has_column("Vehicle", "custom_capacity_m3"):
		return
	_supplier_link()
	for plate, m3, provider_name, cost in TRUCKS:
		provider = _supplier(provider_name)
		name = frappe.db.get_value("Vehicle", {"license_plate": plate}) or (
			plate if frappe.db.exists("Vehicle", plate) else None
		)
		if not name:
			doc = frappe.new_doc("Vehicle")
			doc.license_plate = plate
			doc.make = provider_name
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
		current = have.custom_service_provider
		if provider and not (current and frappe.db.exists("Supplier", current)):
			values["custom_service_provider"] = provider
		elif current and not frappe.db.exists("Supplier", current):
			values["custom_service_provider"] = None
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
