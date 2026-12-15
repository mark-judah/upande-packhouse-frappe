"""Builds the Packing Guide -- one row per (box, variety) -- straight off the
Sales Order itself, not off allocation's bucket-sourcing details. Allocation
is simply the trigger (call sync_packing_guide once stock is confirmed for a
line); the CONTENT is fully deterministic from the order: how many boxes,
what packrate, what variety/colour goes in each. This is the single source
of truth packing should read instead of recomputing box math -- see
mobile/api.py's get_pick_list_with_farm_pack_list, which used to reinvent
this from scratch (and inconsistently) every time it ran.

Reuses sales_order_engine's own packrate/UOM helpers so this can never
disagree with what the Sales Order itself already computed and validated at
save time (_line_packrate, _uom_factor) -- one formula, not a second one.
"""

import frappe
from frappe.utils import cint, flt

from upande_packhouse.sales_order_engine import _line_packrate, _uom_factor


def _box_kind(it):
	if it.get("custom_mixed_bunch"):
		return "Mixed Bunch"
	if it.get("custom_mixed_box"):
		return "Mixed Box"
	return "Straight Box"


def _group_key(it):
	"""Mixed lines are grouped (and must share one box_number sequence) by
	bunch_group first, then mix_group -- a line can't be both, but this
	matches _box_kind's own precedence."""
	if it.get("custom_mixed_bunch"):
		return it.get("custom_bunch_group") or it.get("custom_line") or it.name
	if it.get("custom_mixed_box"):
		return it.get("custom_mix_group") or it.name
	return it.name  # straight: each line is its own group, never shared


def box_math_problem(it):
	"""Why a line cannot be packed, or None. Its boxes x packrate must come to whole bunches of its UOM: those
	bunches are then spread over the boxes (sync_packing_guide). Lines missing the packrate, bunch size or number
	of boxes are left to the Sales Order's own checks."""
	pack_rate = _line_packrate(it)
	stems_per_bunch = _uom_factor(it.get("uom")) or 0
	num_boxes = int(it.get("custom_number_of_boxes") or 0)
	if not pack_rate or not stems_per_bunch or not num_boxes:
		return None
	total = int(pack_rate * num_boxes)
	if total % stems_per_bunch:
		return frappe._(
			"{0} {1}: {2} boxes of {3} stems is {4} stems, not a whole number of {5}-stem bunches"
		).format(
			it.get("item_code"), it.get("custom_length") or "", num_boxes, pack_rate, total, stems_per_bunch
		)
	return None


