from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cint, flt, nowdate

from upande_packhouse.packing_guide import sync_packing_guide


def _get_shelf_farm_for_location(location, sales_order_doc=None):
	"""The farm a pick list is for: the Sales Order's own farm when it is an enabled Sales Shelf farm
	(a Chepsito order's pick list is Chepsito's, whatever location it was allocated from), else the
	location's sales farm.

	Derive the sales-shelf farm for a given location name
	by reading Production Settings shelf_locations.
	Returns the first enabled sales_shelf farm found for that location.
	Falls back to querying Farm doctype if needed.
	"""
	if not location and sales_order_doc is None:
		return None

	# Get all enabled farms from Production Settings
	ps = frappe.get_cached_doc("Production Settings")
	enabled_sales_farms = [row.farm for row in (ps.shelf_locations or []) if row.enabled and row.sales_shelf]

	if not enabled_sales_farms:
		return None

	if sales_order_doc is not None:
		own = sales_order_doc.get("custom_farm") or sales_order_doc.get("farm")
		if own in enabled_sales_farms:
			return own

	# Sales Allocation's locations are the Sales Shelf farms themselves (Chepsito, Kapkolia, Karen):
	# the pick list is that farm's.
	if location in enabled_sales_farms:
		return location

	# Else the sales farm whose Farm Location is this location
	placeholders = ", ".join(["%s"] * len(enabled_sales_farms))
	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	result = frappe.db.sql(
		f"""
        SELECT name FROM `tabFarm`
        WHERE name IN ({placeholders})
          AND farm_location = %s
        LIMIT 1
    """,
		enabled_sales_farms + [location],
		as_dict=True,
	)

	# v16 topology: remote locations have no local sales farm. All packing happens
	# at the global sales-shelf farm, so fall back to it (Timau) rather than None —
	# remote buckets are then flagged awaiting_transfer against that farm's shelves.
	return result[0]["name"] if result else enabled_sales_farms[0]


def _get_confirmed_stems_for_location(sales_order, location):
	"""
	Get confirmed stems for the farms at a given location.
	Returns: { so_item_name: confirmed_stems }
	"""
	if not location:
		return {}

	ps = frappe.get_cached_doc("Production Settings")
	enabled_farms = [row.farm for row in (ps.shelf_locations or []) if row.enabled]
	if not enabled_farms:
		return {}

	placeholders = ", ".join(["%s"] * len(enabled_farms))
	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	farm_rows = frappe.db.sql(
		f"""
        SELECT name FROM `tabFarm`
        WHERE name IN ({placeholders})
          AND location = %s
    """,
		enabled_farms + [location],
		as_dict=True,
	)

	location_farms = [r["name"] for r in farm_rows]
	if not location_farms:
		return {}

	farm_placeholders = ", ".join(["%s"] * len(location_farms))
	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	rows = frappe.db.sql(
		f"""
        SELECT cs.sales_order_item, SUM(cs.stems) AS total_stems
        FROM `tabConfirmed Stems` cs
        WHERE cs.parent = %s
          AND cs.parenttype = 'Sales Order'
          AND cs.parentfield = 'custom_confirmed_stems_table'
          AND cs.farm IN ({farm_placeholders})
          AND cs.stems > 0
        GROUP BY cs.sales_order_item
    """,
		[sales_order] + location_farms,
		as_dict=True,
	)

	return {r["sales_order_item"]: r["total_stems"] or 0 for r in rows}


