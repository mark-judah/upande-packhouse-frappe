# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Sea freight orders for the packhouse app: every open Sales Order whose Mode Of Transport is Sea Freight.
#
#   - The production app tags each harvest with the order line it is for and, once every line is 100% harvested,
#     marks the order harvested (Sales Order custom_sea_freight_harvested).
#   - `orders()` lists them here with what was ordered, harvested, received and packed, and the buckets to expect.
#   - `receive()` takes the scanned buckets in: it builds the order's Order Pick List from them (one per line,
#     boxes split by packrate like an allocation), marks every row issued, and marks the order received, so it
#     packs on the Packing screen like any other order.
#   - `pick_lists()` names the pick lists of sea freight orders, for the Packing screen's Sea Freight banner.

import frappe
from frappe import _
from frappe.utils import now_datetime

SEA_FREIGHT = "Sea Freight"
CLOSED = ("Completed", "Closed", "Cancelled")


def _allow_unshelved_buckets():
	"""Sea freight buckets go from the scan straight to packing, never onto a shelf, so the pick list builder's
	shelf lookup is told to accept them: for the buckets in `frappe.flags.sea_freight_buckets` (set only while
	receive() builds the pick lists, per request) it returns no shelf instead of failing."""
	from upande_packhouse.server_scripts import create_mixed_box_picklist as boxes

	if getattr(boxes._lookup_shelf, "_sea_freight", False):
		return
	original = boxes._lookup_shelf

	def lookup(actual_farm, item_code, bucket_id, fallback_farm):
		if bucket_id in (frappe.flags.get("sea_freight_buckets") or ()):
			return ""
		return original(actual_farm, item_code, bucket_id, fallback_farm)

	lookup._sea_freight = True
	boxes._lookup_shelf = lookup


def _tagged(entry):
	"""The sea freight order on this Harvesting or receipt entry: its own tag, else (a receipt made before receipts
	carried it) the tag of a harvest it received."""
	if entry.get("custom_sea_freight_order"):
		return entry.custom_sea_freight_order
	if entry.stock_entry_type == "Harvesting" or not frappe.db.has_column(
		"Stock Entry", "custom_receiving_entry"
	):
		return None
	return frappe.db.get_value(
		"Stock Entry",
		{"custom_receiving_entry": entry.name, "docstatus": 1, "custom_sea_freight_order": ["is", "set"]},
		"custom_sea_freight_order",
	)


def sea_freight_order_of(bucket_id):
	"""The sea freight order the bucket is carrying now (its latest harvest or receipt is for one), else None."""
	if not bucket_id or not frappe.db.has_column("Stock Entry", "custom_sea_freight_order"):
		return None
	from upande_packhouse.api.v2.cold_room import RECEIPT_TYPES

	last = frappe.get_all(
		"Stock Entry",
		filters={
			"custom_bucket_id": bucket_id,
			"docstatus": 1,
			"stock_entry_type": ["in", ("Harvesting", *RECEIPT_TYPES)],
		},
		fields=["name", "stock_entry_type", "custom_sea_freight_order"],
		order_by="creation desc",
		limit=1,
	)
	return _tagged(last[0]) if last else None


def shelving_block(bucket_id):
	"""Why the bucket may not go on a shelf: sea freight buckets are received and issued, never shelved."""
	so = sea_freight_order_of(bucket_id)
	if not so:
		return None
	return _("Bucket {0} is sea freight ({1}): it is received and issued, never shelved.").format(
		bucket_id, so
	)


def sea_freight_receipts(entries):
	"""Which of these receipt entries are of sea freight buckets (tagged, or receiving a tagged harvest)."""
	entries = [e for e in set(entries or ()) if e]
	if not entries or not frappe.db.has_column("Stock Entry", "custom_sea_freight_order"):
		return set()
	out = set(
		frappe.get_all(
			"Stock Entry",
			filters={"name": ["in", entries], "custom_sea_freight_order": ["is", "set"]},
			pluck="name",
		)
	)
	if frappe.db.has_column("Stock Entry", "custom_receiving_entry"):
		out |= set(
			frappe.get_all(
				"Stock Entry",
				filters={
					"custom_receiving_entry": ["in", entries],
					"docstatus": 1,
					"custom_sea_freight_order": ["is", "set"],
				},
				pluck="custom_receiving_entry",
			)
		)
	return out