def _rows_per_item(it):
	"""One Packing Guide row's worth of numbers for this Sales Order Item --
	everything EXCEPT which box_number it lands on (that's assigned by the
	caller, per group, so mixed colours line up across boxes)."""
	pack_rate = _line_packrate(it)
	stems_per_bunch = _uom_factor(it.uom) or 0
	num_boxes = int(it.get("custom_number_of_boxes") or 0)

	if not pack_rate or not stems_per_bunch or not num_boxes:
		frappe.throw(
			frappe._(
				"Cannot build the Packing Guide for {0}: Packrate, Stems/Bunch (from UOM) and "
				"Number of Boxes must all be set. Fix the Sales Order line first."
			).format(frappe.bold(it.item_code)),
			title=frappe._("Incomplete Line"),
		)

	# a packrate that is not whole bunches still packs when the line's total is: its bunches are spread over
	# its boxes, the first boxes taking one bunch more (329 bunches in 5 boxes: 66, 66, 66, 66, 65)
	per_box = None
	if pack_rate % stems_per_bunch != 0:
		total = int(pack_rate * num_boxes)
		if total % stems_per_bunch == 0:
			whole, extra = divmod(total // stems_per_bunch, num_boxes)
			per_box = [whole + (1 if b <= extra else 0) for b in range(1, num_boxes + 1)]
	if pack_rate % stems_per_bunch != 0 and per_box is None:
		frappe.throw(
			frappe._(
				"{0}'s Packrate ({1} stems/box) is not a whole number of {2}-stem bunches -- "
				"the box math doesn't divide evenly. Fix the Packrate or the bunch size before "
				"packing can be planned."
			).format(frappe.bold(it.item_code), pack_rate, stems_per_bunch),
			title=frappe._("Packrate / Bunch Size Mismatch"),
		)

	bunches = pack_rate // stems_per_bunch
	return {
		"box_kind": _box_kind(it),
		"sales_order_item": it.name,
		"colour": frappe.db.get_value("Item", it.item_code, "custom_color"),
		"variety": it.item_code,
		"stems_per_bunch": stems_per_bunch,
		"bunches": bunches,
		# Computed here, not left to PackingGuide.validate() -- a child row
		# appended via `parent.append(...)` doesn't get its own controller's
		# validate() called just because the parent later saves (confirmed:
		# it stayed 0 until set explicitly). validate() still recomputes it
		# too, as a defensive backstop for anyone editing bunches by hand
		# in the Desk grid afterwards.
		"stems": bunches * stems_per_bunch,
		"length": it.get("custom_length"),
		"pack_rate": pack_rate,
		"box_type": it.get("custom_box_type"),
		# {box number: bunches} when the bunches are spread unevenly over the boxes
		"_per_box": per_box,
	}, num_boxes


def _slot_rows(items, num_boxes):
	"""Packing Guide rows for lines that fill the same bunches stem for stem -- a variety and the one added beside
	it (Add variety, sa._slot_keys) -- as one: the slot's bunches spread over the boxes (the first boxes one more
	when they do not divide), each box filled from the line's own variety first, then the added one. Every box
	holds exactly the slot's share; each line keeps its own bunches (a part bunch goes to the next variety).
	{box number: [row]}."""
	items = sorted(items, key=lambda it: int(it.get("idx") or 0))
	first = items[0]
	stems_per_bunch = _uom_factor(first.uom) or 0
	total = sum(int(round(float(it.get("stock_qty") or 0))) for it in items)
	if not stems_per_bunch or total % stems_per_bunch:
		frappe.throw(
			frappe._(
				"{0} together hold {1} stems, not a whole number of {2}-stem bunches -- the box math doesn't "
				"divide evenly. Fix the lines' stems before packing can be planned."
			).format(", ".join(frappe.bold(it.item_code) for it in items), total, stems_per_bunch),
			title=frappe._("Packrate / Bunch Size Mismatch"),
		)
	bunches = total // stems_per_bunch
	whole, extra = divmod(bunches, num_boxes)
	# each line's own bunches, whole; the last line takes what is left so the slot comes to its bunches
	left = []
	for it in items[:-1]:
		left.append(int(float(it.get("stock_qty") or 0) // stems_per_bunch))
	left.append(bunches - sum(left))
	out = {}
	i = 0
	for box in range(1, num_boxes + 1):
		need = whole + (1 if box <= extra else 0)
		while need > 0 and i < len(items):
			take = min(need, left[i])
			if take > 0:
				it = items[i]
				out.setdefault(box, []).append(
					{
						"box_kind": _box_kind(it),
						"sales_order_item": it.name,
						"colour": frappe.db.get_value("Item", it.item_code, "custom_color"),
						"variety": it.item_code,
						"stems_per_bunch": stems_per_bunch,
						"bunches": take,
						"stems": take * stems_per_bunch,
						"length": it.get("custom_length"),
						# packing reads a guide row's pack_rate as the box's capacity for it
						"pack_rate": take * stems_per_bunch,
						"box_type": it.get("custom_box_type"),
						"box_number": box,
					}
				)
				left[i] -= take
				need -= take
			if left[i] <= 0:
				i += 1
	return out


def _units_of(items):
	"""The group's lines by slot: a variety and the one added beside it together, every other line alone."""
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2 import _slot_keys

	try:
		slot_of = _slot_keys(items)
	except Exception:
		slot_of = {}
	units = {}
	for it in items:
		key = slot_of.get(it.get("name")) or ("line", it.get("name"))
		if key[0] == "line":
			key = ("line", it.get("name"))
		units.setdefault(key, []).append(it)
	return list(units.values())


def _carried_boxes(order_pick_list, items, num_boxes):
	"""The group's box numbers (1..num_boxes) this pick list's rows fill, or None when it has no rows yet.

	A line or mix whose boxes are released over several pick lists (complete mixed boxes released as their
	stock comes in, a straight line's ready and waiting boxes) lists on each pick list only its own boxes:
	packing carries on from where the earlier pick lists stopped (boxes 18-21 after 1-17), the same on every
	device, instead of every pick list starting again at box 1. Pick rows number boxes across the whole order;
	the line's offset takes them back to the group's own numbering."""
	from upande_packhouse.server_scripts.create_mixed_box_picklist import line_box_offset

	names = {it.get("name") for it in items}
	out = set()
	for it in items:
		rows = [
			r
			for r in order_pick_list.get("table_ytkc") or []
			if (r.get("sales_order_item") or r.get("custom_sale_order_item")) == it.get("name")
		]
		if not rows:
			continue
		offset = line_box_offset(it, rows)
		for r in rows:
			box = int(r.get("custom_box_id") or 0) - offset
			if 1 <= box <= num_boxes:
				out.add(box)
	if not names or not out:
		return None
	return out


def _line_bunches_on(order_pick_list, so_item, stems_per_bunch):
	"""Whole bunches of `so_item` on this pick list's rows."""
	stems = sum(
		flt(r.get("stock_qty"))
		for r in order_pick_list.get("table_ytkc") or []
		if (r.get("sales_order_item") or r.get("custom_sale_order_item")) == so_item
	)
	return int(stems / stems_per_bunch + 1e-9) if stems_per_bunch else 0


def _quality_b_box_stems(it):
	"""Stems a Quality B (webstore) line packs per box: the webstore box's pack rate on the line, or 0 when the
	line is not a Quality B one or carries no box."""
	from upande_packhouse.quality_b import ORDER_TYPE

	stems = cint(flt(it.get("custom_pack_rate")))
	if stems <= 0 or not it.get("parent"):
		return 0
	if frappe.db.get_value("Sales Order", it.get("parent"), "order_type") != ORDER_TYPE:
		return 0
	return stems


def _quality_b_boxes(order_pick_list, row, items):
	"""A Quality B line's boxes, its variety alone: full boxes of the webstore box's stems (whole bunches), the
	last box holding what is left. None when the line is not a Quality B one or fits one box."""
	it = next((i for i in items if i.get("name") == row["sales_order_item"]), None)
	per_bunch = cint(row["stems_per_bunch"])
	cap = (_quality_b_box_stems(it) // per_bunch) * per_bunch if it and per_bunch else 0
	if cap <= 0:
		return None
	bunches = _line_bunches_on(order_pick_list, row["sales_order_item"], per_bunch) or cint(row["bunches"])
	if bunches * per_bunch <= cap:
		return None
	out, box, cap_bunches = [], 0, cap // per_bunch
	while bunches > 0:
		box += 1
		take = min(cap_bunches, bunches)
		stems = take * per_bunch
		out.append({**row, "box_number": box, "bunches": take, "stems": stems, "pack_rate": stems})
		bunches -= take
	return out


def sync_packing_guide(order_pick_list, so_items):
	"""(Re)build every Packing Guide row this OPL should have for `so_items`
	(a list of Sales Order Item docs/dicts, all belonging to the same OPL --
	for a straight line this is a single item; for a mixed box/bunch group
	it's every colour line sharing that group).

	Every colour in one mix/bunch group is required to have booked the SAME
	Number of Boxes -- otherwise "box 3" wouldn't mean the same thing across
	colours, which is exactly the gap that let mixed-bunch packing drift out
	of sync with what was actually ordered. This is where that's enforced,
	not left to three different downstream guesses.

	Wipes and rebuilds table_nade wholesale each call (this OPL's own rows
	only -- so_items always covers the OPL's complete group) rather than
	trying to patch it incrementally; the source data (the Sales Order) is
	small and cheap to re-derive from, so there's no reason to reconcile
	diffs by hand.
	"""
	# a line whose stems all went to another line of its variety (Substitute) packs nothing
	so_items = [
		it
		for it in (so_items or [])
		if it.get("stock_qty") is None or flt(it.get("stock_qty")) > 0 or _line_packrate(it)
	]
	if not so_items:
		return

	# a spec's mono and mixed bunches are one box and share one box_number sequence (box_groups)
	from upande_packhouse.box_groups import box_keys

	keys = box_keys(so_items)
	groups = {}
	for it in so_items:
		key = keys.get(it.get("name")) or _group_key(it)
		groups.setdefault(key, []).append(it)

	rows = []
	for key, items in groups.items():
		box_counts = {int(it.get("custom_number_of_boxes") or 0) for it in items}
		units = _units_of(items) if len(items) > 1 else [items]
		pooled = [u for u in units if len(u) > 1]
		per_item_rows = []
		for u in units:
			if len(u) > 1:
				continue
			row, num_boxes = _rows_per_item(u[0])
			per_item_rows.append(row)
			box_counts.add(num_boxes)

		if len(box_counts) > 1:
			names = ", ".join(
				sorted(
					frappe.bold(it.item_code) + " (" + str(int(it.get("custom_number_of_boxes") or 0)) + ")"
					for it in items
				)
			)
			frappe.throw(
				frappe._(
					"Every colour in the same mixed group must book the same Number of Boxes, "
					"so box numbers line up across colours -- {0} disagree. Fix Number of Boxes "
					"on the Sales Order before packing can be planned."
				).format(names),
				title=frappe._("Inconsistent Box Count in Mixed Group"),
			)

		num_boxes = box_counts.pop()
		carried = _carried_boxes(order_pick_list, items, num_boxes)
		# a variety and the one added beside it: spread over the boxes together
		for u in pooled:
			for box_number, box_rows in sorted(_slot_rows(u, num_boxes).items()):
				if carried is None or box_number in carried:
					rows.extend(box_rows)
		for row in per_item_rows:
			if num_boxes == 1 and row["box_kind"] == "Straight Box":
				split = _quality_b_boxes(order_pick_list, row, items)
				if split:
					row.pop("_per_box", None)
					rows.extend(split)
					continue
			per_box = row.pop("_per_box", None)
			# a straight line split over pick lists: this one's boxes hold only the stems on it
			left = (
				_line_bunches_on(order_pick_list, row["sales_order_item"], row["stems_per_bunch"])
				if carried is not None and row["box_kind"] == "Straight Box"
				else None
			)
			for box_number in range(1, num_boxes + 1):
				if carried is None or box_number in carried:
					box_row = {**row, "box_number": box_number}
					if per_box:
						box_row["bunches"] = per_box[box_number - 1]
					if left is not None:
						box_row["bunches"] = min(box_row["bunches"], left)
						left -= box_row["bunches"]
						if box_row["bunches"] <= 0:
							continue
					if per_box or left is not None:
						box_row["stems"] = box_row["bunches"] * row["stems_per_bunch"]
						# packing reads a guide row's pack_rate as the box's capacity
						box_row["pack_rate"] = box_row["stems"]
					rows.append(box_row)

	order_pick_list.set("table_nade", [])
	for row in rows:
		order_pick_list.append("table_nade", row)


def resync_submitted_guide(opl_name, so_doc=None):
	"""Rebuild a submitted pick list's Packing Guide and box count after rows were added straight to it.

	Allocation tops up a submitted pick list by writing its rows directly, which never re-ran
	sync_packing_guide: the guide kept the boxes of the first allocation (1 box of a 7-box line) and packing
	offered only those. A pack list already submitted for the old, shorter guide goes back to draft so the
	new boxes can be packed; it submits again once they are."""
	from frappe.utils import cint, now_datetime

	from upande_packhouse.box_groups import box_keys
	from upande_packhouse.upande_packhouse.doctype.order_pick_list.order_pick_list import count_boxes

	opl = frappe.get_doc("Order Pick List", opl_name)
	if opl.docstatus != 1 or not opl.sales_order:
		return False
	so_doc = so_doc or frappe.get_doc("Sales Order", opl.sales_order)
	keys = box_keys(so_doc.items)
	used = {keys.get(r.sales_order_item or r.custom_sale_order_item) for r in opl.table_ytkc}
	items = [it for it in so_doc.items if keys.get(it.name) in used]
	before = {(r.sales_order_item, cint(r.box_number)): flt(r.stems) for r in opl.table_nade}
	sync_packing_guide(opl, items)
	after = {(r.sales_order_item, cint(r.box_number)): flt(r.stems) for r in opl.table_nade}
	if not opl.table_nade or after == before:
		return False

	frappe.db.delete("Packing Guide", {"parent": opl.name, "parenttype": "Order Pick List"})
	now = now_datetime()
	for idx, row in enumerate(opl.table_nade, 1):
		row.name = frappe.generate_hash(length=10)
		row.parent, row.parenttype, row.parentfield = opl.name, "Order Pick List", "table_nade"
		row.idx, row.docstatus = idx, 1
		row.owner = row.modified_by = frappe.session.user
		row.creation = row.modified = now
		row.db_insert()
	frappe.db.set_value("Order Pick List", opl.name, "total_boxes", count_boxes(opl), update_modified=False)

	# a new box, or a part box that now holds more, has to be packed again
	if any(stems > before.get(key, 0) + 0.001 for key, stems in after.items()):
		_reopen_pack_list(opl.name)
	return True


def _reopen_pack_list(opl_name):
	for fpl in frappe.get_all(
		"Farm Pack List", filters={"order_pick_list": opl_name, "docstatus": 1}, pluck="name"
	):
		frappe.db.set_value(
			"Farm Packlist Item",
			{"parent": fpl, "parenttype": "Farm Pack List"},
			"docstatus",
			0,
			update_modified=False,
		)
		frappe.db.set_value("Farm Pack List", fpl, "docstatus", 0, update_modified=False)
		frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Comment",
				"reference_doctype": "Farm Pack List",
				"reference_name": fpl,
				"content": frappe._("Reopened: {0} gained boxes after this was submitted.").format(opl_name),
			}
		).insert(ignore_permissions=True)
