import frappe


def execute():
	"""Order Pick List Total Stems is a text field: rewrite "260.000000000" as "260"."""
	frappe.db.sql(
		"""UPDATE `tabOrder Pick List`
		SET custom_total_stems = CAST(ROUND(CAST(custom_total_stems AS DECIMAL(18, 6))) AS CHAR)
		WHERE custom_total_stems LIKE '%.%' AND custom_total_stems REGEXP '^[0-9]+\\\\.[0-9]+$'"""
	)