def _has(field):
	return frappe.db.has_column("Sales Order", field)


_TAGGED_SQL = """
	SELECT se.custom_sea_freight_order AS sales_order, se.custom_sea_freight_item AS so_item,
	       se.custom_bucket_id AS bucket, sed.item_code, SUM(sed.qty) AS stems,
	       MAX(COALESCE(NULLIF(sed.t_warehouse, ''), se.to_warehouse)) AS warehouse,
	       MAX(se.custom_greenhouse) AS greenhouse, MAX(se.farm) AS farm,
	       {received} AS received_by_entry
	FROM `tabStock Entry` se
	JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
	WHERE se.docstatus = 1 AND se.stock_entry_type = 'Harvesting'
	  AND se.custom_sea_freight_order IN %(orders)s
	GROUP BY se.custom_sea_freight_order, se.custom_sea_freight_item, se.custom_bucket_id, sed.item_code
	ORDER BY se.custom_sea_freight_order, se.custom_bucket_id
"""
_TAGGED_WITH_RECEIVING = _TAGGED_SQL.replace(
	"{received}", "MAX(IF(IFNULL(se.custom_receiving_entry, '') != '', 1, 0))"
)
_TAGGED_WITHOUT_RECEIVING = _TAGGED_SQL.replace("{received}", "0")


def _tagged_buckets(sales_orders):
	"""Harvesting entries tagged to these orders, one row per bucket and line: {sales_order, so_item, bucket,
	item_code, stems, warehouse, greenhouse, received_by_entry}."""
	if not sales_orders or not frappe.db.has_column("Stock Entry", "custom_sea_freight_order"):
		return []
	query = (
		_TAGGED_WITH_RECEIVING
		if frappe.db.has_column("Stock Entry", "custom_receiving_entry")
		else _TAGGED_WITHOUT_RECEIVING
	)
	return frappe.db.sql(query, {"orders": tuple(sales_orders)}, as_dict=True)


def _pick_lists(orders):
	"""sales_order -> {names, packed_stems} of its submitted Order Pick Lists."""
	if not orders:
		return {}
	opls = frappe.get_all(
		"Order Pick List",
		filters={"sales_order": ["in", orders], "docstatus": 1},
		fields=["name", "sales_order"],
		order_by="creation asc",
	)
	from upande_packhouse.mobile.api import _packed_stems

	packed = _packed_stems([o.name for o in opls])
	out = {}
	for o in opls:
		row = out.setdefault(o.sales_order, {"names": [], "packed_stems": 0})
		row["names"].append(o.name)
		row["packed_stems"] += int(packed.get(o.name, 0))
	return out


def _hubs(sales_orders):
	"""{sales order: the sales farm its remote buckets go to}: the planned team's sales farm (order_hubs)."""
	from upande_packhouse.api.remote_transfer.transfer_scheduling import order_hubs

	return order_hubs(sales_orders) if sales_orders else {}


def _transfers(sales_orders):
	"""{(bucket, sales order): {name, status}}: each bucket's latest Sea Freight Transfer for its order."""
	if not sales_orders or not frappe.db.table_exists("Sea Freight Transfer"):
		return {}
	out = {}
	for t in frappe.get_all(
		"Sea Freight Transfer",
		filters={"sales_order": ["in", list(sales_orders)]},
		fields=["name", "bucket_id", "sales_order", "status"],
		order_by="creation asc",
	):
		out[(t.bucket_id, t.sales_order)] = t
	return out


