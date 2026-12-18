# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Quality B orders: local (webstore) orders packed from Grade B flowers.

Any Sales Order of order type "Shopping Cart" is a Quality B order. It is never planned or allocated on Sales
Allocation: when it is submitted, its pick lists are made here, from Grade B buckets only -- buckets whose stems
an approved Discard Request moved to their farm's "<Farm> Grade B" warehouse, still on a shelf, not discarded and
not held by another order -- oldest Grade B first, by variety. The release is the export one
(_allocate_stock_with_buckets_impl), with each bucket's stock taken from its Grade B warehouse; its pick lists are
marked Quality B so packing knows they are not export.

The pick lists go to the teams in Production Settings > Quality B Packing Teams of the order's sales farm: a new
order goes to the one with the fewest Quality B stems already waiting for that delivery day.
"""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_days, cint, date_diff, flt, getdate, nowdate

ORDER_TYPE = "Shopping Cart"


#: The delivery point every Quality B order goes to: local sales, not an export agent.
DELIVERY_POINT = "Quality B Local Sales"


def is_quality_b(doc):
	return (doc.get("order_type") or "") == ORDER_TYPE


def before_validate(doc, method=None):
	"""Sales Order before_validate: a Quality B order goes to the Quality B delivery point, and is named for its
	customer when it has no order name, so its pick lists say whose local order they are."""
	if not is_quality_b(doc):
		return
	_set_accounting(doc)
	if doc.meta.has_field("custom_delivery_point"):
		if not frappe.db.exists("Delivery Point", DELIVERY_POINT):
			frappe.get_doc(
				{"doctype": "Delivery Point", "description": "Quality B (webstore) local sales"}
			).insert(ignore_permissions=True, set_name=DELIVERY_POINT)
		doc.custom_delivery_point = DELIVERY_POINT
	if doc.meta.has_field("custom_order_name") and not doc.get("custom_order_name"):
		doc.custom_order_name = "QB {0}".format(doc.customer_name or doc.customer or "")
	# sold in the stems the customer ordered, never rounded to bunches: each line in the item's stock unit (stems),
	# priced per stem -- a line changed on the desk to a bunch unit goes back to its stems
	for line in doc.items:
		if not line.item_code:
			continue
		stock_uom = line.get("stock_uom") or frappe.db.get_value("Item", line.item_code, "stock_uom")
		old_factor = flt(line.conversion_factor) or 1
		if line.get("uom") and line.uom != stock_uom:
			stems = flt(line.get("stock_qty")) or flt(line.qty) * old_factor
		else:
			old_factor = 1
			stems = flt(line.qty)
		for field in ("rate", "price_list_rate"):
			if flt(line.get(field)):
				setattr(line, field, flt(line.get(field)) / old_factor)
		line.stock_uom = stock_uom
		line.uom = stock_uom
		line.conversion_factor = 1
		line.qty = stems
		line.stock_qty = stems
		# what allocation may take for the line: the stems ordered
		line.custom_ordered_quantity = stems
	_set_price(doc)
	# not boxed for export: a line with no packrate is one pack holding all its stems
	for line in doc.items:
		if line.get("custom_mixed_box"):
			continue
		stems = cint(flt(line.stock_qty) or flt(line.qty) * flt(line.conversion_factor or 1))
		if stems <= 0:
			continue
		if not frappe.db.exists("Packrate", str(stems)):
			frappe.get_doc({"doctype": "Packrate", "stems_per_box": stems}).insert(
				ignore_permissions=True, set_name=str(stems)
			)
		line.custom_packrate = str(stems)
		line.custom_number_of_boxes = 1


#: Grade B flowers are Roses stock: every Quality B order is booked to the Roses business unit.
BUSINESS_UNIT = "Roses"


#: What a Quality B stem sells for, in the price list's currency (KES), when Production Settings sets none.
DEFAULT_STEM_PRICE = 2
DEFAULT_PRICE_LIST = "Standard Selling"


def stem_price():
	"""Production Settings > Quality B Price per Stem: every Quality B stem sells at it (local market)."""
	return flt(frappe.get_cached_doc("Production Settings").get("quality_b_stem_price")) or DEFAULT_STEM_PRICE


def price_list():
	"""Production Settings > Quality B Price List (a KES list): every webstore customer buys on it."""
	# asked once per product on a storefront page: kept for the request
	cached = getattr(frappe.local, "quality_b_price_list", False)
	if cached is not False:
		return cached
	name = frappe.get_cached_doc("Production Settings").get("quality_b_price_list") or DEFAULT_PRICE_LIST
	frappe.local.quality_b_price_list = name if frappe.db.exists("Price List", name) else None
	return frappe.local.quality_b_price_list


def webstore_price_list(user=None):
	"""upande_webstore's `webstore_price_list` hook: every customer buys Quality B on the same KES list."""
	return price_list()


def webstore_item_price(item_code, qty=None, length=None):
	"""upande_webstore's `webstore_item_price` hook: a stem's price, the same for every variety."""
	return stem_price()


def _set_price(doc):
	"""Every line at the Quality B price per stem, in its bunch (a bunch of 10 is 10 stems' price), on the Quality
	B price list in its currency (KES)."""
	name = price_list()
	if name and doc.meta.has_field("selling_price_list"):
		doc.selling_price_list = name
		currency = frappe.db.get_value("Price List", name, "currency")
		if currency:
			doc.currency = doc.price_list_currency = currency
			if currency == frappe.get_cached_value("Company", doc.company, "default_currency"):
				doc.conversion_rate = doc.plc_conversion_rate = 1
	doc.ignore_pricing_rule = 1
	price = stem_price()
	for line in doc.items:
		if not line.item_code:
			continue
		rate = price * (flt(line.conversion_factor) or 1)
		line.price_list_rate = line.rate = rate
		line.discount_percentage = line.discount_amount = 0
		line.margin_rate_or_amount = 0


def _set_accounting(doc):
	"""Business unit Roses, the sales farm that packs it as its farm, and a cost center on every line -- on the
	header and each line -- so the sale is booked to the right company, farm and cost center."""
	farm = (
		frappe.get_cached_doc("Production Settings").get("quality_b_sales_farm")
		or doc.get(PROCESSING_FIELD)
		or doc.get("farm")
		or doc.get("custom_farm")
	)
	if not farm:
		try:
			farm = next(iter(quality_b_sales_farms()), None)
		except Exception:
			farm = None
	header = {"business_unit": BUSINESS_UNIT, "custom_business_unit": BUSINESS_UNIT}
	if farm:
		header.update(farm=farm, custom_farm=farm)
	for field, value in header.items():
		if doc.meta.has_field(field):
			doc.set(field, value)
	line_meta = frappe.get_meta("Sales Order Item")
	# a line whose item has no selling cost center (fillers) takes the one the order's other lines are sold from
	centers = [line.cost_center for line in doc.items if line.get("cost_center")]
	center = max(set(centers), key=centers.count) if centers else doc.get("cost_center")
	if doc.meta.has_field("cost_center") and not doc.get("cost_center") and center:
		doc.cost_center = center
	for line in doc.items:
		if line_meta.has_field("business_unit"):
			line.business_unit = BUSINESS_UNIT
		if farm and line_meta.has_field("farm") and not line.get("farm"):
			line.farm = farm
		if center and not line.get("cost_center"):
			line.cost_center = center


def _bunch_uom(item_code, stock_uom):
	"""(uom, stems per bunch) a Quality B line is sold in: the item's Sales UOM when it is a bunch, else its
	first bunch conversion, else the bunch its export orders use most, else Bunch (10)."""
	rows = frappe.get_all(
		"UOM Conversion Detail",
		filters={"parenttype": "Item", "parent": item_code},
		fields=["uom", "conversion_factor"],
		order_by="idx",
	)
	bunches = {r.uom: flt(r.conversion_factor) for r in rows if _named_bunch(r.uom, r.conversion_factor)}
	sales_uom = frappe.db.get_value("Item", item_code, "sales_uom")
	if sales_uom in bunches:
		return sales_uom, bunches[sales_uom]
	# the bunch the item is sold in, even with no conversion row on the Item: packing grades it at that size
	size = _bunch_size(sales_uom)
	if size > 1:
		return sales_uom, size
	if bunches:
		uom = next(iter(bunches))
		return uom, bunches[uom]
	# most varieties carry no bunch on the Item, yet sell as one: the bunch its orders use
	used = frappe.db.sql(
		"""SELECT uom, conversion_factor FROM `tabSales Order Item`
		WHERE item_code = %s AND docstatus = 1 AND uom LIKE '%%unch%%' AND conversion_factor > 1
		GROUP BY uom, conversion_factor ORDER BY COUNT(*) DESC""",
		item_code,
	)
	for uom, factor in used:
		if _named_bunch(uom, factor):
			return uom, flt(factor)
	if frappe.db.exists("UOM", "Bunch (10)"):
		return "Bunch (10)", 10
	return stock_uom, 1


