# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Update Items on a submitted Sales Order, with the order's own item fields.

ERPNext's Update Items (update_child_qty_rate) adds and changes lines of a submitted order but only knows its
standard fields: item, qty, rate, UOM, delivery date. A rose line also carries its Specification, stem length, box
type, boxes, pack rate, mix and bunch groups, source warehouse ... -- what the spec picker fills on a draft. Here:
  1. ERPNext's own update runs on the standard fields (its checks: what is delivered, billed, reserved),
  2. each new or changed line gets its other fields from the dialog,
  3. the order engine sets those lines as a draft save would (stems from boxes x pack rate, the price by stem
     length, the source warehouse and truck) -- every other line is left exactly as it was,
  4. one update-after-submit save,
  5. the plan and the pick lists follow the lines, once, from the order as it was before step 1
     (allocation_plan.follow_changed_lines): each changed or added line is confirmed for its stems.
"""

import json

import frappe
from frappe import _
from frappe.utils import flt

# what ERPNext's update reads; everything else on a dialog row is set here
STANDARD = ("docname", "item_code", "qty", "rate", "uom", "conversion_factor", "delivery_date", "description")
# never taken from the dialog: the order engine or the system owns them
SYSTEM = {
	"name",
	"idx",
	"parent",
	"parenttype",
	"parentfield",
	"doctype",
	"docstatus",
	"stock_qty",
	"amount",
	"base_amount",
	"base_rate",
	"net_rate",
	"net_amount",
	"delivered_qty",
	"billed_amt",
	"custom_opl",
	"custom_fully_allocated",
	# an old field labelled like the real one (warehouse, "Source Warehouse")
	"custom_source_warehouse",
}
# what makes a line part of a mix: a new line that replaces a removed mix line takes these from it
MIX_FIELDS = (
	"custom_mixed_box",
	"custom_mixed_bunch",
	"custom_mix_group",
	"custom_mix_name",
	"custom_bunch_group",
	"custom_box_mix",
	"custom_packrate_mixed_box",
	"custom_number_of_boxes",
	"custom_box_type",
)


def _in_mix(row):
	return bool(row.get("custom_mixed_box") or row.get("custom_mixed_bunch") or row.get("custom_mix_name"))


def mix_takeovers(removed, added):
	"""[(added row, removed row)]: each added line with no mix of its own takes the place of a mix line removed in
	the same update -- one of the same stem length first, else the next one -- so a variety swapped into a mix
	stays in it instead of becoming a straight line of its own."""
	free = [r for r in removed if _in_mix(r)]
	out = []
	for row in added:
		if _in_mix(row) or not free:
			continue
		match = next(
			(r for r in free if (r.get("custom_length") or "") == (row.get("custom_length") or "")), None
		)
		match = match or free[0]
		free.remove(match)
		out.append((row, match))
	return out


def _allocated(line):
	"""Why `line` (a Sales Order Item) cannot take another variety: stems allocated, picked, delivered or billed.
	None when nothing holds it yet."""
	if flt(line.get("delivered_qty")) or flt(line.get("billed_amt")):
		return _("it is delivered or billed")
	if frappe.db.exists(
		"Bucket Allocations", {"sales_order_item": line.name, "cancelled": ("in", (0, None))}
	):
		return _("stems are allocated to it")
	if frappe.db.sql(
		"""SELECT 1 FROM `tabPick List Item` pli
		INNER JOIN `tabOrder Pick List` o ON o.name = pli.parent AND o.docstatus < 2
		WHERE pli.sales_order_item = %s LIMIT 1""",
		line.name,
	):
		return _("it is on a pick list")
	return None


def variety_swaps(so, items):
	"""{line: new item} for the dialog rows that keep their line but name another variety. ERPNext's update never
	changes an existing line's item, so these are swapped here -- only while nothing is allocated to the line."""
	by_name = {r.name: r for r in so.items}
	swaps = {}
	for t in items:
		line = by_name.get(t.get("docname"))
		if not line or not t.get("item_code") or t["item_code"] == line.item_code:
			continue
		why = _allocated(line)
		if why:
			frappe.throw(
				_("Row {0}: {1} cannot be changed to {2}: {3}. Release it first.").format(
					line.idx, frappe.bold(line.item_code), frappe.bold(t["item_code"]), why
				),
				title=_("Variety already allocated"),
			)
		swaps[line.name] = t["item_code"]
	return swaps


def _swap_variety(row, item_code):
	"""The line now asks for `item_code`; its quantity, UOM, rate, boxes and spec stay as they are."""
	item = frappe.get_cached_doc("Item", item_code)
	row.item_code = item.name
	row.item_name = item.item_name
	row.description = item.description or item.item_name
	if row.meta.has_field("item_group"):
		row.item_group = item.item_group
	if row.meta.has_field("brand"):
		row.brand = item.brand