def _bucket_receipt(bucket_id):
	"""The bucket's latest receipt at its farm, if it is of a sea freight harvest: {entry, farm, sales_order,
	so_item, items: [{item_code, qty, warehouse, stem_length}]}; else None."""
	from upande_packhouse.api.v2.cold_room import RECEIPT_TYPES

	last = frappe.get_all(
		"Stock Entry",
		filters={
			"custom_bucket_id": bucket_id,
			"docstatus": 1,
			"stock_entry_type": ["in", ("Harvesting", *RECEIPT_TYPES)],
		},
		fields=[
			"name",
			"stock_entry_type",
			"farm",
			"custom_stem_length",
			"custom_sea_freight_order",
			"creation",
		],
		order_by="creation desc",
		limit=1,
	)
	if not last or last[0].stock_entry_type == "Harvesting":
		return None
	r = last[0]
	tag = (
		frappe.db.get_value(
			"Stock Entry",
			{"custom_receiving_entry": r.name, "docstatus": 1, "custom_sea_freight_order": ["is", "set"]},
			["custom_sea_freight_order", "custom_sea_freight_item"],
			as_dict=True,
		)
		or frappe._dict()
	)
	so = r.custom_sea_freight_order or tag.custom_sea_freight_order
	if not so:
		return None
	so_item = (
		frappe.db.get_value("Stock Entry", r.name, "custom_sea_freight_item") or tag.custom_sea_freight_item
	)
	items = frappe.get_all(
		"Stock Entry Detail",
		filters={"parent": r.name},
		fields=["item_code", "qty", "t_warehouse", "custom_stem_length"],
		order_by="idx asc",
	)
	return frappe._dict(
		entry=r.name,
		farm=r.farm,
		sales_order=so,
		so_item=so_item,
		lines=[
			frappe._dict(
				item_code=i.item_code,
				qty=float(i.qty or 0),
				warehouse=i.t_warehouse,
				stem_length=i.custom_stem_length or r.custom_stem_length,
			)
			for i in items
		],
	)


def _open_transfer(bucket_id, receipt):
	return frappe.db.get_value(
		"Sea Freight Transfer",
		{"bucket_id": bucket_id, "receiving_entry": receipt},
		["name", "status", "from_farm", "to_farm"],
		as_dict=True,
	)


@frappe.whitelist(methods=["POST"])
def load(bucket_id: str, farm: str | None = None):
	"""Step 4: a sea freight bucket received at a remote farm is scanned onto the truck to its order's sales
	farm. Never shelved: the Sea Freight Transfer is what carries it to the hub."""
	bucket_id = (bucket_id or "").strip()
	if not bucket_id:
		frappe.throw(_("Scan a bucket."))
	frappe.db.sql("SELECT name FROM `tabBucket QR Code` WHERE name = %s FOR UPDATE", bucket_id)
	rc = _bucket_receipt(bucket_id)
	if not rc:
		if sea_freight_order_of(bucket_id):
			frappe.throw(_("Bucket {0} is not received yet. Receive it first.").format(bucket_id))
		frappe.throw(_("Bucket {0} is not on a sea freight order.").format(bucket_id))
	if farm and rc.farm and farm.lower() != rc.farm.lower():
		frappe.throw(_("Bucket {0} was received at {1}, not {2}.").format(bucket_id, rc.farm, farm))
	hub = _hubs([rc.sales_order]).get(rc.sales_order)
	if not hub:
		frappe.throw(_("No sales farm for {0}: set Remote Transfer Sales Farms.").format(rc.sales_order))
	if (rc.farm or "").lower() == hub.lower():
		frappe.throw(_("Bucket {0} is already at {1}: nothing to transfer.").format(bucket_id, hub))
	done = _open_transfer(bucket_id, rc.entry)
	if done:
		frappe.throw(_("Bucket {0} is already {1}.").format(bucket_id, done.status.lower()))
	doc = frappe.get_doc(
		{
			"doctype": "Sea Freight Transfer",
			"bucket_id": bucket_id,
			"status": "Loaded",
			"sales_order": rc.sales_order,
			"sales_order_item": rc.so_item,
			"variety": ", ".join(dict.fromkeys(i.item_code for i in rc.lines)),
			"stems": sum(i.qty for i in rc.lines),
			"from_farm": rc.farm,
			"to_farm": hub,
			"receiving_entry": rc.entry,
			"loaded_at": now_datetime(),
			"loaded_by": frappe.session.user,
		}
	).insert(ignore_permissions=True)
	return {"transfer": doc.name, "bucket": bucket_id, "sales_order": rc.sales_order, "to_farm": hub}


