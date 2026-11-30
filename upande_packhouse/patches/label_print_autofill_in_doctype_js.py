import frappe


def execute():
	"""The Bunch Label Table form now ships in label_print.js: the "Bunch Label Table Autofill" Client Script it came
	from is switched off (kept, not deleted) so the table is not built twice."""
	name = "Bunch Label Table Autofill"
	if frappe.db.exists("Client Script", name) and frappe.db.get_value("Client Script", name, "enabled"):
		frappe.db.set_value("Client Script", name, "enabled", 0)