def create_mixed_box_pick_list_for_allocated_items(
	sales_order_doc,
	allocations,
	submit=True,
	location=None,
	return_all=False,
	new_opl=False,
	defer_submit=False,
):
	# One OPL per mix group: return_all gives every OPL's name instead of the first's (see the
	# mixed-bunch builder).
	"""
	Create OPL(s) for allocated MIXED BOX items.
	- Derives shelf farm dynamically from Production Settings + Farm location
	- Uses confirmed stems to determine required quantity (not full order qty)
	- Appends to existing draft OPLs instead of overwriting
	- Sets awaiting_transfer per row for remote-farm buckets
	- OPL stays draft if any row has awaiting_transfer = 1
	"""

	if not allocations:
		frappe.throw(_("No allocations provided to create Pick List"))

	if sales_order_doc.docstatus != 1:
		frappe.throw(_("An Order Pick List can only be created for submitted Sales Orders."))

	# Derive shelf farm from location via Production Settings
	shelf_farm = _get_shelf_farm_for_location(location, sales_order_doc)
	if not shelf_farm:
		shelf_farm = sales_order_doc.farm or "Karen"

	# Get confirmed stems for this location
	confirmed_stems = _get_confirmed_stems_for_location(sales_order_doc.name, location)

	frappe.log_error(title="Mixed Box OPL - Farm", message=f"Location: {location} → Shelf Farm: {shelf_farm}")

	shelf_names = frappe.get_all("Shelf", filters={"farm": shelf_farm}, pluck="name")
	if not shelf_names:
		frappe.throw(f"No shelves found for farm {shelf_farm} (location: {location})")

	# ── Group allocations by SO item ──
	allocations_by_so_item = defaultdict(list)
	for alloc in allocations:
		allocations_by_so_item[alloc["sales_order_item"]].append(alloc)

	# ── Group by mix_group, mixed boxes only ──
	mixed_box_allocations = defaultdict(list)

	for so_item_name, alloc_list in allocations_by_so_item.items():
		so_item = frappe.get_doc("Sales Order Item", so_item_name)

		if so_item.get("custom_mixed_box") != 1:
			continue

		mix_group = so_item.get("custom_mix_group")
		if not mix_group:
			frappe.throw(f"Mixed box item {so_item.item_code} is missing mix_group")

		total_qty = sum(a["qty"] for a in alloc_list)

		allocations_list = []
		for alloc in alloc_list:
			wh = alloc.get("warehouse") or alloc.get("s_warehouse") or ""
			allocations_list.append(
				{
					"bucket_id": alloc["bucket_id"],
					"qty": alloc["qty"],
					"warehouse": wh,
					"stem_length": alloc.get("stem_length"),
					"harvest_batch_no": alloc.get("harvest_batch_no"),
					"downgrade_reason": alloc.get("downgrade_reason", ""),
					"available_exact_stems": alloc.get("available_exact_stems", 0),
					"_shelf_farm": alloc.get("_shelf_farm") or shelf_farm,
					"_is_sales_shelf": alloc.get("_is_sales_shelf", 1),
				}
			)

		mixed_box_allocations[mix_group].append(
			{
				"alloc": {
					"sales_order_item": so_item_name,
					"item_code": so_item.item_code,
					"qty": total_qty,
					"allocations_list": allocations_list,
					"uom": so_item.uom,
					"stock_uom": so_item.stock_uom,
					"conversion_factor": so_item.conversion_factor,
					"stem_length": alloc_list[0].get("stem_length") if alloc_list else None,
					"downgrade_reason": alloc_list[0].get("downgrade_reason", "") if alloc_list else "",
					"available_exact_stems": alloc_list[0].get("available_exact_stems", 0)
					if alloc_list
					else 0,
				},
				"so_item": so_item,
				"sales_order_item_name": so_item_name,
			}
		)

	order_pick_list_names = []

	for mix_group, box_items in mixed_box_allocations.items():
		# Check if any allocation in this group is from a non-sales-shelf farm
		any_awaiting = any(
			not alloc_entry.get("_is_sales_shelf", 1)
			for item in box_items
			for alloc_entry in item["alloc"].get("allocations_list", [])
		)

		all_items_in_mix = frappe.get_all(
			"Sales Order Item",
			filters={"parent": sales_order_doc.name, "custom_mix_group": mix_group, "custom_mixed_box": 1},
			fields=[
				"name",
				"item_code",
				"item_name",
				"qty",
				"delivered_qty",
				"conversion_factor",
				"stock_qty",
			],
		)

		existing_opl = frappe.get_all(
			"Order Pick List",
			filters={"sales_order": sales_order_doc.name, "mix_group": mix_group, "docstatus": ["!=", 2]},
			order_by="creation desc",
			limit=1,
		)
		# new_opl (Sales Allocation v2): every release is its own pick list, its boxes continuing the
		# numbering of the ones before it
		if new_opl:
			existing_opl = []

		if existing_opl:
			opl_name = existing_opl[0]["name"]
			order_pick_list = frappe.get_doc("Order Pick List", opl_name)

			if order_pick_list.docstatus != 0:
				frappe.msgprint(f"OPL {opl_name} already submitted", indicator="orange")
				order_pick_list_names.append(opl_name)
				continue

			# Append new rows -- CONTINUING each item's existing box numbering,
			# never wiping prior rows for this batch's items. This used to
			# remove every existing Pick List Item row for the SO items in
			# this batch and regenerate box-splitting using ONLY this batch's
			# allocations_list -- so a second allocation call for an item
			# already on this OPL lost the first call's bucket/box rows
			# entirely, and custom_total_stems under-reported what was
			# really allocated. Now each item's already-placed stems/boxes
			# (from rows already on the OPL) are carried forward so the
			# splitter picks up filling box (K+1) onward instead of
			# restarting box 1 with only the new batch's stems to work with.
			for item in box_items:
				so_item_name = item["sales_order_item_name"]
				existing_rows = [
					loc for loc in order_pick_list.table_ytkc if loc.sales_order_item == so_item_name
				] + rows_on_other_pick_lists(so_item_name, order_pick_list.name)
				already_stems = sum(loc.stock_qty or 0 for loc in existing_rows)
				offset = line_box_offset(item["so_item"], existing_rows)
				existing_box_ids = {loc.custom_box_id for loc in existing_rows if loc.custom_box_id}
				start_box_num = (max(existing_box_ids) - offset + 1) if existing_box_ids else 1

				box_locs = _generate_box_locations(
					item["alloc"],
					item["so_item"],
					sales_order_doc.name,
					so_item_name,
					shelf_farm=shelf_farm,
					confirmed_qty=confirmed_stems.get(so_item_name, 0),
					already_stems=already_stems,
					start_box_num=start_box_num,
					placed_by_box=placed_stems_by_box(existing_rows, offset),
				)
				for loc in shift_boxes(box_locs, offset):
					order_pick_list.append("table_ytkc", loc)

			total_stems = sum(loc.stock_qty for loc in order_pick_list.table_ytkc)
			order_pick_list.custom_total_stems = total_stems

			# Every colour sharing this mix_group -- not just this batch's --
			# so the guide always reflects the WHOLE group, box numbers lining
			# up across colours, regardless of which colour's stock happened
			# to get allocated in this particular call.
			group_items = _box_items(sales_order_doc, mix_group)
			sync_packing_guide(order_pick_list, group_items)

			order_pick_list.flags.ignore_permissions = True
			order_pick_list.save()

			# Update SO item links BEFORE the helper checks cumulative coverage
			for item in box_items:
				frappe.db.set_value(
					"Sales Order Item",
					item["sales_order_item_name"],
					"custom_opl",
					opl_name,
					update_modified=False,
				)

			# Delegate submit decision to the central helper. It checks cumulative
			# coverage across all OPLs/sessions for every SO item in this mix.
			from upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation import (
				_try_submit_opl_if_complete,
			)

			confirmed_map = {
				item["sales_order_item_name"]: confirmed_stems.get(item["sales_order_item_name"])
				for item in box_items
				if confirmed_stems.get(item["sales_order_item_name"])
			}
			submitted = not defer_submit and _try_submit_opl_if_complete(
				opl_name, confirmed_by_item=confirmed_map or None
			)

			if submitted:
				frappe.msgprint(f"OPL {opl_name} submitted (fully allocated)", indicator="green")
			else:
				reason = "awaiting transfer" if any_awaiting else "partial allocation"
				frappe.msgprint(f"OPL {opl_name} updated (draft — {reason})", indicator="blue")

			order_pick_list_names.append(opl_name)

		else:
			# Create new OPL
			order_pick_list = frappe.new_doc("Order Pick List")
			order_pick_list.sales_order = sales_order_doc.name
			order_pick_list.customer = sales_order_doc.customer
			order_pick_list.order_name = sales_order_doc.custom_order_name
			order_pick_list.date_created = nowdate()
			order_pick_list.farm = shelf_farm
			order_pick_list.custom_business_unit = sales_order_doc.business_unit
			order_pick_list.mix_group = mix_group
			order_pick_list.custom_allocated_pick_list = 1

			total_stems = sum(item["alloc"]["qty"] for item in box_items)
			order_pick_list.custom_total_stems = total_stems

			for item in box_items:
				earlier = rows_on_other_pick_lists(item["sales_order_item_name"])
				offset = line_box_offset(item["so_item"], earlier)
				ids = [int(r.custom_box_id) - offset for r in earlier if r.custom_box_id]
				box_locs = _generate_box_locations(
					item["alloc"],
					item["so_item"],
					sales_order_doc.name,
					item["sales_order_item_name"],
					shelf_farm=shelf_farm,
					confirmed_qty=confirmed_stems.get(item["sales_order_item_name"], 0),
					already_stems=sum(r.stock_qty or 0 for r in earlier),
					start_box_num=(max(ids) + 1) if ids else 1,
					placed_by_box=placed_stems_by_box(earlier, offset) if earlier else None,
				)
				for loc in shift_boxes(box_locs, offset):
					order_pick_list.append("table_ytkc", loc)

			group_items = _box_items(sales_order_doc, mix_group)
			sync_packing_guide(order_pick_list, group_items)

			order_pick_list.flags.ignore_permissions = True
			order_pick_list.save()

			# Update SO item links BEFORE the helper checks cumulative coverage
			for item in box_items:
				frappe.db.set_value(
					"Sales Order Item",
					item["sales_order_item_name"],
					"custom_opl",
					order_pick_list.name,
					update_modified=False,
				)

			# Delegate submit decision to the central helper
			from upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation import (
				_try_submit_opl_if_complete,
			)

			confirmed_map = {
				item["sales_order_item_name"]: confirmed_stems.get(item["sales_order_item_name"])
				for item in box_items
				if confirmed_stems.get(item["sales_order_item_name"])
			}
			submitted = not defer_submit and _try_submit_opl_if_complete(
				order_pick_list.name, confirmed_by_item=confirmed_map or None
			)

			if submitted:
				frappe.msgprint(f"OPL {order_pick_list.name} created and submitted", indicator="green")
			else:
				reason = "awaiting transfer" if any_awaiting else "partial allocation"
				frappe.msgprint(f"OPL {order_pick_list.name} created (draft — {reason})", indicator="blue")

			order_pick_list_names.append(order_pick_list.name)

	if return_all:
		return order_pick_list_names
	return order_pick_list_names[0] if order_pick_list_names else None