def _editable_fields():
	"""The fields a line takes from the dialog besides ERPNext's own: the order's custom item fields (Specification,
	stem length, boxes, pack rate, mix, source warehouse ...) and the warehouse -- not read-only, not the system's."""
	meta = frappe.get_meta("Sales Order Item")
	skip = {
		"Section Break",
		"Column Break",
		"Tab Break",
		"HTML",
		"Button",
		"Fold",
		"Table",
		"Table MultiSelect",
	}
	return {
		f.fieldname
		for f in meta.fields
		if (f.get("is_custom_field") or f.fieldname == "warehouse")
		and f.fieldtype not in skip
		and not f.read_only
		and f.fieldname not in SYSTEM
	}


def _rebook_reserved(so, old):
	"""Reserved stock follows the lines: the new varieties' and the old ones' bins are counted again."""
	from erpnext.stock.stock_balance import get_reserved_qty, update_bin_qty

	so.update_reserved_qty()
	for item_code, warehouse in old:
		if item_code and warehouse:
			update_bin_qty(item_code, warehouse, {"reserved_qty": get_reserved_qty(item_code, warehouse)})


@frappe.whitelist(methods=["POST"])
def update_items(sales_order: str, trans_items: str):
	"""Add and change lines of submitted `sales_order`: `trans_items` = the dialog's rows (docname for an
	existing line), with any Sales Order Item field."""
	from upande_packhouse import allocation_plan

	before = allocation_plan.line_keys(frappe.get_doc("Sales Order", sales_order))
	# the order's own saves below leave the plan alone: it follows the lines once, from the order as it was
	frappe.flags.following_lines = {*(frappe.flags.get("following_lines") or ()), sales_order}
	try:
		out = _update_items(sales_order, trans_items)
	finally:
		frappe.flags.following_lines = set(frappe.flags.following_lines) - {sales_order}
	allocation_plan.follow_changed_lines(frappe.get_doc("Sales Order", sales_order), before)
	return out


def _update_items(sales_order, trans_items):
	from erpnext.controllers.accounts_controller import update_child_qty_rate

	items = [
		t
		for t in (json.loads(trans_items) if isinstance(trans_items, str) else trans_items)
		if t.get("item_code")
	]
	so = frappe.get_doc("Sales Order", sales_order)
	so.check_permission("write")
	if so.docstatus != 1:
		frappe.throw(_("{0} is not submitted: edit its lines on the form.").format(sales_order))
	before = {r.name for r in so.items}
	kept_names = {t.get("docname") for t in items if t.get("docname")}
	removed = [r.as_dict() for r in so.items if r.name not in kept_names]
	swaps = variety_swaps(so, items)
	old_items = {r.name: (r.item_code, r.warehouse) for r in so.items if r.name in swaps}

	# 1. ERPNext's own update: what it allows on a submitted order, on its own fields (a swapped line still under
	#    its old variety: ERPNext leaves an existing line's item alone)
	standard = []
	for t in items:
		row = {k: t.get(k) for k in STANDARD if k in t}
		if t.get("docname") in swaps:
			row["item_code"] = old_items[t["docname"]][0]
		standard.append(row)
	update_child_qty_rate("Sales Order", json.dumps(standard, default=str), sales_order, "items")

	# 2. each new or changed line gets its other fields; new lines in the dialog's order
	so = frappe.get_doc("Sales Order", sales_order)
	added = sorted((r for r in so.items if r.name not in before), key=lambda r: r.idx)
	new_items = [t for t in items if not t.get("docname")]
	by_name = {r.name: r for r in so.items}
	pairs = [(by_name[t["docname"]], t) for t in items if t.get("docname") in by_name]
	pairs += list(zip(added, new_items, strict=False))
	editable = _editable_fields()
	touched = set()
	for row, _t in pairs:
		if row.name in swaps:
			_swap_variety(row, swaps[row.name])
			touched.add(row.name)
	for row, t in pairs:
		changed = False
		for field in editable:
			if field in t and (t.get(field) or None) != (row.get(field) or None):
				row.set(field, t.get(field))
				changed = True
		if changed or row.name not in before:
			touched.add(row.name)
	for row, gone in mix_takeovers(removed, added):
		for field in MIX_FIELDS:
			row.set(field, gone.get(field))
		touched.add(row.name)
	if not touched:
		return {"updated": 0}

	# 3. the order engine on those lines only: every other line stays exactly as it was
	kept = {r.name: r.as_dict() for r in so.items if r.name not in touched}
	price_list = so.selling_price_list
	from upande_packhouse import roses_warehouse_map, sales_order_engine

	sales_order_engine.sales_order_before_validate(so)
	roses_warehouse_map.sales_order_apply_routing(so)
	sales_order_engine.sales_order_price(so)
	so.selling_price_list = price_list  # the order's price list stays as submitted
	for r in so.items:
		if r.name in kept:
			r.update({k: v for k, v in kept[r.name].items() if k not in ("name", "idx", "parent")})
	so.calculate_taxes_and_totals()

	# 4. one save as an update after submit
	so.flags.ignore_validate_update_after_submit = True
	so.flags.ignore_permissions = True
	so.save()
	if swaps:
		_rebook_reserved(so, old_items.values())
	# the planning page reads the new lines now, not after its minute of shared reads
	from upande_packhouse.api.v2 import allocation_playground

	allocation_playground._changed()
	return {"updated": len(touched), "added": len(added)}