def stems_per_bunch(item_code):
	"""The webstore's `webstore_stems_per_bunch` hook: a Quality B buyer orders stems, any number of them -- the
	order is put in bunches for packing when it is saved (before_validate)."""
	return 1


def _bunch_size(uom):
	"""Stems in a bunch unit by its name -- "Bunch (10)" is 10; 0 when `uom` is not a bunch."""
	import re

	m = re.search(r"\((\d+)\)", uom or "")
	return cint(m.group(1)) if m and "bunch" in (uom or "").lower() else 0


def _named_bunch(uom, factor):
	"""A bunch unit whose stems match its name -- "Bunch (10)" at 10: packing reads the bunch size off the
	name, so a "Bunch (10)" set to 9 stems would never box evenly."""
	return flt(factor) > 1 and _bunch_size(uom) == flt(factor)


def on_submit(doc, method=None):
	"""Sales Order on_submit: a Quality B order gets its sales farm, then its pick lists from Grade B buckets."""
	if not is_quality_b(doc):
		return
	choose_sales_farm(doc)
	make_pick_lists(doc)
	# the webstore sells from shelf_stock: what this order took is gone
	forget_shelf_stock()


#: The location whose sales farms pack Quality B orders (Kapkolia and the farms trucking to it). Karen is left out
#: for now.
QUALITY_B_LOCATION = "Ravine"
PROCESSING_FIELD = "custom_processing_sales_farm"


def quality_b_sales_farms():
	"""The Ravine sales farms that can pack a Quality B order -- those with a Quality B packing team -- in the
	Remote Transfer Sales Farms order."""
	from upande_packhouse.api.remote_transfer.transfer_scheduling import sales_farms
	from upande_packhouse.api.v2.allocation_teams import team_sales_farms
	from upande_packhouse.mobile.api import _loading_location

	ps = frappe.get_cached_doc("Production Settings")
	home = team_sales_farms()
	with_team = {home.get(r.team) for r in ps.get("quality_b_packing_teams") or [] if r.team}
	return [f for f in sales_farms() if f in with_team and _loading_location(f)[0] == QUALITY_B_LOCATION]


def quality_b_teams():
	"""The Quality B packing teams (Production Settings > Quality B Packing Teams): they pack Quality B orders
	only, never export ones."""
	return {
		r.team
		for r in frappe.get_cached_doc("Production Settings").get("quality_b_packing_teams") or []
		if r.team
	}


def webstore_submits_orders():
	"""upande_webstore's `webstore_submits_orders` hook: Production Settings > Submit Webstore Orders When Placed --
	the basket then offers only the order, as one that is submitted."""
	return bool(cint(frappe.get_cached_doc("Production Settings").get("quality_b_auto_submit")))


def after_insert(doc, method=None):
	"""Sales Order after_insert: a Quality B order placed on the webstore is submitted -- its Grade B buckets
	allocated, its pick lists made -- when Production Settings > Submit Webstore Orders When Placed is ticked.
	In the background, once the order is saved, so checkout does not wait on the allocation."""
	if doc.docstatus != 0 or not is_quality_b(doc):
		return
	if not cint(frappe.get_cached_doc("Production Settings").get("quality_b_auto_submit")):
		return
	if frappe.flags.webstore_submits_inline:
		# webstore checkout submits it itself (webstore_submit_order) and shows the buyer why if it cannot
		return
	try:
		frappe.enqueue(
			"upande_packhouse.quality_b.submit_placed_order",
			queue="long",
			enqueue_after_commit=True,
			sales_order=doc.name,
		)
	except Exception:
		# checkout never fails for it: the order stays a draft for the sales team
		frappe.log_error(f"Quality B order {doc.name} not queued for submit", frappe.get_traceback())


def open_order_for(customer, delivery_date, company=None):
	"""The Quality B order `customer` already has for `delivery_date` that can still take more: not cancelled,
	closed or delivered. Its newest, when there are several."""
	filters = {
		"customer": customer,
		"delivery_date": delivery_date,
		"order_type": ORDER_TYPE,
		"docstatus": ("<", 2),
		"status": ("not in", ("Closed", "Completed", "On Hold")),
		"per_delivered": ("<", 0.001),
	}
	if company:
		filters["company"] = company
	return frappe.db.get_value("Sales Order", filters, "name", order_by="creation desc")


def _same_line(line, row):
	"""The order's line `row` adds to: the same variety (at the same stem length, when the row names one)."""
	if line.item_code != row.get("item_code"):
		return False
	length = row.get("custom_length")
	return not length or not line.get("custom_length") or line.custom_length == length