def _check_mix_group_complete(order_pick_list, all_items_in_mix, confirmed_stems=None):
	"""
	Returns True if all items in the mix group are fully allocated in the OPL.
	Uses confirmed stems as the target if available.
	"""
	item_totals = defaultdict(float)
	for loc in order_pick_list.table_ytkc:
		if loc.sales_order_item:
			item_totals[loc.sales_order_item] += loc.stock_qty or 0

	for item_info in all_items_in_mix:
		# Use confirmed stems if available, otherwise full order qty
		confirmed_qty = confirmed_stems.get(item_info["name"], 0) if confirmed_stems else 0
		if confirmed_qty > 0:
			required = confirmed_qty
		else:
			required = (item_info["qty"] - item_info["delivered_qty"]) * (item_info["conversion_factor"] or 1)

		allocated = item_totals.get(item_info["name"], 0)
		if abs(allocated - required) > 1:
			return False
	return True


def placed_stems_by_box(rows, offset=0):
	"""{box_id: stems} already sitting on the OPL for one Sales Order Item, by the line's own box number
	(1..its boxes): `offset` is taken off the order-wide numbers the rows carry (line_box_offset)."""
	placed = defaultdict(float)
	for row in rows:
		if row.custom_box_id:
			placed[int(row.custom_box_id) - offset] += row.stock_qty or 0
	return placed