@frappe.whitelist(methods=["POST"])
def arrive(bucket_id: str, farm: str | None = None):
	"""Step 5: a sea freight bucket off the truck is scanned in at its sales farm. Its stems move from the remote
	farm's receiving cold store to the sales farm's (the Remote Transfers leg shelving posts for air orders);
	never shelved. A bucket received at the sales farm itself has nothing to move."""
	from upande_packhouse import stock_movement as sm

	bucket_id = (bucket_id or "").strip()
	if not bucket_id:
		frappe.throw(_("Scan a bucket."))
	frappe.db.sql("SELECT name FROM `tabBucket QR Code` WHERE name = %s FOR UPDATE", bucket_id)
	rc = _bucket_receipt(bucket_id)
	if not rc:
		if sea_freight_order_of(bucket_id):
			frappe.throw(_("Bucket {0} is not received at its farm yet.").format(bucket_id))
		frappe.throw(_("Bucket {0} is not on a sea freight order.").format(bucket_id))
	hub = _hubs([rc.sales_order]).get(rc.sales_order)
	if farm and hub and farm.lower() != hub.lower():
		frappe.throw(_("Bucket {0} goes to {1}, not {2}.").format(bucket_id, hub, farm))
	if not hub or (rc.farm or "").lower() == hub.lower():
		return {"bucket": bucket_id, "sales_order": rc.sales_order, "moved": False, "arrived": True}
	t = _open_transfer(bucket_id, rc.entry)
	if not t:
		frappe.throw(_("Bucket {0} was not loaded at {1}. Load it there first.").format(bucket_id, rc.farm))
	if t.status == "Arrived":
		return {"bucket": bucket_id, "sales_order": rc.sales_order, "moved": False, "arrived": True}
	bu = frappe.db.get_value("Stock Entry", rc.entry, "business_unit") or "Roses"
	posted = []
	for i in rc.lines:
		if not i.warehouse:
			continue
		here = sm.bucket_balance(bucket_id, i.item_code, i.warehouse, current_cycle=True)
		if here <= sm.QTY_TOLERANCE:
			continue
		posted += sm.post_arrival(
			bucket_id=bucket_id,
			item_code=i.item_code,
			qty=here,
			source_warehouse=i.warehouse,
			business_unit=bu,
			farm=hub,
			stem_length=i.stem_length,
		).get("posted", [])
	frappe.db.set_value(
		"Sea Freight Transfer",
		t.name,
		{
			"status": "Arrived",
			"arrived_at": now_datetime(),
			"arrived_by": frappe.session.user,
			"arrival_entries": ", ".join(p["entry"] for p in posted if p.get("entry")),
		},
	)
	return {"bucket": bucket_id, "sales_order": rc.sales_order, "moved": bool(posted), "arrived": True}


