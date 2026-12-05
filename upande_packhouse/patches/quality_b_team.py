"""Quality B orders get their own packing team, apart from the export teams: "Quality B Team" at Kapkolia packs
them, every Quality B order goes to Kapkolia, and an order placed on the webstore is submitted when placed."""

import frappe

TEAM = "Quality B Team"
SALES_FARM = "Kapkolia"


def execute():
	if not frappe.db.exists("DocType", "Packing Teams") or not frappe.db.exists("Farm", SALES_FARM):
		return
	frappe.reload_doc("upande_quality", "doctype", "production_settings")
	if not frappe.db.exists("Packing Teams", TEAM):
		team = frappe.new_doc("Packing Teams")
		team.team = TEAM
		if frappe.db.has_column("Packing Teams", "sales_farm"):
			team.sales_farm = SALES_FARM
		if frappe.db.has_column("Packing Teams", "location") and frappe.db.exists("Location", SALES_FARM):
			team.location = SALES_FARM
		team.insert(ignore_permissions=True)
	ps = frappe.get_single("Production Settings")
	ps.set("quality_b_packing_teams", [{"team": TEAM}])
	if not ps.get("quality_b_sales_farm"):
		ps.quality_b_sales_farm = SALES_FARM
	ps.quality_b_auto_submit = 1
	ps.flags.ignore_mandatory = True
	ps.save(ignore_permissions=True)