def _bunches(stems, factor):
	return -(-cint(stems) // max(1, cint(factor)))


def merge_into_open_order(fields):
	"""upande_webstore's `webstore_merge_order` hook: a Quality B order for a customer and delivery date that
	already has one is added to it -- a variety it has already gets more stems, a new one a new line -- instead
	of becoming a second order. Returns the order, or None for a new one."""
	if (fields.get("order_type") or "") != ORDER_TYPE or not fields.get("customer"):
		return None
	assert_fresh_for(fields.get("items") or [], fields.get("delivery_date"))
	name = open_order_for(fields["customer"], fields.get("delivery_date"), fields.get("company"))
	if not name:
		return None
	doc = frappe.get_doc("Sales Order", name)
	rows = [r for r in fields.get("items") or [] if r.get("item_code") and flt(r.get("qty")) > 0]
	if not rows:
		return doc
	if doc.docstatus == 0:
		_merge_draft(doc, rows)
	else:
		_merge_submitted(doc, rows)
	doc = frappe.get_doc("Sales Order", name)
	doc.add_comment(
		"Info",
		_("Webstore order added: {0}").format(
			", ".join("{0} {1} stems".format(r["item_code"], cint(r["qty"])) for r in rows)
		),
	)
	return doc


def _merge_draft(doc, rows):
	for row in rows:
		line = next((x for x in doc.items if _same_line(x, row)), None)
		if not line:
			doc.append("items", dict(row, delivery_date=doc.delivery_date))
			continue
		factor = flt(line.conversion_factor) or 1
		line.qty = flt(line.qty) + _bunches(row["qty"], factor)
		line.stock_qty = flt(line.qty) * factor
		line.custom_ordered_quantity = line.stock_qty
	doc.flags.ignore_permissions = True
	doc.flags.ignore_mandatory = True
	doc.save()


def _merge_submitted(doc, rows):
	"""A submitted order takes the stems through Update Items, then gets pick lists for what it added."""
	# the path every ERPNext 16 has (newer ones re-export it from erpnext.accounts.services)
	from erpnext.controllers.accounts_controller import update_child_qty_rate

	trans, new = [], []
	added = defaultdict(float)
	for row in rows:
		line = next((x for x in doc.items if _same_line(x, row)), None)
		if line:
			added[line.name] += _bunches(row["qty"], flt(line.conversion_factor) or 1)
		else:
			new.append(row)
	for line in doc.items:
		trans.append(
			{
				"docname": line.name,
				"item_code": line.item_code,
				"qty": flt(line.qty) + added.get(line.name, 0),
				# every line at the Quality B price per stem, in its bunch
				"rate": stem_price() * (flt(line.conversion_factor) or 1),
				"uom": line.uom,
				"conversion_factor": flt(line.conversion_factor) or 1,
				"delivery_date": str(line.delivery_date or doc.delivery_date),
			}
		)
	new_rows = []
	for row in new:
		uom = frappe.db.get_value("Item", row["item_code"], "stock_uom")
		factor = 1
		new_rows.append((row, factor))
		trans.append(
			{
				"item_code": row["item_code"],
				"qty": _bunches(row["qty"], factor),
				"rate": stem_price(),
				"uom": uom,
				"conversion_factor": flt(factor),
				"delivery_date": str(doc.delivery_date),
				# newer ERPNext 16 takes a new line's warehouse from here; older ones from Set Source Warehouse below
				**({"warehouse": row["warehouse"]} if row.get("warehouse") else {}),
			}
		)
	before = {x.name for x in doc.items}
	# Update Items takes a new line's warehouse from the order's Set Source Warehouse or the item's default, never
	# from the line sent: a Quality B variety has neither, so the order gets its Grade B warehouse while it runs
	held = None
	if new_rows and not doc.get("set_warehouse"):
		held = next((r.get("warehouse") for r, _f in new_rows if r.get("warehouse")), None) or next(
			(x.warehouse for x in doc.items if x.get("warehouse")), None
		)
	if held:
		frappe.db.set_value("Sales Order", doc.name, "set_warehouse", held, update_modified=False)
	try:
		update_child_qty_rate("Sales Order", frappe.as_json(trans), doc.name)
	finally:
		if held:
			frappe.db.set_value("Sales Order", doc.name, "set_warehouse", None, update_modified=False)
	doc = frappe.get_doc("Sales Order", doc.name)
	# what Update Items does not carry over from the webstore line: its Grade B warehouse, spec and length
	keep = ("warehouse", "custom_line", "custom_length", "custom_box_type")
	for line, (row, factor) in zip([x for x in doc.items if x.name not in before], new_rows, strict=False):
		values = {k: row[k] for k in keep if row.get(k) and line.meta.has_field(k)}
		stems = flt(line.qty) * flt(factor)
		values["custom_ordered_quantity"] = stems
		if not frappe.db.exists("Packrate", str(cint(stems))):
			frappe.get_doc({"doctype": "Packrate", "stems_per_box": cint(stems)}).insert(
				ignore_permissions=True, set_name=str(cint(stems))
			)
		values.update(custom_packrate=str(cint(stems)), custom_number_of_boxes=1)
		values.update(business_unit=BUSINESS_UNIT, farm=doc.get("farm"))
		frappe.db.set_value(
			"Sales Order Item", line.name, {k: v for k, v in values.items() if line.meta.has_field(k) and v}
		)
	for name in added:
		stems = frappe.db.get_value("Sales Order Item", name, "stock_qty")
		frappe.db.set_value("Sales Order Item", name, "custom_ordered_quantity", stems)
	doc = frappe.get_doc("Sales Order", doc.name)
	_store_stem_totals(doc)
	try:
		make_pick_lists(doc, top_up=True)
	except Exception:
		# the stems are on the order: the sales team allocates what Grade B could not cover
		frappe.log_error(f"Quality B order {doc.name}: added stems not allocated", frappe.get_traceback())


def webstore_submit_order(sales_order):
	"""upande_webstore's `webstore_submit_order` hook: submit a just-placed Quality B order in the checkout request.
	Returns None once submitted, else why not: the order stays a draft for the sales team and the buyer is told."""
	doc = frappe.get_doc("Sales Order", sales_order)
	if doc.docstatus != 0 or not is_quality_b(doc):
		return None
	frappe.db.savepoint("webstore_submit")
	try:
		doc.flags.ignore_permissions = True
		doc.submit()
		return None
	except Exception as e:
		frappe.db.rollback(save_point="webstore_submit")
		frappe.log_error(f"Quality B order {sales_order} not submitted", frappe.get_traceback())
		frappe.clear_messages()
		return frappe.utils.strip_html(str(e)) or _("The order could not be submitted.")


def _store_stem_totals(doc):
	"""Update Items saves the order without our before_validate: its stem totals are written here."""
	from upande_packhouse.sales_order_engine import _set_order_summary

	doc.custom_ordered_stems = 0 if doc.meta.has_field("custom_ordered_stems") else None
	_set_order_summary(doc)
	for line in doc.items:
		if line.meta.has_field("custom_total_stems"):
			line.db_set("custom_total_stems", line.custom_total_stems, update_modified=False)
	for f in ("custom_total_stems", "custom_total_boxes", "custom_ordered_stems"):
		if doc.meta.has_field(f):
			doc.db_set(f, doc.get(f), update_modified=False)


def submit_placed_order(sales_order):
	"""Submit a webstore Quality B order; one that can't be submitted stays a draft for the sales team."""
	doc = frappe.get_doc("Sales Order", sales_order)
	if doc.docstatus != 0:
		return
	try:
		# the webstore placed it as a system action: its buyer has no right to submit
		doc.flags.ignore_permissions = True
		doc.submit()
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- background job
	except Exception:
		frappe.db.rollback()
		frappe.log_error(f"Quality B order {sales_order} not submitted", frappe.get_traceback())


def choose_sales_farm(doc):
	"""The sales farm that packs `doc`: the one the sales team set (when it can pack Quality B), else the Ravine
	sales farm whose own Grade B covers most of the order's stems -- fewest buckets to truck in -- the first
	one on a tie. Kept on the order's processing sales farm, which every hub lookup (teams, trips, the app's
	station lists) reads first."""
	if not frappe.db.has_column("Sales Order", PROCESSING_FIELD):
		return None
	# Production Settings > Quality B Sales Farm: every Quality B order is packed there, its buckets from other
	# farms trucked in
	fixed = frappe.get_cached_doc("Production Settings").get("quality_b_sales_farm")
	if fixed:
		if doc.get(PROCESSING_FIELD) != fixed:
			doc.db_set(PROCESSING_FIELD, fixed, update_modified=False)
		return fixed
	farms = quality_b_sales_farms()
	current = doc.get(PROCESSING_FIELD)
	if current in farms or not farms:
		return current
	needs = defaultdict(float)
	for line in doc.items:
		if line.item_code:
			needs[line.item_code] += flt(line.stock_qty) or flt(line.qty) * flt(line.conversion_factor or 1)

	def covered(farm):
		return sum(
			min(need, sum(b["free"] for b in grade_b_buckets(item, [farm]))) for item, need in needs.items()
		)

	chosen = max(farms, key=lambda f: (covered(f), -farms.index(f)))
	doc.db_set(PROCESSING_FIELD, chosen, update_modified=False)
	return chosen


def _sales_farm(doc):
	from upande_packhouse.api.remote_transfer.transfer_scheduling import order_hub, transfer_hub

	return order_hub(doc.name) or transfer_hub(required=False)


def grade_b_buckets(item_code, farms):
	"""[{bucket_id, farm, shelf, stem_length, warehouse, free, moved_on}] for `item_code` at `farms`: buckets in
	Grade B (on an approved Discard Request, moved, not discarded) and still on a shelf there, with the stems no
	other order holds -- oldest Grade B first."""
	return _grade_b_free(farms, item_code)


def _grade_b_free(farms, item_code=None):
	"""grade_b_buckets for one variety, or for every variety (each row carries its `variety`) when `item_code` is
	None."""
	params = {"farms": tuple(farms) or ("",)}
	item_cond = ""
	if item_code:
		item_cond = "AND drb.variety = %(item)s"
		params["item"] = item_code
	# a bucket's stems of a length on a farm's shelves are summed: it can have more than one Shelf Item row
	# nosemgrep: frappe-sql-format-injection -- item_cond is a fixed SQL fragment; every value is bound
	rows = frappe.db.sql(
		f"""SELECT drb.bucket_id, drb.variety, drb.grade_b_warehouse AS warehouse, drb.grade_b_qty,
		          drb.grade_b_moved_on AS moved_on, si.parent AS shelf, si.farm, si.stem_length, si.stem_qty
		FROM `tabDiscard Request Bucket` drb
		JOIN `tabDiscard Request` dr ON dr.name = drb.parent AND dr.docstatus = 1
		JOIN (
			SELECT si.bucket_id, si.variety, si.stem_length, sh.farm, MIN(si.parent) AS parent,
			       SUM(si.stem_qty) AS stem_qty
			FROM `tabShelf Item` si JOIN `tabShelf` sh ON sh.name = si.parent
			WHERE sh.farm IN %(farms)s
			GROUP BY si.bucket_id, si.variety, si.stem_length, sh.farm
		) si ON si.bucket_id = drb.bucket_id AND si.variety = drb.variety
		WHERE drb.parenttype = 'Discard Request' AND IFNULL(drb.grade_b_entry, '') != ''
		  AND IFNULL(drb.discarded, 0) = 0 {item_cond}
		ORDER BY drb.grade_b_moved_on ASC, drb.bucket_id, si.farm""",
		params,
		as_dict=True,
	)
	from upande_packhouse.availability import missing_bucket_ids

	missing = {str(b).upper() for b in missing_bucket_ids()}
	rows = [r for r in rows if str(r.bucket_id).upper() not in missing]
	if not rows:
		return []
	held = defaultdict(float)
	for bucket_id, item, length, qty in frappe.db.sql(
		"""SELECT bas.bucket_id, bas.item_code, IFNULL(bas.stem_length, ''), SUM(ba.quantity_allocated)
		FROM `tabBucket Allocations` ba
		JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
		WHERE bas.bucket_id IN %(buckets)s AND IFNULL(ba.cancelled, 0) = 0 AND IFNULL(ba.issued, 0) = 0
		GROUP BY bas.bucket_id, bas.item_code, IFNULL(bas.stem_length, '')""",
		{"buckets": tuple({r.bucket_id for r in rows})},
	):
		held[(str(bucket_id).upper(), item, length)] += flt(qty)
	out, seen = [], set()
	for r in rows:
		key = (str(r.bucket_id).upper(), r.variety, r.stem_length or "")
		if key in seen:
			continue
		seen.add(key)
		free = min(flt(r.grade_b_qty) or flt(r.stem_qty), flt(r.stem_qty)) - held[key]
		if free > 0:
			out.append({**r, "free": free})
	return out


def aged_stock(farms=None, delivery_date=None):
	"""The shelf stock a Quality B order may take, per shelf bucket row (core.stock.bucket_rows) with `qb_free`.
	A bucket reported missing gives nothing; a bucket on a discard request (moved to Grade B, or queued for discard) gives its stems no order holds; any
	other bucket gives its free stems once it has reached its variety's discard age (Production Settings) --
	today, whatever the delivery date: an order placed a week ahead must not count fresh export stock as aged
	(`delivery_date` is kept for the callers)."""
	from upande_quality.upande_quality.doctype.production_settings.production_settings import (
		discard_age_resolver,
	)

	from upande_packhouse.api.v2.core import stock
	from upande_packhouse.availability import missing_bucket_ids

	age_for = discard_age_resolver()
	missing = {str(b).upper() for b in missing_bucket_ids()}
	out = []
	for r in stock.bucket_rows(farms=farms):
		if str(r.bucket_id).upper() in missing:
			continue
		if r.in_discard_request:
			stems = flt(r.stems) - flt(r.allocated_in_held)
		elif cint(r.age_days) >= flt(age_for(r.variety)):
			stems = flt(r.free)
		else:
			continue
		if stems > 0:
			r.qb_free = stems
			out.append(r)
	return out


def quality_b_buckets(item_code, farms, aged):
	"""A line's buckets: Grade B ones (grade_b_buckets, from their Grade B warehouse) and the other buckets of
	`aged` (aged_stock) of the variety, from where they stand."""
	gb = grade_b_buckets(item_code, farms)
	seen = {(str(b["bucket_id"]).upper(), b["stem_length"] or "") for b in gb}
	out = list(gb)
	for r in aged:
		key = (str(r.bucket_id).upper(), r.stem_length or "")
		if r.variety != item_code or r.shelf_farm not in farms or key in seen:
			continue
		seen.add(key)
		out.append(
			{
				"bucket_id": r.bucket_id,
				"farm": r.shelf_farm,
				"shelf": r.shelf,
				"stem_length": r.stem_length,
				"warehouse": None,
				"free": r.qb_free,
				"moved_on": r.age_anchor,
			}
		)
	return out


def quality_b_stock_farms():
	"""The farms a Quality B order may take stems from: each Quality B sales farm (Production Settings > Quality B
	Sales Farm when set) and the farms of its location, as make_pick_lists takes them."""
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

	by_location = sa._get_production_config().get("farms_by_location") or {}
	fixed = frappe.get_cached_doc("Production Settings").get("quality_b_sales_farm")
	farms = []
	for hub in [fixed] if fixed else quality_b_sales_farms():
		for farm in [hub, *(by_location.get(hub) or [])]:
			if farm and farm not in farms:
				farms.append(farm)
	return farms


SHELF_STOCK_KEY = "upande_packhouse:quality_b_shelf_stock"


def shelf_stock(delivery_date=None):
	"""{variety: stems} a Quality B order delivered on `delivery_date` (blank: today) can take: the free stems of
	the buckets quality_b_buckets offers that are still within their discard age + Grade B Discard Age on that
	day -- a bucket is on the shelf only that long before it is discarded."""
	days = max(0, date_diff(getdate(delivery_date), getdate(nowdate()))) if delivery_date else 0
	stock = defaultdict(float)
	for variety, lives in shelf_life_stock().items():
		for left, stems in lives:
			if left >= days:
				stock[variety] += stems
	return dict(stock)


def forget_shelf_stock(doc=None, method=None):
	"""The webstore's stock is read afresh: an order, a hold, a shelf or a discard changed it. Cleared now and again
	once the change is committed, so a storefront page read in between cannot keep the old figure for a minute."""
	frappe.local.quality_b_shelf_stock = None
	frappe.cache.delete_value(SHELF_STOCK_KEY)
	frappe.db.after_commit.add(_drop_shelf_stock_cache)


def _drop_shelf_stock_cache():
	frappe.local.quality_b_shelf_stock = None
	frappe.cache.delete_value(SHELF_STOCK_KEY)


def shelf_life_stock():
	"""{variety: [[days left on the shelf, stems], ...]}, kept a minute, since every storefront page asks for it."""
	if getattr(frappe.local, "quality_b_shelf_stock", None) is not None:
		return frappe.local.quality_b_shelf_stock
	stock = frappe.cache.get_value(SHELF_STOCK_KEY)
	if stock is None:
		stock = _read_shelf_stock()
		frappe.cache.set_value(SHELF_STOCK_KEY, stock, expires_in_sec=60)
	frappe.local.quality_b_shelf_stock = stock
	return stock


def last_fresh_date():
	"""The last delivery date any Quality B stock is still on the shelf for, or None when there is none."""
	left = [days for lives in shelf_life_stock().values() for days, stems in lives if stems > 0 and days >= 0]
	return add_days(nowdate(), max(left)) if left else None


def webstore_last_delivery_date():
	"""upande_webstore's `webstore_last_delivery_date` hook: the delivery date picker stops at the last day any
	stock is still fresh."""
	return last_fresh_date()


def assert_fresh_for(rows, delivery_date):
	"""A webstore order can only take stems still on the shelf on its delivery date."""
	stock = shelf_stock(delivery_date)
	short = []
	for row in rows:
		item, want = row.get("item_code"), flt(row.get("qty")) * flt(row.get("conversion_factor") or 1)
		have = flt(stock.get(item))
		if item and want > have:
			short.append(_("{0}: {1} stems available").format(item, cint(have)))
	if short:
		frappe.throw(
			_("Not enough fresh stock for delivery on {0}.").format(frappe.format(delivery_date, "Date"))
			+ "<br>"
			+ "<br>".join(short),
			title=_("Choose an earlier delivery date"),
		)


def _read_shelf_stock():
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

	farms = quality_b_stock_farms()
	if not farms:
		return {}
	try:
		from upande_quality.grade_b import grade_b_days
		from upande_quality.upande_quality.doctype.production_settings.production_settings import (
			discard_age_resolver,
		)
	except ImportError:
		return {}

	from upande_packhouse.api.v2.core import stock as core_stock

	# a bucket is sold until it is older than its discard age + Grade B Discard Age, then it is discarded
	age_for, extra = discard_age_resolver(), grade_b_days()
	ages = {str(r.bucket_id).upper(): cint(r.age_days) for r in core_stock.bucket_rows(farms=farms)}
	free = {}  # (bucket, variety, length) -> stems
	for b in _grade_b_free(farms):
		free[(b["bucket_id"], b["variety"], b["stem_length"] or "")] = flt(b["free"])
	seen = {(str(k[0]).upper(), k[1], k[2]) for k in free}
	for r in aged_stock(farms):
		key = (str(r.bucket_id).upper(), r.variety, r.stem_length or "")
		if r.shelf_farm in farms and key not in seen:
			seen.add(key)
			free[(r.bucket_id, r.variety, r.stem_length or "")] = flt(r.qb_free)
	# stems a Pending Allocation holds are no order's to take, as make_pick_lists leaves them
	pending = sa.pending_holds(list({k[0] for k in free}))
	lives = defaultdict(lambda: defaultdict(float))
	for key, stems in free.items():
		stems -= sum(q for _so, q in pending.get(key, []))
		age = ages.get(str(key[0]).upper())
		if stems <= 0 or age is None:
			continue
		left = cint(flt(age_for(key[1])) + extra - age)
		if left >= 0:
			lives[key[1]][left] += stems
	return {
		variety: [[left, stems] for left, stems in sorted(by_left.items())]
		for variety, by_left in lives.items()
	}


def ensure_webstore_products():
	"""Every variety with Quality B stock on the shelves gets a published Webstore Product, so the store lists it.
	Only missing ones are made: a product someone unpublished stays unpublished. Hourly, and after a Discard
	Request moves stems to Grade B. Returns the varieties added."""
	if not frappe.db.exists("DocType", "Webstore Product"):
		return []
	have = set(frappe.get_all("Webstore Product", pluck="item"))
	added = []
	for variety in sorted(v for v, stems in shelf_stock().items() if stems > 0 and v not in have):
		item = frappe.db.get_value(
			"Item", variety, ["item_name", "item_group", "disabled", "has_variants"], as_dict=True
		)
		if not item or item.disabled or item.has_variants:
			continue
		try:
			frappe.get_doc(
				{
					"doctype": "Webstore Product",
					"item": variety,
					"web_title": item.item_name or variety,
					"published": 1,
					"category": item.item_group,
				}
			).insert(ignore_permissions=True)
			added.append(variety)
		except Exception:
			frappe.log_error(f"Quality B: webstore product for {variety} not made", frappe.get_traceback())
	return added


def ensure_webstore_products_after_discard(doc, method=None):
	"""Discard Request on_submit: its Grade B varieties show on the webstore (in the background)."""
	frappe.enqueue(
		"upande_packhouse.quality_b.ensure_webstore_products", queue="short", enqueue_after_commit=True
	)


def webstore_stock_qty(item_code):
	"""Stems of `item_code` the webstore may sell -- the `webstore_stock_qty` hook: Quality B shelf stock, not the
	Grade B warehouses' balance."""
	return flt(shelf_stock(_earliest_webstore_date()).get(item_code))


def webstore_stock_on_date(item_code, delivery_date):
	"""The `webstore_stock_on_date` hook: stems of `item_code` still fresh on `delivery_date`, so checkout cuts a
	basket to what its delivery date can take and the order submits."""
	return flt(shelf_stock(delivery_date).get(item_code))


def _earliest_webstore_date():
	"""The first delivery date the webstore offers: the store shows what is still fresh then."""
	try:
		from upande_webstore.api.checkout import _earliest_delivery_date
	except ImportError:
		return None
	return _earliest_delivery_date()


def sync_opl_team(sales_order_item, team):
	"""A Quality B line confirmed (or revised) to a team on Allocation Planning: its pick list goes to that
	team."""
	if not (sales_order_item and team):
		return
	row = frappe.db.get_value("Sales Order Item", sales_order_item, ["parent", "custom_opl"], as_dict=True)
	if not row or not row.custom_opl:
		return
	if frappe.db.get_value("Sales Order", row.parent, "order_type") != ORDER_TYPE:
		return
	was = frappe.db.get_value("Order Pick List", row.custom_opl, "team")
	if was == team:
		return
	frappe.db.set_value("Order Pick List", row.custom_opl, "team", team, update_modified=False)
	from upande_packhouse.allocation_log import log

	log(
		"Revised",
		_("Quality B pick list {0} moved from {1} to {2} on the plan.").format(
			row.custom_opl, was or "-", team
		),
		sales_order=row.parent,
		team=team,
	)


def confirmation_after_insert(doc, method=None):
	"""Allocation Confirmation after_insert: a Quality B line's pick list follows the team it is planned for."""
	sync_opl_team(doc.sales_order_item, doc.team)


def pick_team(sales_farm, delivery_date):
	"""The Quality B team of `sales_farm` with the fewest Quality B stems waiting for `delivery_date`, else None."""
	from upande_packhouse.api.v2.allocation_teams import team_sales_farms

	ps = frappe.get_cached_doc("Production Settings")
	home = team_sales_farms()
	teams = [
		r.team for r in ps.get("quality_b_packing_teams") or [] if r.team and home.get(r.team) == sales_farm
	]
	if not teams:
		return None
	load = defaultdict(float)
	for team, stems in frappe.db.sql(
		"""SELECT team, SUM(IFNULL(custom_total_stems, 0)) FROM `tabOrder Pick List`
		WHERE quality_b = 1 AND docstatus < 2 AND delivery_date = %s AND team IN %s GROUP BY team""",
		(delivery_date, tuple(teams)),
	):
		load[team] = flt(stems)
	return min(teams, key=lambda t: (load[t], teams.index(t)))


def _allocated(doc):
	"""Stems already allocated to each of the order's lines (Bucket Allocations not cancelled)."""
	return {
		r.sales_order_item: flt(r.qty)
		for r in frappe.db.sql(
			"""SELECT ba.sales_order_item, SUM(ba.quantity_allocated) AS qty FROM `tabBucket Allocations` ba
			JOIN `tabSales Order Item` soi ON soi.name = ba.sales_order_item
			WHERE soi.parent = %s AND IFNULL(ba.cancelled, 0) = 0 GROUP BY ba.sales_order_item""",
			doc.name,
			as_dict=True,
		)
	}


def make_pick_lists(doc, top_up=False):
	"""Allocate the order's lines from Grade B buckets and make its Quality B pick lists. `top_up`: stems were
	added to the order (a second webstore order merged into it) -- only what is not allocated yet is."""
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

	sales_farm = _sales_farm(doc)
	config = sa._get_production_config()
	location = sales_farm if sales_farm in (config.get("farms_by_location") or {}) else None
	if not location:
		frappe.throw(_("{0}: no allocation location for sales farm {1}.").format(doc.name, sales_farm))
	# the sales farm's own Grade B first (no trip), then the other farms of its location: their buckets wait
	# for a trip to the sales farm like any remote bucket
	farms = [sales_farm] + [f for f in config["farms_by_location"][location] if f != sales_farm]
	team = pick_team(sales_farm, doc.delivery_date)
	if not team:
		frappe.throw(
			_(
				"No Quality B packing team for {0}: add one in Production Settings > Quality B Packing Teams."
			).format(sales_farm)
		)

	from upande_packhouse.allocation_plan import team_for_line

	aged = aged_stock(farms, doc.delivery_date)
	teams = {}
	allocations, sources, short = [], {}, []
	done = _allocated(doc) if top_up else {}
	for line in doc.items:
		need = (flt(line.stock_qty) or flt(line.qty) * flt(line.conversion_factor or 1)) - done.get(
			line.name, 0
		)
		if need <= 0:
			continue
		# stems go out in whole bunches of the line's bunch size, as on every pick list
		bunch = max(1, cint(line.conversion_factor or 1))
		# the team the line is planned for on Allocation Planning, else the least loaded Quality B team
		teams[line.name] = team_for_line(line.name) or team
		buckets = sorted(
			quality_b_buckets(line.item_code, farms, aged),
			key=lambda b: (b["farm"] != sales_farm, str(b["moved_on"] or "")),
		)
		# a remote farm's bucket another order has requested whole travels for that order: not this one's
		taken = sa.remote_bucket_owners([b["bucket_id"] for b in buckets if b["farm"] != sales_farm])
		buckets = [b for b in buckets if not (taken.get(b["bucket_id"], set()) - {doc.name})]
		# stems another order holds while its allocation waits release are not free: the release refuses them,
		# and that undid the whole submit (SAL-ORD-2026-06394, bucket SHQX7O)
		pending = sa.pending_holds([b["bucket_id"] for b in buckets])
		for b in buckets:
			if need < bunch:
				break
			held = sum(
				q
				for so, q in pending.get((b["bucket_id"], line.item_code, b["stem_length"] or ""), [])
				if so != doc.name
			)
			take = (min(need, flt(b["free"]) - held) // bunch) * bunch
			if take <= 0:
				continue
			allocations.append(
				{
					"item_code": line.item_code,
					"bucket_id": b["bucket_id"],
					"qty": take,
					"sales_order_item": line.name,
					"stem_length": b["stem_length"],
					"warehouse": b["warehouse"],
					"uom": line.uom,
					"stock_uom": line.stock_uom,
					"conversion_factor": line.conversion_factor,
					"_farm": b["farm"],
				}
			)
			if b["warehouse"]:
				sources[str(b["bucket_id"]).upper()] = b["warehouse"]
			need -= take
		if need > 0:
			short.append("{0}: {1} stems short".format(line.item_code, int(need)))

	if not allocations and top_up:
		return []
	if not allocations:
		frappe.throw(
			_("{0}: no Grade B stock at {1} for any of its lines.").format(doc.name, ", ".join(farms))
		)

	frappe.flags.quality_b_sources = sources
	try:
		sa._allocate_stock_with_buckets_impl(
			doc.name,
			allocations,
			location,
			{a["sales_order_item"]: teams[a["sales_order_item"]] for a in allocations},
		)
	finally:
		frappe.flags.quality_b_sources = None

	opls = {
		r.custom_opl
		for r in frappe.get_all(
			"Sales Order Item", filters={"parent": doc.name}, fields=["custom_opl"], ignore_permissions=True
		)
		if r.custom_opl
	}
	for opl in opls:
		frappe.db.set_value("Order Pick List", opl, "quality_b", 1, update_modified=False)
	submit_pick_lists(opls)
	from upande_packhouse.allocation_log import log

	log(
		"Quality B",
		_("Quality B pick lists {0} for team {1} from Grade B buckets at {2}.{3}").format(
			", ".join(sorted(opls)),
			team,
			", ".join(sorted({a["_farm"] for a in allocations})),
			(" " + "; ".join(short)) if short else "",
		),
		sales_order=doc.name,
		team=team,
		farm=sales_farm,
		stems_after=sum(flt(a["qty"]) for a in allocations),
	)
	doc.add_comment(
		"Info",
		_("Quality B pick lists {0} for team {1} from Grade B buckets at {2}.{3}").format(
			", ".join(sorted(opls)),
			team,
			", ".join(sorted({a["_farm"] for a in allocations})),
			(" " + "; ".join(short)) if short else "",
		),
	)
	return sorted(opls)


def submit_pick_lists(opls):
	"""A Quality B pick list is submitted with its order: short of stems, or with buckets still to come from
	another farm, it goes to packing as it is (the export gates -- every line in full, every bucket shelved at
	the sales farm -- are for export orders)."""
	for name in opls:
		opl = frappe.get_doc("Order Pick List", name)
		if opl.docstatus != 0:
			continue
		opl.quality_b = 1
		opl.flags.ignore_opl_submit_checks = True
		opl.flags.ignore_permissions = True
		opl.submit()


def grade_b_source(bucket_id):
	"""The Grade B warehouse a Quality B release takes `bucket_id`'s stems from, else None (an export release)."""
	sources = frappe.flags.get("quality_b_sources")
	return sources.get(str(bucket_id or "").upper()) if sources else None


# ---- Issuing any Grade B bucket of the right variety ------------------------------------------------------
# A Quality B pick list's buckets are suggestions: with Production Settings > Issue Any Grade B Bucket of the
# Same Variety, a packer may issue another Grade B bucket of a variety still to issue on the pick list (of the same
# stem length too, when Same Stem Length Too is ticked). The row takes the scanned bucket: its allocation and its
# stems move to it, and the suggested bucket's go back to its Grade B warehouse.


def _not_on(bucket, opl):
	return _("Bucket {0} isn't allocated to {1}.").format(bucket, opl)


@frappe.whitelist(methods=["POST"])
def take_scanned_bucket(opl_name: str, bucket: str):
	"""The issuing scan of a bucket that is not on `opl_name`: on a Quality B pick list (with the setting on) an
	unissued row of the bucket's variety takes it, so the scan can issue it. Anything else is refused as a bucket
	not on the pick list. Returns {status, row, old_bucket, new_bucket, qty}."""
	from upande_packhouse import stock_movement

	bucket = (bucket or "").strip()
	if not opl_name or not bucket or not frappe.db.exists("Order Pick List", opl_name):
		frappe.throw(_not_on(bucket, opl_name))
	opl = frappe.get_doc("Order Pick List", opl_name)
	ps = frappe.get_cached_doc("Production Settings")
	if not cint(opl.get("quality_b")) or not cint(ps.get("quality_b_issue_any_bucket")):
		frappe.throw(_not_on(bucket, opl_name))
	rows = opl.get("table_ytkc") or []
	if any(str(r.bucket or "").upper() == bucket.upper() for r in rows):
		return {"status": "on_pick_list", "new_bucket": bucket}
	open_rows = [r for r in rows if not cint(r.issued) and r.item_code]
	if not open_rows:
		frappe.throw(_("Everything on {0} is issued already.").format(opl_name))

	match_length = cint(ps.get("quality_b_match_stem_length"))
	farms = [opl.farm] if opl.farm else []
	candidates = []
	for item in sorted({r.item_code for r in open_rows}):
		for b in grade_b_buckets(item, farms):
			if str(b["bucket_id"]).upper() == bucket.upper():
				candidates.append((item, b))
	if not candidates:
		varieties = ", ".join(sorted({r.item_code for r in open_rows}))
		frappe.throw(
			_("Bucket {0} is not a Grade B bucket of {1} free at {2}.").format(bucket, varieties, opl.farm)
		)

	def fits(row, b):
		return not match_length or (row.stem_length or "") == (b["stem_length"] or "")

	# a row still waiting for its suggested bucket from another farm first, then the biggest
	choice = None
	for item, b in candidates:
		for row in sorted(open_rows, key=lambda r: (not cint(r.awaiting_transfer), -flt(r.stock_qty))):
			if row.item_code == item and fits(row, b):
				choice = (row, b)
				break
		if choice:
			break
	if not choice:
		frappe.throw(
			_("Bucket {0} is {1} at another stem length: this pick list needs the same length.").format(
				bucket, candidates[0][1]["stem_length"] or "-"
			)
		)
	row, b = choice
	old, qty = _swap_row(opl, row, b)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the scan issues it next, in its own request
	return {"status": "swapped", "row": row.name, "old_bucket": old, "new_bucket": b["bucket_id"], "qty": qty}


def _recompute(bas_name):
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2 import (
		recompute_bas_quantities,
	)

	bas = frappe.get_doc("Bucket Allocation Status", bas_name)
	recompute_bas_quantities(bas)
	# its other rows are other orders' history: only the quantities change here
	bas.flags.ignore_links = True
	bas.save(ignore_permissions=True)


def _release_line(bucket, item_code, sales_order_item):
	"""Cancel `bucket`'s allocation to the order line."""
	if not bucket:
		return
	for ba, parent in frappe.db.sql(
		"""SELECT ba.name, ba.parent FROM `tabBucket Allocations` ba
		JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
		WHERE bas.bucket_id = %s AND bas.item_code = %s AND ba.sales_order_item = %s
		  AND IFNULL(ba.cancelled, 0) = 0 AND IFNULL(ba.issued, 0) = 0""",
		(bucket, item_code, sales_order_item),
	):
		frappe.db.set_value("Bucket Allocations", ba, "cancelled", 1, update_modified=False)
		_recompute(parent)


def _hold_line(opl, b, item_code, sales_order_item, qty):
	"""Allocate `qty` stems of Grade B bucket `b` to the order line (its Bucket Allocation Status, as a release
	keeps it: the stems wait in the bucket's Grade B warehouse)."""
	name = frappe.db.get_value(
		"Bucket Allocation Status",
		{"bucket_id": b["bucket_id"], "item_code": item_code, "stem_length": b["stem_length"] or ""},
	)
	if name:
		bas = frappe.get_doc("Bucket Allocation Status", name)
	else:
		bas = frappe.new_doc("Bucket Allocation Status")
		bas.bucket_id = b["bucket_id"]
		bas.item_code = item_code
		bas.stem_length = b["stem_length"] or ""
		bas.total_quantity = flt(b.get("stem_qty") or b["free"])
		bas.shelf_location = b["shelf"]
		bas.shelf_farm = b["farm"]
	bas.warehouse = b["warehouse"]
	bas.append(
		"bucket_allocations",
		{
			"sales_order": opl.sales_order,
			"sales_order_item": sales_order_item,
			"quantity_allocated": qty,
			"cancelled": 0,
		},
	)
	bas.flags.ignore_permissions = True
	bas.flags.ignore_links = True
	bas.save()
	_recompute(bas.name)


def _swap_row(opl, row, b, why=None):
	"""Put Grade B bucket `b` on pick list row `row` in place of its bucket: the old bucket gives back its
	allocation for the line (its stems, if sold already, go back to its Grade B warehouse), the new one is
	allocated to the line and its stems sold out of its own Grade B warehouse. Returns (old bucket, stems)."""
	from upande_packhouse import stock_movement

	qty = min(flt(row.stock_qty), flt(b["free"]))
	old = row.bucket
	business_unit = stock_movement.opl_business_unit(opl) or "Roses"
	stock_movement.lock_bucket(b["bucket_id"])

	# the suggested bucket gives back its allocation for this line, and its stems (if sold already) go back
	_release_line(old, row.item_code, row.sales_order_item)
	if old and not cint(row.awaiting_transfer):
		stock_movement.reverse_allocation_movement(
			row.sales_order_item, bucket_id=old, item_code=row.item_code, business_unit=business_unit
		)
	# the scanned bucket takes it: allocated to the line, its stems sold out of its own Grade B warehouse
	_hold_line(opl, b, row.item_code, row.sales_order_item, qty)
	stock_movement.move_allocation_to_sold(
		[
			{
				"bucket_id": b["bucket_id"],
				"item_code": row.item_code,
				"qty": qty,
				"sales_order_item": row.sales_order_item,
				"warehouse": b["warehouse"],
				"stem_length": b["stem_length"],
				"_shelf_farm": b["farm"],
				"_opl": opl.name,
			}
		],
		business_unit,
		sales_order=opl.sales_order,
		opl=opl.name,
	)
	frappe.db.set_value(
		"Pick List Item",
		row.name,
		{
			"bucket": b["bucket_id"],
			"shelf": b["shelf"],
			"farm": b["farm"],
			"source_warehouse": b["warehouse"],
			"origin_warehouse": b["warehouse"],
			"stem_length": b["stem_length"],
			"qty": qty / flt(row.conversion_factor or 1),
			"stock_qty": qty,
			"awaiting_transfer": 0,
			"custom_ready_for_packing": 1,
			"not_found": 0,
		},
	)
	note = (why or _("Issuing took Grade B bucket {0} ({1} stems of {2}) instead of {3}.")).format(
		b["bucket_id"], int(qty), row.item_code, old or "-"
	)
	opl.add_comment("Info", note)
	from upande_packhouse.allocation_log import log

	log(
		"Bucket replaced",
		note,
		sales_order=opl.sales_order,
		sales_order_item=row.sales_order_item,
		bucket_id=b["bucket_id"],
		order_pick_list=opl.name,
		farm=b["farm"],
		stems_after=qty,
		details={"old_bucket": old, "new_bucket": b["bucket_id"], "grade_b": 1},
	)
	return old, qty


def quality_b_opls(opls):
	"""The Quality B pick lists among `opls`."""
	opls = [o for o in opls or () if o]
	if not opls:
		return []
	return frappe.get_all("Order Pick List", filters={"name": ["in", opls], "quality_b": 1}, pluck="name")


def is_quality_b_opl(opl_name):
	return bool(opl_name) and bool(cint(frappe.db.get_value("Order Pick List", opl_name, "quality_b")))


def _grade_b_options(anchor, farm, needed):
	"""Grade B buckets that can stand in for `anchor`'s bucket on its Quality B pick list: the same variety,
	free, shelved at `farm`, not already on the pick list, holding `needed` stems -- at the same stem length when
	Production Settings asks for it. Oldest Grade B first."""
	ps = frappe.get_cached_doc("Production Settings")
	match_length = cint(ps.get("quality_b_match_stem_length"))
	taken = {
		str(b or "").upper()
		for b in frappe.get_all(
			"Pick List Item",
			filters={"parent": anchor.parent, "parenttype": "Order Pick List"},
			pluck="bucket",
		)
	}
	out = []
	for b in grade_b_buckets(anchor.item_code, [farm] if farm else []):
		if str(b["bucket_id"]).upper() in taken:
			continue
		if match_length and (b["stem_length"] or "") != (anchor.get("stem_length") or ""):
			continue
		if flt(b["free"]) + 1e-6 < flt(needed):
			continue
		out.append(b)
	return out


def replacement_candidates(anchor, farm, needed, limit=1):
	"""sales_allocation._replacement_candidates for a Quality B pick list: Grade B buckets only, in the shape
	the replacement screens read."""
	return [
		frappe._dict(
			shelf=b["shelf"],
			bucket_id=b["bucket_id"],
			variety=anchor.item_code,
			stem_length=b["stem_length"],
			stem_qty=b["free"],
			available_qty=b["free"],
			warehouse=b["warehouse"],
			harvest_date=b["moved_on"],
			grade_b=1,
		)
		for b in _grade_b_options(anchor, farm, needed)[: max(1, cint(limit))]
	]


def replace_row(pick_list_item, new_bucket_id=None, reason=None, notes=None, farm=None):
	"""sales_allocation._replace_requested_bucket for a Quality B pick list: the replacement must be a free Grade
	B bucket (the first one when none is named). Returns {success, message, old_bucket, new_bucket, qty}."""
	row = frappe.get_doc("Pick List Item", pick_list_item)
	opl = frappe.get_doc("Order Pick List", row.parent)
	if cint(row.issued):
		return {"success": False, "message": _("Bucket {0} is issued already.").format(row.bucket)}
	farm = farm or row.farm or opl.get("farm")
	options = _grade_b_options(row, farm, flt(row.stock_qty))
	if new_bucket_id:
		options = [b for b in options if str(b["bucket_id"]).upper() == str(new_bucket_id).strip().upper()]
	if not options:
		return {
			"success": False,
			"message": _(
				"{0} is not a free Grade B bucket of {1} at {2} holding {3} stems: a Quality B pick list takes Grade B buckets only."
			).format(new_bucket_id or _("No bucket"), row.item_code, farm, int(flt(row.stock_qty))),
		}
	b = options[0]
	why = _("Replaced {3} with Grade B bucket {0} ({1} stems of {2}).")
	if reason:
		why += " " + str(reason).replace("{", "{{").replace("}", "}}")
	old, qty = _swap_row(opl, row, b, why=why)
	if old:
		from upande_packhouse.api import bucket_replacement

		bucket_replacement.record(
			old, b["bucket_id"], row, [row], farm, opl.name, b["shelf"], qty, [], reason=reason, notes=notes
		)
	return {
		"success": True,
		"message": _("Bucket {0} replaced with Grade B bucket {1}.").format(old or "-", b["bucket_id"]),
		"old_bucket": old,
		"new_bucket": b["bucket_id"],
		"shelf": b["shelf"],
		"qty": qty,
	}


# ---- Arriving at the sales farm without a shelf ------------------------------------------------------------
# A Quality B bucket from a remote farm is shelved at the sales farm like export. One that comes in without being
# shelved can still be marked arrived (the Issuing screen's Arrived button), which does what shelving there does --
# its stems come over to the sales farm's store, its sale posts, its rows leave the transfer, its truck's trip ticks
# it off -- and it is then issued by scan to be packed.


def _coming_rows(opl, hub, bucket=None):
	"""The pick list's unissued rows still on their way from another farm (of `bucket` only, when given)."""
	from upande_packhouse.mobile.api import _not_here_yet

	want = (bucket or "").strip().upper()
	return [
		r
		for r in opl.get("table_ytkc") or []
		if r.bucket
		and (not want or r.bucket.upper() == want)
		and not cint(r.issued)
		and not cint(r.not_found)
		and _not_here_yet(r, hub)
	]


def _open_quality_b_rows(bucket_id):
	"""(opl, row) of the submitted Quality B pick lists' unissued rows of `bucket_id`."""
	names = frappe.db.sql_list(
		"""SELECT DISTINCT o.name FROM `tabPick List Item` p
		JOIN `tabOrder Pick List` o ON o.name = p.parent
		WHERE p.parenttype = 'Order Pick List' AND p.bucket = %s
		  AND o.quality_b = 1 AND o.docstatus = 1 AND IFNULL(p.issued, 0) = 0""",
		bucket_id,
	)
	return [frappe.get_doc("Order Pick List", n) for n in names]


def shelving_block(bucket_id, farm):
	"""Why `bucket_id` may not go on a shelf at `farm`: a Quality B bucket coming to its sales farm is marked
	arrived there, never shelved."""
	from upande_packhouse.mobile.api import _issue_hub

	if not bucket_id or not farm:
		return None
	for opl in _open_quality_b_rows(bucket_id):
		hub = _issue_hub(opl.name)
		if hub and hub.lower() == farm.lower() and _coming_rows(opl, hub, bucket_id):
			return _(
				"Bucket {0} is Quality B ({1}): it is not shelved at {2}. Mark it arrived on Issuing, then issue it."
			).format(bucket_id, opl.name, hub)
	return None


def _arrive_bucket(opl, hub, bucket, rows, bu):
	from upande_packhouse import stock_movement as sm
	from upande_packhouse.api import transfer_control as tc
	from upande_packhouse.api.remote_transfer.transfer_scheduling import auto_arrive_for_bucket
	from upande_packhouse.roses_warehouse_map import source_warehouse_for_farm

	frappe.db.sql("SELECT name FROM `tabBucket QR Code` WHERE name = %s FOR UPDATE", bucket)
	try:
		tc.record_planned_load_on_arrival(bucket, hub)
	except Exception:
		frappe.log_error("Quality B arrival: planned load not recorded", frappe.get_traceback())
	# the stems come over from the bucket's farm to the sales farm's store, as shelving there posts them
	sm.ensure_arrival(bucket, bu, names=[r.name for r in rows])
	store = source_warehouse_for_farm(hub)
	tracks_origin = bool(frappe.get_meta("Pick List Item").get_field("origin_warehouse"))
	for r in rows:
		flags = {"in_transit": 0, "awaiting_transfer": 0, "loaded_in_trolley": 0, "shelved": 1}
		if tracks_origin:
			flags["origin_warehouse"] = r.get("origin_warehouse") or r.source_warehouse
		if store:
			flags["source_warehouse"] = store
		frappe.db.set_value("Pick List Item", r.name, flags)
	auto_arrive_for_bucket(bucket)
	sm.post_sale_on_arrival(bucket, bu)
	for bas in frappe.get_all(
		"Bucket Allocation Status", filters={"bucket_id": bucket, "in_transit": 1}, pluck="name"
	):
		doc = frappe.get_doc("Bucket Allocation Status", bas)
		doc.in_transit = 0
		doc.shelf_farm = hub
		doc.available_quantity = flt(doc.total_quantity) - flt(doc.allocated_quantity)
		doc.flags.ignore_links = True
		doc.save(ignore_permissions=True)
	try:
		tc.auto_receive_trucks_for_bucket(bucket)
	except Exception:
		frappe.log_error("Quality B arrival: trip not received", frappe.get_traceback())
	tc.log_transfer_event(
		bucket, "Arrived at packhouse", opl=opl.name, farm=hub, details="Quality B: arrived, not shelved"
	)


@frappe.whitelist(methods=["POST"])
def mark_arrived(opl_name: str, bucket: str | None = None):
	"""A Quality B pick list's buckets from other farms are in at its sales farm: every one still on its way, or
	`bucket` only. Returns the buckets marked arrived."""
	from upande_packhouse import stock_movement as sm
	from upande_packhouse.mobile.api import _issue_hub

	opl = frappe.get_doc("Order Pick List", opl_name)
	if not cint(opl.get("quality_b")):
		frappe.throw(_("{0} is not a Quality B pick list: shelve its buckets.").format(opl.name))
	if opl.docstatus != 1:
		frappe.throw(_("{0} is not submitted.").format(opl.name))
	hub = _issue_hub(opl.name)
	rows = _coming_rows(opl, hub, bucket)
	if not rows:
		if bucket:
			frappe.throw(_("Bucket {0} is not on its way to {1} for {2}.").format(bucket, hub, opl.name))
		frappe.throw(_("No bucket of {0} is on its way to {1}.").format(opl.name, hub))
	by_bucket = defaultdict(list)
	for r in rows:
		by_bucket[r.bucket.upper()].append(r)
	bu = sm.opl_business_unit(opl)
	for b, its in by_bucket.items():
		_arrive_bucket(opl, hub, its[0].bucket, its, bu)
	return {"arrived": sorted(by_bucket), "sales_farm": hub}


# ---- Giving back export stock a Quality B order took ---------------------------------------------------------
# Before aged_stock stopped looking ahead to the processing day, an order placed days ahead counted fresh buckets
# as aged and took export stock. These release them, deleting and cancelling nothing: the stems go back out of the
# Sold warehouse by a reversing transfer, the allocation rows are cancelled (kept, flagged) and the pick rows are
# detached to "<pick list>~released".


def _kept(row, age_for):
	"""Is this pick row's bucket Quality B stock: in a Grade B warehouse, on a discard request, or at its
	variety's discard age today?"""
	if "grade b" in (row.source_warehouse or "").lower():
		return True
	if frappe.db.sql(
		"""SELECT 1 FROM `tabDiscard Request Bucket` drb JOIN `tabDiscard Request` dr ON dr.name = drb.parent
		WHERE drb.parenttype = 'Discard Request' AND dr.docstatus < 2 AND drb.bucket_id = %s
		  AND IFNULL(drb.discarded, 0) = 0 LIMIT 1""",
		row.bucket,
	):
		return True
	age = frappe.db.sql(
		"""SELECT DATEDIFF(CURDATE(), MIN(COALESCE(harvest_date, DATE(date_added)))) FROM `tabShelf Item`
		WHERE bucket_id = %s AND variety = %s""",
		(row.bucket, row.item_code),
	)[0][0]
	return age is not None and flt(age) >= flt(age_for(row.item_code))


def export_rows(sales_order):
	"""The unissued pick rows of a Quality B order whose buckets are not Quality B stock (see _kept)."""
	from upande_quality.upande_quality.doctype.production_settings.production_settings import (
		discard_age_resolver,
	)

	age_for = discard_age_resolver()
	rows = frappe.db.sql(
		"""SELECT p.name, p.parent, p.bucket, p.item_code, p.stem_length, p.stock_qty, p.source_warehouse,
		          COALESCE(NULLIF(p.sales_order_item, ''), p.custom_sale_order_item) AS soi
		FROM `tabPick List Item` p JOIN `tabOrder Pick List` o ON o.name = p.parent
		WHERE p.parenttype = 'Order Pick List' AND o.sales_order = %s AND o.quality_b = 1 AND o.docstatus = 1
		  AND IFNULL(p.issued, 0) = 0 AND IFNULL(p.issued_offline, 0) = 0""",
		sales_order,
		as_dict=True,
	)
	return [r for r in rows if r.bucket and r.soi and not _kept(r, age_for)]


@frappe.whitelist(methods=["POST"])
def release_export_stock(sales_order: str, confirm: int = 0):
	"""Give back the export buckets a Quality B order took. Without `confirm` it only lists them."""
	from upande_packhouse import stock_movement as sm
	from upande_packhouse.allocation_plan import resync_fulfilment
	from upande_packhouse.stale_release import DETACHED, _cancel_allocation, _detach_pick_rows

	frappe.only_for(("System Manager", "Sales Manager"))
	if frappe.db.get_value("Sales Order", sales_order, "order_type") != ORDER_TYPE:
		frappe.throw(_("{0} is not a Quality B order.").format(sales_order))
	rows = export_rows(sales_order)
	lines = defaultdict(float)
	for r in rows:
		lines[(r.soi, r.bucket, r.item_code, r.stem_length or "")] += flt(r.stock_qty)
	out = {
		"buckets": len({r.bucket.upper() for r in rows}),
		"stems": sum(lines.values()),
		"lines": [
			{"sales_order_item": s, "bucket": b, "item_code": i, "stem_length": length, "stems": q}
			for (s, b, i, length), q in sorted(lines.items())
		],
	}
	if not cint(confirm):
		return out
	opls = set()
	for soi, bucket, item, length in lines:
		sm.reverse_allocation_movement(soi, bucket_id=bucket, item_code=item)
		_cancel_allocation(soi, bucket, length)
		opls |= {o for o, _r, _q in _detach_pick_rows(soi, bucket)}
		resync_fulfilment(soi)
	for opl in sorted(opls):
		total = frappe.db.sql(
			"SELECT COALESCE(SUM(stock_qty), 0) FROM `tabPick List Item` WHERE parent = %s", opl
		)[0][0]
		frappe.db.set_value(
			"Order Pick List", opl, "custom_total_stems", str(round(flt(total))), update_modified=False
		)
		frappe.get_doc("Order Pick List", opl).add_comment(
			"Info", f"Export buckets given back: their rows moved to {opl}{DETACHED}."
		)
	for soi in {s for s, _b, _i, _l in lines}:
		frappe.db.set_value("Sales Order Item", soi, "custom_fully_allocated", 0, update_modified=False)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- one release, saved whole
	out["released"] = True
	return out