@frappe.whitelist(methods=["GET"])
def orders():
	"""Open sea freight orders, soonest delivery first: per line ordered / harvested / received stems, the buckets
	harvested for the order, whether harvesting is done and the order received, and its pick lists."""
	extra = [
		f
		for f in (
			"custom_sea_freight_harvested",
			"custom_sea_freight_received",
			"custom_order_name",
			"custom_allocation_sequence",
		)
		if _has(f)
	]
	sos = frappe.get_all(
		"Sales Order",
		filters={
			"docstatus": 1,
			"custom_mode_of_transport": SEA_FREIGHT,
			"status": ["not in", list(CLOSED)],
			"per_delivered": ["<", 100],
		},
		fields=["name", "customer", "customer_name", "delivery_date", "status", *extra],
		order_by="delivery_date asc, name asc",
		limit=200,
	)
	if not sos:
		return {"orders": []}
	# only what Allocation Planning sequenced and planned to a greenhouse is expected here
	planned = (
		set(
			frappe.db.sql_list(
				"""SELECT DISTINCT p.sales_order FROM `tabSea Freight Greenhouse Plan` p
				JOIN `tabSea Freight Greenhouse Plan Row` r ON r.parent = p.name AND r.stems > 0
				WHERE p.sales_order IN %(s)s""",
				{"s": tuple(s.name for s in sos)},
			)
		)
		if frappe.db.table_exists("Sea Freight Greenhouse Plan")
		else set()
	)
	sos = [s for s in sos if s.name in planned and int(s.get("custom_allocation_sequence") or 0) > 0]
	if not sos:
		return {"orders": []}
	# expected in the order they are harvested: Allocation Planning's sequence for each delivery day (the ones not
	# planned yet last); one may still arrive sooner and is received whenever it comes
	sos.sort(
		key=lambda o: (
			str(o.delivery_date or ""),
			int(o.get("custom_allocation_sequence") or 0) <= 0,
			int(o.get("custom_allocation_sequence") or 0),
			o.name,
		)
	)
	names = [s.name for s in sos]
	teams = {}
	for r in frappe.get_all(
		"Allocation Confirmation",
		filters={
			"sales_order": ["in", names],
			"status": ["in", ["Planned", "Reserved", "Partly Fulfilled", "Broken", "Fulfilled"]],
			"team": ["is", "set"],
		},
		fields=["sales_order", "team"],
		order_by="modified desc",
	):
		teams.setdefault(r.sales_order, r.team)
	lines = frappe.get_all(
		"Sales Order Item",
		filters={"parent": ["in", names]},
		fields=[
			"name",
			"parent",
			"idx",
			"item_code",
			"item_name",
			"custom_length",
			"stock_qty",
			"custom_total_stems",
		],
		order_by="parent asc, idx asc",
		limit=0,
	)
	buckets = _tagged_buckets(names)
	opls = _pick_lists(names)
	hubs = _hubs(names)
	transfers = _transfers(names)
	received_orders = {s.name for s in sos if s.get("custom_sea_freight_received")}

	harvested, received, by_bucket = {}, {}, {}
	for b in buckets:
		stems = int(b.stems or 0)
		harvested[b.so_item] = harvested.get(b.so_item, 0) + stems
		if b.sales_order in received_orders or b.received_by_entry:
			received[b.so_item] = received.get(b.so_item, 0) + stems
		hub = hubs.get(b.sales_order) or ""
		moved = transfers.get((b.bucket, b.sales_order)) or {}
		remote = bool(b.farm and hub and b.farm.lower() != hub.lower())
		by_bucket.setdefault(b.sales_order, []).append(
			{
				"bucket": b.bucket,
				"item_code": b.item_code,
				"sales_order_item": b.so_item,
				"stems": stems,
				"greenhouse": b.greenhouse or "",
				"farm": b.farm or "",
				"hub": hub,
				"remote": remote,
				"loaded": bool(moved),
				"arrived": moved.get("status") == "Arrived",
			}
		)

	by_order = {}
	for ln in lines:
		by_order.setdefault(ln.parent, []).append(
			{
				"name": ln.name,
				"item_code": ln.item_code,
				"item_name": ln.item_name or ln.item_code,
				"stem_length": ln.custom_length or "",
				"ordered_stems": int(ln.custom_total_stems or 0) or int(ln.stock_qty or 0),
				"harvested_stems": harvested.get(ln.name, 0),
				"received_stems": received.get(ln.name, 0),
			}
		)
	out = []
	for so in sos:
		items = by_order.get(so.name, [])
		opl = opls.get(so.name) or {"names": [], "packed_stems": 0}
		out.append(
			{
				"name": so.name,
				"order_name": so.get("custom_order_name") or "",
				"customer": so.customer_name or so.customer,
				"delivery_date": str(so.delivery_date or ""),
				"status": so.status,
				"sequence": int(so.get("custom_allocation_sequence") or 0),
				"team": teams.get(so.name, ""),
				"harvest_done": bool(so.get("custom_sea_freight_harvested")),
				"received": so.name in received_orders,
				"ordered_stems": sum(i["ordered_stems"] for i in items),
				"harvested_stems": sum(i["harvested_stems"] for i in items),
				"received_stems": sum(i["received_stems"] for i in items),
				"packed_stems": opl["packed_stems"],
				"pick_list": opl["names"][0] if opl["names"] else None,
				"pick_lists": opl["names"],
				"items": items,
				"buckets": by_bucket.get(so.name, []),
			}
		)
	return {"orders": out}