def _box_items(sales_order_doc, mix_group):
	"""Every line packed in this mix group's box: its mono bunches and the mixed bunches of its spec
	(box_groups), so the packing guide lists the whole box."""
	from upande_packhouse.box_groups import box_keys

	keys = box_keys(sales_order_doc.items)
	return [it for it in sales_order_doc.items if keys[it.name] == ("box", str(mix_group))]


def order_box_offset(so_item):
	"""Boxes of the order's lines before this one: box numbers run across the whole order (line 1's boxes
	1-3, line 2's 4-5, ...) so a part allocation's next pick list carries on from the last box number
	instead of starting at 1 again. A mixed box or bunch counts once, at its first line."""
	parent = so_item.get("parent")
	if not parent:
		return 0
	from upande_packhouse.box_groups import box_keys

	offset, start_of = 0, {}
	lines = frappe.get_all(
		"Sales Order Item",
		filters={"parent": parent},
		fields=[
			"name",
			"parent",
			"custom_number_of_boxes",
			"custom_mixed_box",
			"custom_mix_group",
			"custom_mix_name",
			"custom_mixed_bunch",
			"custom_bunch_group",
		],
		order_by="idx",
	)
	# a spec's mono and mixed bunches are one box: counted once, at its first line
	keys = box_keys(lines)
	for r in lines:
		key = keys[r.name]
		if key not in start_of:
			start_of[key] = offset
			offset += cint(r.custom_number_of_boxes) or 1
		if r.name == so_item.get("name"):
			return start_of[key]
	return 0


