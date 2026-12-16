import frappe


def execute():
	"""Production Settings: Stems Per Bundle 50 on the Standard Roses row and 20 on the Spray Roses row of Max Stems
	Per Bucket (by Item Group) where never set, and Release From (Boxes) 1: a Single's new fields do not take
	their defaults."""
	meta = frappe.get_meta("Harvest Item Group Config")
	if meta.has_field("stems_per_bundle"):
		for group, stems in (("Standard Roses", 50), ("Spray Roses", 20)):
			for name in frappe.get_all(
				"Harvest Item Group Config",
				filters={
					"parent": "Production Settings",
					"item_group": group,
					"stems_per_bundle": ("in", (0, None)),
				},
				pluck="name",
			):
				frappe.db.set_value("Harvest Item Group Config", name, "stems_per_bundle", stems)
	if frappe.get_meta("Production Settings").has_field("partial_allocation_min_boxes"):
		if frappe.db.get_value("Production Settings", None, "partial_allocation_min_boxes") in (None, ""):
			frappe.db.set_single_value("Production Settings", "partial_allocation_min_boxes", 1)
	frappe.clear_document_cache("Production Settings", "Production Settings")
