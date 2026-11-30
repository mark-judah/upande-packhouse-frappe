# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Stock Entry's form showed the Roses Production fields under the Connections tab, reversed, or not at all.

Its saved field order (Property Setter "field_order") lists only part of the form; every custom field it leaves
out is placed by Frappe from its Insert After, and for the Roses Production group that ended behind Connections.
The full order is written instead: each custom field right after the field its Insert After names (its own fields
after it), a tab with everything it holds just before Connections -- never inside the tab it follows -- and a field
whose Insert After names a field that is gone with Farm in Accounting Dimensions (Business Unit is one)."""

import json

import frappe

LAST_TAB = "tab_connections"


def misplaced(order):
	"""The fields the saved order lists after the Connections tab."""
	return order[order.index(LAST_TAB) + 1 :] if LAST_TAB in order else []


def layout(order, fields, standard):
	"""The saved order with every custom field put in place. `order`: the saved field order; `fields`:
	{fieldname: (insert_after, fieldtype, idx)} of the custom fields; `standard`: the doctype's own fieldnames."""
	if LAST_TAB not in order:
		return order
	exists = set(standard) | set(fields)
	# to place: listed after Connections, or not listed at all
	moving = set(misplaced(order)) | {f for f in fields if f not in order}
	if not moving:
		return order
	moved = sorted(moving, key=lambda f: ((fields.get(f) or (None, None, 0))[2] or 0, f))

	def after(f):
		return (fields.get(f) or (None,))[0]

	def is_tab(f):
		return (fields.get(f) or (None, None))[1] == "Tab Break"

	orphans = [f for f in moved if after(f) and after(f) not in exists]
	children = {}
	for f in moved:
		if f not in orphans:
			children.setdefault(after(f), []).append(f)

	tabs = []

	def subtree(f):
		out = [f]
		for c in children.get(f, []):
			if is_tab(c):
				tabs.append(c)  # a tab goes before Connections, not inside the tab it follows
			else:
				out += subtree(c)
		return out

	out = [f for f in order if f not in moving and f in exists]
	for anchor in list(out):
		for c in children.get(anchor, []):
			if is_tab(c):
				tabs.append(c)
				continue
			at = out.index(anchor) + 1
			out[at:at] = subtree(c)
	tail, done = [], 0
	while done < len(tabs):  # a tab's subtree can name further tabs
		tail += subtree(tabs[done])
		done += 1
	placed = set(out) | set(tail)
	rest = [f for f in moved if f not in placed and f not in orphans]
	at = out.index(LAST_TAB)
	out[at:at] = tail + rest
	if orphans:
		at = out.index("farm") + 1 if "farm" in out else out.index(LAST_TAB)
		out[at:at] = orphans
	return out


def fix_field_order():
	"""Write Stock Entry's full field order with every custom field in place. Returns the order written (the saved
	one when nothing had to move)."""
	name = frappe.db.get_value(
		"Property Setter", {"doc_type": "Stock Entry", "property": "field_order"}, "name"
	)
	if not name:
		return []
	order = json.loads(frappe.db.get_value("Property Setter", name, "value") or "[]")
	fields = {
		r.fieldname: (r.insert_after, r.fieldtype, r.idx)
		for r in frappe.get_all(
			"Custom Field",
			filters={"dt": "Stock Entry"},
			fields=["fieldname", "insert_after", "fieldtype", "idx"],
		)
	}
	standard = frappe.get_all("DocField", filters={"parent": "Stock Entry"}, pluck="fieldname")
	new = layout(order, fields, standard)
	if new != order:
		frappe.db.set_value("Property Setter", name, "value", json.dumps(new))
		frappe.clear_cache(doctype="Stock Entry")
	return new