def rows_on_other_pick_lists(so_item_name, opl_name=None):
	"""The line's rows on its order's other live pick lists: a part allocation's boxes, so the next pick
	list fills the boxes after them instead of numbering from the line's first box again."""
	return frappe.db.sql(
		"""
		SELECT pli.custom_box_id, pli.stock_qty
		FROM `tabPick List Item` pli
		INNER JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
		WHERE pli.parenttype = 'Order Pick List' AND pli.sales_order_item = %(soi)s
			AND opl.docstatus < 2 AND opl.name != %(opl)s
		""",
		{"soi": so_item_name, "opl": opl_name or ""},
		as_dict=True,
	)


def line_box_offset(so_item, existing_rows):
	"""order_box_offset, except for a pick list whose rows were numbered from 1 per line before box
	numbers ran across the order: its new rows carry on in that same numbering."""
	offset = order_box_offset(so_item)
	ids = [int(r.custom_box_id) for r in existing_rows if r.custom_box_id]
	return 0 if ids and min(ids) <= offset else offset


def shift_boxes(locs, offset):
	if offset:
		for loc in locs:
			if loc.get("custom_box_id"):
				loc["custom_box_id"] = int(loc["custom_box_id"]) + offset
	return locs


def mix_stems_per_box(so_item):
	"""Stems a box of a mixed box or bunch line holds: its pack rate -- or, when a variety added beside it left
	stems that do not divide by its boxes (the pack rate is their whole-stem share), the share rounded up, so
	every stem fits; the two varieties are packed in the same bunches."""
	rate = int(so_item.get("custom_packrate_mixed_box") or 10)
	stems = flt(so_item.get("stock_qty"))
	boxes = int(so_item.get("custom_number_of_boxes") or 1)
	if stems > rate * boxes and stems - rate * boxes < boxes:
		return -(-int(stems + 0.5) // boxes)
	return rate


def mix_packrate(so_item):
	"""The Packrate a mix line's pick rows link to: its stems a box (custom_packrate_mixed_box), provisioned when
	no Packrate of that number exists yet -- a variety added beside another takes a share (18, 2) no spec made."""
	from upande_packhouse.spec import _ensure_packrate

	return _ensure_packrate(so_item.get("custom_packrate_mixed_box"))


def open_box_slots(placed_by_box, stems_per_box, num_boxes, start_box_num=1):
	"""[(box_num, free_stems)] for every box of the line that still has room.

	Unallocating a bucket deletes its Pick List Item rows but leaves the other
	buckets' rows on their original box numbers, so the boxes on an OPL are not
	a solid 1..max(box_id) run: unallocate the bucket that filled boxes 1-5 of a
	10-box line and boxes 6-10 remain. Continuing from max(box_id) + 1 then saw
	0 boxes left and rejected the re-allocation as over-allocated. Counting what
	is really in each box finds the gap (and a box a removed bucket only half
	filled) and fills it.

	Without `placed_by_box` (a fresh OPL) this is boxes start_box_num..num_boxes,
	each empty.
	"""
	if placed_by_box is None:
		return [(b, stems_per_box) for b in range(start_box_num, num_boxes + 1)]
	return [
		(b, stems_per_box - placed_by_box.get(b, 0))
		for b in range(1, num_boxes + 1)
		if placed_by_box.get(b, 0) < stems_per_box - 0.001
	]


def _generate_box_locations(
	alloc,
	so_item,
	sales_order_name,
	sales_order_item_name,
	shelf_farm=None,
	confirmed_qty=0,
	already_stems=0,
	start_box_num=1,
	placed_by_box=None,
):
	"""
	Split a single allocation into box-level OPL rows based on packrate.
	Handles multi-bucket allocations and sets awaiting_transfer per row.

	When confirmed_qty > 0, uses it as the target instead of packrate * num_boxes.
	This supports partial confirmation where a location only handles a portion of the order.

	already_stems / start_box_num let this be called AGAIN for an item that
	already has some boxes filled on this OPL from an earlier allocation call
	(a second bucket, a top-up): already_stems is subtracted from the total
	still needed, and box numbering picks up at start_box_num instead of
	restarting at 1 -- so a second call fills the REMAINING boxes rather
	than replacing the first call's boxes with a shorter, incomplete set.

	placed_by_box (see placed_stems_by_box) is what is really in each box on the
	OPL; when given, the free boxes come from it rather than from start_box_num,
	so boxes emptied by an unallocation are refilled (see open_box_slots).
	"""
	item_code = alloc["item_code"]
	allocations_list = alloc.get("allocations_list", [])

	if not allocations_list:
		wh = alloc.get("warehouse") or alloc.get("s_warehouse") or ""
		allocations_list = [
			{
				"bucket_id": alloc.get("bucket_id"),
				"qty": alloc["qty"],
				"warehouse": wh,
				"stem_length": alloc.get("stem_length"),
				"downgrade_reason": alloc.get("downgrade_reason", ""),
				"available_exact_stems": alloc.get("available_exact_stems", 0),
				"_shelf_farm": shelf_farm,
				"_is_sales_shelf": 1,
			}
		]

	if so_item.get("custom_mixed_box") == 1:
		stems_per_box = mix_stems_per_box(so_item)
		num_boxes = int(so_item.get("custom_number_of_boxes") or 1)
	else:
		stems_per_box = int(so_item.get("custom_packrate") or 10)
		num_boxes = int(so_item.get("custom_number_of_boxes") or 1)

	conversion_factor = so_item.conversion_factor or 1
	sales_uom = so_item.uom
	stock_uom = so_item.stock_uom

	# Remaining need, net of whatever earlier allocation calls already placed
	# into this line's boxes on this OPL.
	box_slots = open_box_slots(placed_by_box, stems_per_box, num_boxes, start_box_num)
	# Box splitting whenever the line is filled against its boxes; flat rows only
	# for a location's partial confirmation.
	use_box_splitting = confirmed_qty == 0

	if use_box_splitting:
		# Original box-splitting logic for full allocations
		return _generate_box_locations_with_splitting(
			alloc,
			so_item,
			sales_order_name,
			sales_order_item_name,
			allocations_list,
			stems_per_box,
			box_slots,
			conversion_factor,
			sales_uom,
			stock_uom,
			shelf_farm,
			item_code,
		)
	else:
		# Flat rows — one row per bucket contribution, no box splitting
		# Used for partial confirmations
		return _generate_flat_locations(
			alloc,
			so_item,
			sales_order_name,
			sales_order_item_name,
			allocations_list,
			conversion_factor,
			sales_uom,
			stock_uom,
			shelf_farm,
			item_code,
			start_box_num=start_box_num,
		)


def _generate_flat_locations(
	alloc,
	so_item,
	sales_order_name,
	sales_order_item_name,
	allocations_list,
	conversion_factor,
	sales_uom,
	stock_uom,
	shelf_farm,
	item_code,
	start_box_num=1,
):
	"""Generate one OPL row per bucket — no box splitting. For partial allocations."""
	locations = []
	box_counter = start_box_num

	for alloc_entry in allocations_list:
		bucket_id = alloc_entry["bucket_id"]
		stems = alloc_entry["qty"]
		actual_farm = alloc_entry.get("_shelf_farm") or shelf_farm
		is_sales_shelf = alloc_entry.get("_is_sales_shelf", 1)
		awaiting_transfer = 0 if is_sales_shelf else 1

		shelf_str = _lookup_shelf(actual_farm, item_code, bucket_id, shelf_farm)

		loc = {
			"item_code": item_code,
			"bucket": bucket_id,
			"custom_sale_order_item": sales_order_item_name,
			"item_name": so_item.item_name,
			"stock_uom": stock_uom,
			"uom": sales_uom,
			"qty": stems / conversion_factor,
			"stem_length": alloc_entry.get("stem_length")
			or alloc.get("stem_length")
			or so_item.custom_length,
			"stock_qty": stems,
			"conversion_factor": conversion_factor,
			"source_warehouse": alloc_entry.get("warehouse") or "",
			"sales_order_item": sales_order_item_name,
			"farm": actual_farm,
			"custom_consignee": so_item.get("custom_consignee"),
			"custom_box_label": so_item.get("custom_box_label"),
			"custom_box_id": box_counter,
			"packrate": (
				mix_packrate(so_item)
				if so_item.get("custom_mixed_box") == 1
				else so_item.get("custom_packrate")
			),
			"custom_flower_food": so_item.get("custom_flower_food"),
			# A bucket on a sales shelf is already here: ready to issue, like the straight-box
			# rows. Only a remote bucket waits (awaiting_transfer) until it is shelved at the hub.
			"custom_ready_for_packing": 0 if awaiting_transfer else 1,
			"shelf": shelf_str,
			"downgrade_reason": alloc_entry.get("downgrade_reason", ""),
			"available_stems_of_exact_length": alloc_entry.get("available_exact_stems", 0),
			"awaiting_transfer": awaiting_transfer,
		}

		locations.append(loc)
		box_counter += 1

	return locations


def _generate_box_locations_with_splitting(
	alloc,
	so_item,
	sales_order_name,
	sales_order_item_name,
	allocations_list,
	stems_per_box,
	box_slots,
	conversion_factor,
	sales_uom,
	stock_uom,
	shelf_farm,
	item_code,
):
	"""Fill `box_slots` in order from the allocated buckets. A partial allocation
	leaves its last box part-filled and the boxes after it empty. `box_slots` is the
	[(box_num, free_stems)] still to fill (see open_box_slots) -- the caller has
	already netted off whatever earlier calls filled."""
	locations = []
	bucket_index = 0
	current_bucket_remaining = 0
	current_bucket = None

	for box_num, free_stems in box_slots:
		stems_needed = free_stems
		contributions = []

		while stems_needed > 0:
			if current_bucket_remaining == 0:
				if bucket_index >= len(allocations_list):
					break
				current_bucket = allocations_list[bucket_index]
				current_bucket_remaining = current_bucket["qty"]
				bucket_index += 1

			take = min(stems_needed, current_bucket_remaining)
			contributions.append(
				{
					"bucket_id": current_bucket["bucket_id"],
					"stems": take,
					"warehouse": current_bucket.get("warehouse") or current_bucket.get("s_warehouse") or "",
					# each bucket at its own allocated length, not the line's first bucket's
					"stem_length": current_bucket.get("stem_length"),
					"downgrade_reason": current_bucket.get("downgrade_reason", ""),
					"available_exact_stems": current_bucket.get("available_exact_stems", 0),
					"_shelf_farm": current_bucket.get("_shelf_farm") or shelf_farm,
					"_is_sales_shelf": current_bucket.get("_is_sales_shelf", 1),
				}
			)
			stems_needed -= take
			current_bucket_remaining -= take

		for contrib in contributions:
			bucket_id = contrib["bucket_id"]
			actual_farm = contrib.get("_shelf_farm") or shelf_farm
			is_sales_shelf = contrib.get("_is_sales_shelf", 1)
			awaiting_transfer = 0 if is_sales_shelf else 1

			shelf_str = _lookup_shelf(actual_farm, item_code, bucket_id, shelf_farm)

			loc = {
				"item_code": item_code,
				"bucket": bucket_id,
				"custom_sale_order_item": sales_order_item_name,
				"item_name": so_item.item_name,
				"stock_uom": stock_uom,
				"uom": sales_uom,
				"qty": contrib["stems"] / conversion_factor,
				"stem_length": contrib.get("stem_length")
				or alloc.get("stem_length")
				or so_item.custom_length,
				"stock_qty": contrib["stems"],
				"conversion_factor": conversion_factor,
				"source_warehouse": contrib["warehouse"],
				"sales_order_item": sales_order_item_name,
				"farm": actual_farm,
				"custom_consignee": so_item.get("custom_consignee"),
				"custom_box_label": so_item.get("custom_box_label"),
				"custom_box_id": box_num,
				"packrate": (
					mix_packrate(so_item)
					if so_item.get("custom_mixed_box") == 1
					else so_item.get("custom_packrate")
				),
				"custom_flower_food": so_item.get("custom_flower_food"),
				# See _generate_flat_locations: a sales-shelf bucket is ready, a remote one waits.
				"custom_ready_for_packing": 0 if awaiting_transfer else 1,
				"shelf": shelf_str,
				"downgrade_reason": contrib.get("downgrade_reason", ""),
				"available_stems_of_exact_length": contrib.get("available_exact_stems", 0),
				"awaiting_transfer": awaiting_transfer,
			}

			locations.append(loc)

	# Anything still sitting in the current bucket, or in buckets never even
	# reached, means MORE was allocated than num_boxes x stems_per_box can
	# hold. This used to be silently dropped -- allocated, visible in Bucket
	# Allocation Status, but never written to any Pick List Item row at all.
	leftover = current_bucket_remaining + sum(b["qty"] for b in allocations_list[bucket_index:])
	if leftover > 0:
		frappe.throw(
			_(
				"Over-allocated for {0}: {1} stem(s) more than the {2} remaining box(es) x {3} "
				"stems/box can hold. Reduce the allocation, or raise Number of Boxes on the "
				"Sales Order."
			).format(item_code, leftover, len(box_slots), stems_per_box),
			title=_("Overpacked"),
		)

	return locations


def _lookup_shelf(actual_farm, item_code, bucket_id, fallback_farm):
	"""Look up shelf for a bucket, trying actual farm first then fallback."""
	matching_shelves = frappe.db.sql(
		"""
        SELECT s.name AS shelf
        FROM `tabShelf Item` si
        INNER JOIN `tabShelf` s ON s.name = si.parent
        WHERE s.farm = %s AND si.variety = %s AND si.bucket_id = %s
        LIMIT 3
    """,
		[actual_farm, item_code, bucket_id],
		as_dict=True,
	)

	if not matching_shelves and actual_farm != fallback_farm:
		matching_shelves = frappe.db.sql(
			"""
            SELECT s.name AS shelf
            FROM `tabShelf Item` si
            INNER JOIN `tabShelf` s ON s.name = si.parent
            WHERE s.farm = %s AND si.variety = %s AND si.bucket_id = %s
            LIMIT 3
        """,
			[fallback_farm, item_code, bucket_id],
			as_dict=True,
		)

	if not matching_shelves:
		matching_shelves = frappe.db.sql(
			"""
            SELECT s.name AS shelf
            FROM `tabShelf Item` si
            INNER JOIN `tabShelf` s ON s.name = si.parent
            WHERE si.bucket_id = %s
            LIMIT 3
        """,
			[bucket_id],
			as_dict=True,
		)

	if not matching_shelves:
		frappe.throw(
			f"Bucket '{bucket_id}' for item '{item_code}' not found on any shelf. "
			"Please refresh and try again."
		)

	# `shelf` is a single Link field, but a bucket can have more than one Shelf
	# Item row for the same variety on the SAME shelf (e.g. the shelving-side
	# stem-length bug that used to stamp every row with one bucket-wide length
	# -- fixed, but old/duplicate rows can still exist). Joining every row's
	# shelf name unique-ified still gives one real shelf in the normal case;
	# joining them RAW (the old behaviour) turned 2 rows on the same shelf
	# into "K73B, K73B", which then fails Link validation outright.
	distinct_shelves = list(dict.fromkeys(s["shelf"] for s in matching_shelves))
	if len(distinct_shelves) > 1:
		frappe.log_error(
			title="Bucket spans multiple shelves",
			message=f"bucket_id={bucket_id} item_code={item_code}: Shelf Item rows point to "
			f"more than one shelf ({', '.join(distinct_shelves)}). Using the first; "
			f"the underlying Shelf Item rows should be reviewed.",
		)
	return distinct_shelves[0]