@frappe.whitelist(methods=["POST"])
def receive(sales_order: str, buckets: str | list | None = None):
	"""Take a harvested sea freight order into the packhouse from its scanned buckets.

	Every bucket harvested for the order must be scanned. Builds the order's pick lists from them (one per line,
	boxes split by packrate, as an allocation would), marks every row shelved and issued, and marks the order
	received."""
	if isinstance(buckets, str):
		buckets = frappe.parse_json(buckets)
	scanned = {str(b).strip() for b in (buckets or []) if str(b).strip()}
	so = frappe.get_doc("Sales Order", sales_order)
	if so.docstatus != 1 or so.get("custom_mode_of_transport") != SEA_FREIGHT:
		frappe.throw(_("{0} is not a submitted sea freight order.").format(sales_order))
	if not so.get("custom_sea_freight_harvested"):
		frappe.throw(_("{0} is not marked as harvested yet.").format(sales_order))
	if so.get("custom_sea_freight_received"):
		frappe.throw(_("{0} has already been received.").format(sales_order))

	expected = _tagged_buckets([sales_order])
	expected_ids = {b.bucket for b in expected}
	unknown = sorted(scanned - expected_ids)
	if unknown:
		frappe.throw(_("Not harvested for {0}: {1}").format(sales_order, ", ".join(unknown)))
	missing = sorted(expected_ids - scanned)
	if missing:
		frappe.throw(_("Still to scan: {0}").format(", ".join(missing)))
	# a remote farm's bucket is in only once it has arrived at the sales farm (step 5)
	hub = _hubs([sales_order]).get(sales_order) or ""
	moved = _transfers([sales_order])
	on_the_way = sorted(
		{
			b.bucket
			for b in expected
			if b.farm
			and hub
			and b.farm.lower() != hub.lower()
			and (moved.get((b.bucket, sales_order)) or {}).get("status") != "Arrived"
		}
	)
	if on_the_way:
		frappe.throw(_("Not arrived at {0} yet: {1}").format(hub, ", ".join(on_the_way)))

	lengths = {i.name: i.custom_length for i in so.items}
	allocations = [
		{
			"sales_order_item": b.so_item,
			"bucket_id": b.bucket,
			"qty": float(b.stems or 0),
			"warehouse": b.warehouse,
			"stem_length": lengths.get(b.so_item),
		}
		for b in expected
		if b.so_item
	]
	from upande_packhouse.server_scripts.create_straight_box_pick_list import (
		create_straight_box_pick_list_for_allocated_items,
	)

	before = set(frappe.get_all("Order Pick List", filters={"sales_order": sales_order}, pluck="name"))
	_allow_unshelved_buckets()
	frappe.flags.sea_freight_buckets = expected_ids
	try:
		create_straight_box_pick_list_for_allocated_items(so, allocations, submit=True)
	finally:
		frappe.flags.sea_freight_buckets = None
	created = [
		n
		for n in frappe.get_all("Order Pick List", filters={"sales_order": sales_order}, pluck="name")
		if n not in before
	]
	now, user = now_datetime(), frappe.session.user
	for name in created:
		opl = frappe.get_doc("Order Pick List", name)
		if opl.docstatus == 0:
			opl.flags.ignore_permissions = True
			# The allocation coverage check doesn't apply: these stems were never allocated from shelves, and
			# the order was checked fully harvested and every bucket scanned above.
			opl.flags.ignore_opl_submit_checks = True
			opl.submit()
		frappe.db.sql(
			"""UPDATE `tabPick List Item`
			SET shelved = 1, shelved_at = %(now)s, shelved_by = %(user)s,
			    issued = 1, issued_at = %(now)s, issued_by = %(user)s,
			    awaiting_transfer = 0, custom_ready_for_packing = 1
			WHERE parent = %(opl)s""",
			{"now": now, "user": user, "opl": name},
		)
	frappe.db.set_value(
		"Sales Order",
		sales_order,
		{
			"custom_sea_freight_received": 1,
			"custom_sea_freight_received_on": now,
			"custom_sea_freight_received_by": user,
		},
	)
	return {"sales_order": sales_order, "pick_lists": created}


@frappe.whitelist(methods=["GET"])
def marks():
	"""The open sea freight orders and their submitted pick lists: the Sea Freight banner on the packhouse app's
	screens after packing (box labels, loading, dispatch)."""
	rows = frappe.db.sql(
		"""SELECT so.name AS so, opl.name AS opl FROM `tabSales Order` so
		LEFT JOIN `tabOrder Pick List` opl ON opl.sales_order = so.name AND opl.docstatus = 1
		WHERE so.docstatus = 1 AND so.custom_mode_of_transport = %s
		  AND so.status NOT IN ('Completed', 'Closed', 'Cancelled')""",
		(SEA_FREIGHT,),
		as_dict=True,
	)
	return {
		"sales_orders": sorted({r.so for r in rows}),
		"pick_lists": sorted({r.opl for r in rows if r.opl}),
	}


@frappe.whitelist(methods=["GET"])
def pick_lists():
	"""Names of the submitted pick lists of sea freight orders that are still open."""
	return frappe.db.sql_list(
		"""SELECT opl.name FROM `tabOrder Pick List` opl
		JOIN `tabSales Order` so ON so.name = opl.sales_order
		WHERE opl.docstatus = 1 AND so.custom_mode_of_transport = %s
		  AND so.status NOT IN ('Completed', 'Closed', 'Cancelled')""",
		(SEA_FREIGHT,),
	)
