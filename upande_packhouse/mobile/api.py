# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Mobile API — server scripts called by the Upande mobile apps, ported
# verbatim from DB Server Scripts (bench + kaitet-group v15 live) into
# version-controlled whitelisted methods. Bodies keep frappe.form_dict /
# frappe.response exactly as the live scripts used them.

import base64
import json
import math
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cint, flt

from upande_packhouse import shelving_fill, stock_movement
from upande_packhouse.item_groups import crop_name, hs_code, packing_groups
from upande_packhouse.packing_guide import _group_key as _packing_guide_group_key


def real_box_count_for_opl(opl_name):
	"""Real physical box count for one OPL, from its Packing Guide (table_nade).

	box_number is only unique WITHIN one packing_guide.sync_packing_guide()
	group (each straight line is its own group; a mixed box/bunch group's
	colours share one sequence only when they carry the same
	custom_mix_group/custom_bunch_group -- see packing_guide._group_key), so a
	bare count of distinct box_number across the WHOLE OPL silently collapses
	separate groups' overlapping ranges into each other. Group by the same key
	the write side used (namespaced by mixed_bunch/mixed_box so an unrelated
	mix group and bunch group that happen to share a counter value, e.g. both
	"1", never collide -- confirmed on real data, OPL-2026-00022), then count
	distinct box_number PER group, and sum.
	"""
	guide_rows = frappe.get_all(
		"Packing Guide", filters={"parent": opl_name}, fields=["sales_order_item", "box_number"]
	)
	if not guide_rows:
		return 0
	soi_names = list({r.sales_order_item for r in guide_rows if r.sales_order_item})
	soi_flags = frappe.get_all(
		"Sales Order Item",
		filters={"name": ["in", soi_names]},
		fields=[
			"name",
			"custom_mixed_bunch",
			"custom_mixed_box",
			"custom_bunch_group",
			"custom_mix_group",
			"custom_line",
		],
	)
	soi_by_name = {d.name: d for d in soi_flags}
	boxes_by_group = {}
	for row in guide_rows:
		soi = soi_by_name.get(row.sales_order_item)
		if soi:
			group = (
				bool(soi.get("custom_mixed_bunch")),
				bool(soi.get("custom_mixed_box")),
				_packing_guide_group_key(soi),
			)
		else:
			group = row.sales_order_item
		boxes_by_group.setdefault(group, set()).add(row.box_number)
	return sum(len(nums) for nums in boxes_by_group.values())


def dispatch_locations():
	"""The dispatch locations: Loading Plan > Location's options (Ravine, Karen)."""
	field = frappe.get_meta("Loading Plan").get_field("location")
	return [o for o in (field.options or "").split("\n") if o.strip()] if field else []


def location_farms(location):
	"""The farms a dispatch location covers: the production config's farms of the
	location with that name (Karen -> Karen), else every farm the other dispatch
	locations don't (Ravine -> Kapkolia and its remote farms)."""
	from upande_packhouse.upande_packhouse.page.sales_allocation import sales_allocation as sa

	by_loc = sa._get_production_config()["farms_by_location"]
	if location in by_loc:
		return set(by_loc[location])
	others = set()
	for loc in dispatch_locations():
		if loc != location and loc in by_loc:
			others |= set(by_loc[loc])
	return {f for farms in by_loc.values() for f in farms} - others | {None, ""}


def location_sales_orders(delivery_date, location):
	"""The Sales Orders of `delivery_date` that `location` dispatches: the ones its
	Loading Plans for the day carry, plus every other order of its farms that no
	other location's plan carries -- so a location without a Loading Plan (or an
	order left off one) still dispatches its own orders.

	A plan row naming a Sales Order carries that order only. A row without one
	carries the customer's orders (at its delivery point, where it names one) of the
	location's own farms -- never another location's: Ravine's plan having ROSE PARIS
	at MITCHEL COTTS must not claim Karen's ROSE PARIS order, or Karen's staged boxes
	block Ravine's dispatch and Karen can't dispatch its own order."""
	plans = frappe.get_all(
		"Loading Plan", filters={"delivery_date": delivery_date}, fields=["name", "location"]
	)
	items = (
		frappe.get_all(
			"Loading Plan Item",
			filters={"parent": ["in", [p.name for p in plans]], "parenttype": "Loading Plan"},
			fields=["parent", "customer", "delivery_point", "sales_order"],
		)
		if plans
		else []
	)
	loc_of = {p.name: p.location for p in plans}
	sos = frappe.get_all(
		"Sales Order",
		filters={"delivery_date": delivery_date, "docstatus": 1},
		fields=["name", "customer", "custom_delivery_point", "farm"],
	)
	farms_of = {}

	def on_plan(so, loc):
		for it in items:
			if loc_of.get(it.parent) != loc:
				continue
			if it.sales_order:
				if it.sales_order == so.name:
					return True
				continue
			if it.customer != so.customer:
				continue
			if it.delivery_point and it.delivery_point != so.custom_delivery_point:
				continue
			if loc not in farms_of:
				farms_of[loc] = location_farms(loc)
			if so.farm in farms_of[loc]:
				return True
		return False

	others = [loc for loc in {p.location for p in plans} if loc and loc != location]
	farms = location_farms(location)
	return {
		so.name
		for so in sos
		if on_plan(so, location) or (so.farm in farms and not any(on_plan(so, loc) for loc in others))
	}


def split_over_order_lines(var, so_cache):
	"""(so, variety, {stems, boxes, length, source_farm}, Sales Order Item) per
	Delivery Note row: each (order, variety, length[, mix]) of loaded stems goes to the
	order's line of that variety, length and mix -- else of that variety and length, else
	of that variety -- filling each up to what it still has to deliver, any surplus on
	the last. Matching on the variety alone put every length's stems on the first line,
	over its quantity: "This document is over limit by Qty ... Are you making another
	Delivery Note against the same Sales Order Item?".

	A key may carry the mix name of the boxes it came from as a 4th part. The same
	variety and length in a mix AND in a straight line (or in two mixes) then each find
	their own line, and a line's boxes are the real box count: sharing one total over the
	lines by stems gave a 4-box mix 2 boxes and a 2-box straight line 4. Rows come out in
	the order of the order's lines, so a mix is always headed by its first line."""
	left = {}
	out = []
	order = {}
	for key, d in var.items():
		so_name, v, length = key[0], key[1], key[2]
		mix = key[3] if len(key) > 3 else ""
		order.setdefault(so_name, len(order))
		items = so_cache[so_name].items
		same = [i for i in items if i.item_code == v and (i.get("custom_length") or "") == length]
		if mix:
			exact = [i for i in same if (i.get("custom_mix_name") or "") == mix]
		else:
			exact = [i for i in same if not i.get("custom_mixed_box")]
		lines = exact or same or [i for i in items if i.item_code == v]
		if not lines:
			out.append((so_name, v, d, None))
			continue
		stems = d["stems"]
		boxes_left = d["boxes"]
		for n, soi in enumerate(lines):
			if soi.name not in left:
				left[soi.name] = max(
					((soi.qty or 0) - (soi.delivered_qty or 0)) * (soi.conversion_factor or 1), 0
				)
			last = n == len(lines) - 1
			part = stems if last else min(stems, left[soi.name])
			if part <= 0:
				continue
			left[soi.name] -= part
			stems -= part
			boxes = boxes_left if stems <= 0 else min(boxes_left, round(d["boxes"] * part / d["stems"]))
			boxes_left -= boxes
			out.append((so_name, v, dict(d, stems=part, boxes=boxes, length=length or d["length"]), soi))
			if stems <= 0:
				break
	out.sort(key=lambda r: (order[r[0]], r[3].get("idx") or 0 if r[3] is not None else 10**9))
	return out


def location_departures(ls_name):
	"""{location: {"seal", "at", "by"}} of the day's Loading Sheet."""
	raw = frappe.db.get_value("Loading Sheet", ls_name, "location_departures") if ls_name else None
	try:
		return json.loads(raw) if raw else {}
	except ValueError:
		return {}


def truck_key(location, vehicle):
	"""A truck's own entry in the Loading Sheet's location_departures."""
	return "{0} / {1}".format(location, vehicle)


def loaded_boxes_by_vehicle(delivery_date, location, mine=None):
	"""{vehicle: [(Loading Sheet Item, Sales Order)]} of the location's boxes on the
	day's Loading Sheet. A box loaded before loading recorded its vehicle counts on
	the location's truck when it has only one."""
	ls_name = "LS-" + str(delivery_date)
	if not frappe.db.exists("Loading Sheet", ls_name):
		return {}
	if mine is None:
		mine = location_sales_orders(delivery_date, location)
	planned = location_plans(delivery_date, location)
	sole = next(iter(planned)) if len(planned) == 1 else ""
	items = frappe.get_all(
		"Loading Sheet Item",
		filters={"parent": ls_name, "parenttype": "Loading Sheet"},
		fields=["name", "box_label_link", "box_label", "vehicle"],
		order_by="idx asc",
	)
	names = [it.box_label_link or it.box_label for it in items if it.box_label_link or it.box_label]
	so_of = {
		b.name: b.customer_purchase_order
		for b in (
			frappe.get_all(
				"Box Label", filters={"name": ["in", names]}, fields=["name", "customer_purchase_order"]
			)
			if names
			else []
		)
	}
	out = {}
	for it in items:
		so_name = so_of.get(it.box_label_link or it.box_label)
		if so_name in mine:
			out.setdefault(it.vehicle or sole, []).append((it, so_name))
	return out


def location_plans(delivery_date, location):
	"""{vehicle: Loading Plan} of the location's trucks for the day."""
	return {
		p.vehicle: p.name
		for p in frappe.get_all(
			"Loading Plan",
			filters={"delivery_date": delivery_date, "location": location},
			fields=["name", "vehicle"],
		)
		if p.vehicle
	}


def dispatch_trucks(delivery_date, location, mine=None):
	"""The location's trucks to dispatch: every vehicle with boxes loaded for its
	orders, plus every one its Loading Plans name, with what each has loaded and
	whether it has left."""
	planned = location_plans(delivery_date, location)
	loaded = loaded_boxes_by_vehicle(delivery_date, location, mine)
	departures = location_departures("LS-" + str(delivery_date))
	trucks = []
	for vehicle in sorted(set(planned) | {v for v in loaded if v}):
		gone = departures.get(truck_key(location, vehicle)) or {}
		trucks.append(
			{
				"vehicle": vehicle,
				"loading_plan": planned.get(vehicle) or "",
				"boxes_loaded": len(loaded.get(vehicle, [])),
				"dispatched": bool(gone),
				"seal_number": gone.get("seal") or "",
			}
		)
	return trucks


def truck_sales_orders(delivery_date, location, vehicle, mine=None):
	"""The location's orders `vehicle` carries: the ones its Loading Plan carries
	(rows naming an order, else the customer at its delivery point from the
	location's farms) plus any with boxes loaded on it. A location's only truck
	carries all of them."""
	if mine is None:
		mine = location_sales_orders(delivery_date, location)
	planned = location_plans(delivery_date, location)
	if len(planned) <= 1 and (not planned or vehicle in planned):
		return set(mine)
	out = {so for _it, so in loaded_boxes_by_vehicle(delivery_date, location, mine).get(vehicle, [])}
	plan = planned.get(vehicle)
	if plan:
		rows = frappe.get_all(
			"Loading Plan Item",
			filters={"parent": plan, "parenttype": "Loading Plan"},
			fields=["customer", "delivery_point", "sales_order"],
		)
		out |= {r.sales_order for r in rows if r.sales_order}
		loose = [r for r in rows if not r.sales_order]
		if loose:
			farms = location_farms(location)
			for so in frappe.get_all(
				"Sales Order",
				filters={"name": ["in", list(mine)]},
				fields=["name", "customer", "custom_delivery_point", "farm"],
			):
				if so.farm in farms and any(
					r.customer == so.customer
					and (not r.delivery_point or r.delivery_point == so.custom_delivery_point)
					for r in loose
				):
					out.add(so.name)
	return out & set(mine)


def missing_staged_boxes_for_date(delivery_date, location=None, vehicle=None):
	"""Box Labels staged for this delivery date's own Sales Orders that never
	made it onto the Loading Sheet (staged=1, loaded=0) -- these are boxes a
	picker pulled into the dispatch coldstore that the truck is about to
	leave without. Dispatch has no business confirming while any exist:
	before this, createOrUpdateDispatch only ever looked at what WAS on the
	Loading Sheet, never at what was staged but silently left behind.
	With a `vehicle`, only the orders that truck carries: another truck's boxes
	never hold it back.
	"""
	so_names = frappe.get_all(
		"Sales Order", filters={"delivery_date": delivery_date, "docstatus": 1}, pluck="name"
	)
	if location:
		# Only the location's own orders: the other location's boxes aren't its truck's.
		mine = location_sales_orders(delivery_date, location)
		if vehicle:
			mine = truck_sales_orders(delivery_date, location, vehicle, mine)
		so_names = [n for n in so_names if n in mine]
	if not so_names:
		return []
	opl_names = frappe.get_all(
		"Order Pick List", filters={"sales_order": ["in", so_names], "docstatus": 1}, pluck="name"
	)
	if not opl_names:
		return []
	rows = frappe.get_all(
		"Box Label",
		filters={"order_pick_list": ["in", opl_names], "staged": 1, "loaded": 0},
		fields=["name", "box_number", "order_pick_list", "customer", "delivery_point", "staging_location"],
		order_by="delivery_point asc, customer asc, box_number asc",
	)
	return [
		{
			"box_label": r.name,
			"box_number": r.box_number,
			"order_pick_list": r.order_pick_list,
			"customer": r.customer or "",
			"delivery_point": r.delivery_point or "",
			"staging_location": r.staging_location or "",
		}
		for r in rows
	]


# ──────────────────────────────────────────────────────────────────────────────
# DOWNGRADE-AWARE PACKING
#
# A bunch is graded once and its QR label carries that length for life. Sales
# allocation can then allocate the bunch's BUCKET to an order asking for a
# SHORTER length -- the stems are cut down at packing -- so the label and the
# order legitimately disagree and the scan must not be refused for it.
#
# The reverse never holds: a 50cm bunch cannot fill a 60cm line, no matter what
# the paperwork says. So the rule is "the bunch's own bucket is on this pick
# list AND the order wants that length or shorter", and an upgrade stays a
# mismatch.
# ──────────────────────────────────────────────────────────────────────────────

# Fields every bunch lookup needs to answer "may this be packed here?".
BUNCH_GRADING_FIELDS = [
	"name",
	"custom_bunch_id",
	"custom_scanned_packing",
	"custom_stem_length",
	"custom_bucket_id",
]


def _length_cm(value):
	"""Parse a stem length ('60cm', '60', ' 60 CM ') to an int. 0 when unusable."""
	if not value:
		return 0
	try:
		return int(str(value).lower().replace("cm", "").strip())
	except (ValueError, TypeError):
		return 0


def _bunch_packing_target(grading_entry, opl_name=None):
	"""Length a scanned bunch may be packed at, or None to leave it alone.

	`grading_entry` is a Stock Entry row carrying at least custom_stem_length and
	custom_bucket_id -- the length the bunch was graded (and labelled) at, and
	the bucket it came from. Nothing rewrites those, so custom_stem_length is
	always the ORIGINAL length here.

	Looks up the pick rows holding that same bucket -- restricted to the pick
	list being packed when the caller knows it -- reads what each row's Sales
	Order Item actually asks for, and accepts a row only when the order wants
	the bunch's length or less. Where several qualify the shallowest downgrade
	wins: packing a 70cm bunch into a 60cm line while a 65cm line is also open
	throws away 5cm for nothing.

	Returns (target_length, detail). target_length is None when no row on this
	pick list can take the bunch; detail["upgrade_only"] then says whether that
	was because every matching row wanted a LONGER stem than the bunch has,
	which is the one case that should still be reported as a mismatch.
	"""
	graded = grading_entry.get("custom_stem_length") if grading_entry else None
	bucket = grading_entry.get("custom_bucket_id") if grading_entry else None

	detail = {
		"bucket": bucket,
		"graded_stem_length": graded,
		"candidates": [],
		"upgrade_only": False,
	}

	graded_cm = _length_cm(graded)
	if not bucket or not graded_cm:
		return None, detail

	conditions = ["pli.bucket = %(bucket)s", "pli.docstatus = 1", "pli.parenttype = 'Order Pick List'"]
	params = {"bucket": bucket}
	if opl_name:
		conditions.append("pli.parent = %(opl)s")
		params["opl"] = opl_name

	rows = frappe.db.sql(
		"""
		SELECT pli.parent AS opl, pli.stem_length AS pick_length, soi.custom_length AS order_length
		FROM `tabPick List Item` pli
		LEFT JOIN `tabSales Order Item` soi
		       ON soi.name = COALESCE(pli.custom_sale_order_item, pli.sales_order_item)
		WHERE """
		+ " AND ".join(conditions),
		params,
		as_dict=True,
	)

	best = None
	for r in rows:
		# The ORDER's length is the target. Pick rows keep the length the bucket
		# was graded at (allocation stamps the shelf's value), so they are only a
		# fallback for rows whose Sales Order Item carries no length.
		target = r.get("order_length") or r.get("pick_length")
		target_cm = _length_cm(target)
		if not target_cm:
			continue
		detail["candidates"].append({"opl": r.get("opl"), "target": target})
		if target_cm > graded_cm:
			continue  # upgrade -- this bunch is too short for that line
		if best is None or target_cm > best[1]:
			best = (target, target_cm, r.get("opl"))

	if not best:
		detail["upgrade_only"] = bool(detail["candidates"])
		return None, detail

	# A bucket is routinely split across orders at different lengths -- 20 of its
	# 100 stems downgraded to 60cm while the other 80 go out at 70cm. Without an
	# OPL to scope by, "shallowest downgrade wins" would hand the 70cm answer to
	# a bunch being packed into the 60cm line. When the qualifying rows disagree
	# and the caller did not say which pick list it is packing, resolve nothing:
	# the scan then shows the label's own length, and the pack write -- which
	# always knows its OPL -- still lands the right one.
	if not opl_name:
		qualifying = {
			_length_cm(c["target"]) for c in detail["candidates"] if 0 < _length_cm(c["target"]) <= graded_cm
		}
		if len(qualifying) > 1:
			detail["ambiguous"] = sorted(qualifying)  # cm, numeric
			return None, detail

	detail["matched_opl"] = best[2]
	detail["is_downgrade"] = best[1] < graded_cm
	return best[0], detail


# This IS the login endpoint, so it has to be reachable before a session exists.
# It only calls frappe.auth.LoginManager, which applies the same rate limiting and
# credential checks as /api/method/login, and returns nothing but the sid that
# login would have set as a cookie.
# nosemgrep: guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST"])
def mobileLogin(usr: str | None = None, pwd: str | None = None):
	"""Mobile-friendly login that returns the session id in the JSON body.

	The stock `/api/method/login` only delivers `sid` via the Set-Cookie header.
	Mobile HTTP stacks (iOS NSURLSession in particular) absorb Set-Cookie into the
	native cookie store and never expose it to JavaScript, so an app that manages
	its own Cookie header can't read `sid` back — the symptom is
	"login succeeded but no session cookie returned". Authenticating here and
	returning `sid` in the body is deterministic across iOS/Android/web.
	"""
	from frappe.auth import LoginManager

	usr = usr or frappe.form_dict.get("usr")
	pwd = pwd or frappe.form_dict.get("pwd")
	if not usr or not pwd:
		frappe.throw(_("Both usr and pwd are required."), frappe.AuthenticationError)

	login_manager = frappe.local.login_manager = LoginManager()
	login_manager.authenticate(user=usr, pwd=pwd)  # raises AuthenticationError on bad creds
	login_manager.post_login()  # creates the session (sets sid + cookie)

	user = frappe.session.user
	user_type = frappe.db.get_value("User", user, "user_type")
	return {
		"success": True,
		"sid": frappe.session.sid,
		"user_id": user,
		"full_name": frappe.db.get_value("User", user, "full_name") or user,
		"system_user": "yes" if user_type == "System User" else "no",
	}


@frappe.whitelist()
def createBunchHandover():
	try:
		data = frappe.request.get_json() or {}
		grader = data.get("grader")
		packer = data.get("packer")
		bunches = data.get("bunches")
		handover_time = data.get("handover_time")

		if not grader or not packer:
			frappe.response["http_status_code"] = 400
			frappe.response["message"] = {"status": "error", "message": "Grader and packer are required."}
		else:
			try:
				bunches_val = int(bunches)
			except Exception:
				bunches_val = 0
			if bunches_val <= 0:
				frappe.response["http_status_code"] = 400
				frappe.response["message"] = {
					"status": "error",
					"message": "Enter a bunches count greater than zero.",
				}
			else:
				doc = frappe.new_doc("Bunch Handover")
				doc.grader = grader
				doc.packer = packer
				doc.bunches = bunches_val
				if handover_time:
					doc.handover_time = handover_time
				doc.insert(ignore_permissions=True)
				frappe.db.commit()
				frappe.response["message"] = {"status": "success", "name": doc.name, "bunches": bunches_val}
	except Exception as e:
		frappe.log_error("Bunch Handover Error", str(e))
		frappe.response["http_status_code"] = 500
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def createLoadingEntry():
	_no_cross_site_get()
	# Record Loading Scan
	# API: record_loading_scan
	# Params: box_label_name, vehicle, temperature, delivery_date
	# Scans a box label, validates it, adds to Loading Sheet, marks Box Label as loaded
	try:
		data = frappe.form_dict.get("data")
		if not data:
			frappe.response["message"] = {"status": "error", "message": "No data provided"}
		else:
			if isinstance(data, str):
				data = frappe.parse_json(data)

			box_label_name = data.get("box_label_name", "")
			vehicle = data.get("vehicle", "")
			temperature = data.get("temperature", 0)
			delivery_date = data.get("delivery_date", "")

			if not box_label_name:
				frappe.response["message"] = {"status": "error", "message": "Box label name is required"}
			elif not frappe.db.exists("Box Label", box_label_name):
				frappe.response["message"] = {
					"status": "error",
					"message": "Box label not found: " + box_label_name,
				}
			else:
				# Fetch box label
				box_doc = frappe.get_doc("Box Label", box_label_name)

				# Validations
				if box_doc.loaded == 1:
					frappe.response["message"] = {
						"status": "error",
						"message": "Box already loaded: " + box_label_name,
					}
				elif _box_transfer_refusal(box_doc):
					# packed at a sales farm that dispatches through the main one: received there first
					frappe.response["message"] = {
						"status": "error",
						"message": _box_transfer_refusal(box_doc),
					}
				elif box_doc.staged != 1:
					# Enforce the pipeline order: Pack -> Precool -> Stage -> Load -> Dispatch.
					# A box that skipped staging must not be loadable straight from
					# packing, or it can reach dispatch having never actually been
					# staged in the coldstore.
					frappe.response["message"] = {
						"status": "error",
						"message": "Box must be staged before it can be loaded: " + box_label_name,
					}
				else:
					# Get or create Loading Sheet. Default to TOMORROW, not
					# today -- boxes are packed today for tomorrow's
					# delivery, and this must agree with fetchLoadingData /
					# fetchDispatchLoadedOrders, which both already default
					# to tomorrow; a caller that omits delivery_date used to
					# land on a different day's sheet than the loading/
					# dispatch screens were looking at.
					ls_date = delivery_date or frappe.utils.add_days(frappe.utils.nowdate(), 1)
					ls_name = "LS-" + str(ls_date)

					if frappe.db.exists("Loading Sheet", ls_name):
						# one loader writes the day's sheet at a time: the next waits, then reads it (its boxes too)
						# as it is now -- a fresh transaction, so nothing is read from before the wait
						frappe.db.commit()  # nosemgrep: frappe-manual-commit -- nothing of this scan written yet
						ls_doc = frappe.get_doc("Loading Sheet", ls_name, for_update=True)
					else:
						ls_doc = frappe.new_doc("Loading Sheet")
						ls_doc.date = ls_date
						ls_doc.status = "Loading"
						ls_doc.insert()

					# Check if this box is already in the loading sheet
					already_added = False
					for item in ls_doc.items:
						if item.box_label_link == box_label_name:
							already_added = True
							break

					if already_added:
						frappe.response["message"] = {
							"status": "error",
							"message": "Box already on loading sheet",
						}
					else:
						# Get loading position from Loading Plan. Loading
						# Plan's real autoname is
						# "LP-{delivery_date}-{location}-{vehicle}" (see
						# loading_plan.json), not "LP-{date}" -- guessing the
						# name here never matched a real plan, so position
						# silently stayed 0 for every box. fetchLoadingData
						# already resolves the right plan by FILTERING on
						# delivery_date (+vehicle when given); do the same
						# here instead of guessing the name.
						position = 0
						customer = box_doc.customer or ""
						dp = box_doc.delivery_point or ""
						plan_filters = {"delivery_date": ls_date}
						if vehicle:
							plan_filters["vehicle"] = vehicle
						plan_names = frappe.get_all(
							"Loading Plan", filters=plan_filters, pluck="name", limit_page_length=1
						)
						if not plan_names and vehicle:
							# No plan for this exact vehicle -- fall back to
							# any plan for the day, same as fetchLoadingData.
							plan_names = frappe.get_all(
								"Loading Plan",
								filters={"delivery_date": ls_date},
								pluck="name",
								limit_page_length=1,
							)
						if plan_names:
							plan_doc = frappe.get_doc("Loading Plan", plan_names[0])
							for pi in plan_doc.loading_plan_items:
								if pi.customer == customer and pi.delivery_point == dp:
									position = pi.loading_position or 0
									break

						# Get farm pack list from box label
						fpl = box_doc.farm_pack_lis or ""

						# Add to Loading Sheet
						ls_doc.append(
							"items",
							{
								"farm_pack_list": fpl,
								"delivery_point": dp,
								"box_label": box_label_name,
								"box_id": box_doc.box_number or 0,
								"customer": customer,
								"box_label_link": box_label_name,
								"position": position,
								# The truck it went on: dispatch is confirmed per truck.
								"vehicle": vehicle
								if vehicle and frappe.db.exists("Vehicle", vehicle)
								else None,
								"loaded": 1,
								# The operator's cold-chain temperature reading at the
								# moment THIS box was loaded -- was read from the
								# request and then discarded, never written anywhere
								# (confirmed: no field on Loading Sheet or Loading
								# Sheet Item held it before now).
								"temperature": temperature,
							},
						)

						# Update total boxes
						ls_doc.total_boxes = len(ls_doc.items)
						ls_doc.status = "Loading"
						ls_doc.save()

						# Mark Box Label as loaded
						frappe.db.set_value("Box Label", box_label_name, "loaded", 1)

						# EVENT 5 of the SO Warehouse Mapping chain: Dispatch
						# Cold Store -> Delivery Truck. Same box-level,
						# aggregate-by-variety approach as staging.
						from upande_packhouse import stock_movement
						from upande_packhouse.sales_order_engine import _uom_factor

						stems_by_variety = {}
						for row in box_doc.box_item:
							factor = _uom_factor(row.uom) or 1
							stems_by_variety[row.variety] = (
								stems_by_variety.get(row.variety, 0) + (row.qty or 0) * factor
							)
						for variety, stems in stems_by_variety.items():
							from upande_packhouse.api.box_transfer import dispatch_farm

							result = stock_movement.post_load_to_truck(
								box_label=box_doc.name,
								item_code=variety,
								qty=stems,
								business_unit="Roses",
								# a box received from another sales farm loads from the main one's cold room
								farm=dispatch_farm(box_doc),
							)
							if not result.get("moved") and result.get("reason"):
								frappe.log_error(
									title="Load -> Truck: nothing moved",
									message=f"box={box_doc.name} variety={variety} farm={box_doc.farm} -- {result.get('reason')}",
								)

						frappe.db.commit()

						frappe.response["message"] = {
							"status": "success",
							"message": "Box " + box_label_name + " loaded (Position " + str(position) + ")",
							"data": {
								"box_label": box_label_name,
								"customer": customer,
								"delivery_point": dp,
								"position": position,
								"box_number": box_doc.box_number or 0,
								"loading_sheet": ls_name,
								"total_boxes_on_sheet": len(ls_doc.items),
							},
						}

	except Exception as e:
		# nothing of a failed scan stays: a box half-written onto the sheet would read "already on loading
		# sheet" on every retry and never load
		frappe.db.rollback()
		frappe.log_error("record_loading_scan error: " + str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def createOrUpdateDispatch():
	try:
		data = frappe.request.get_json() or {}
		delivery_date = data.get("delivery_date") or frappe.utils.add_days(frappe.utils.nowdate(), 1)
		seal_number = (data.get("seal_number") or "").strip()
		# location (Loading Plan > Location): dispatch only that location's orders --
		# its own Delivery Notes and departure; the other location dispatches its own.
		location = (data.get("location") or "").strip() or (_station_location() or "")
		# vehicle: dispatch only that truck -- the boxes loaded on it, its seal, and
		# only its own orders' unloaded boxes hold it back.
		vehicle = (data.get("vehicle") or "").strip() if location else ""
		ls_name = "LS-" + str(delivery_date)
		missing_boxes = missing_staged_boxes_for_date(delivery_date, location or None, vehicle or None)
		mine = location_sales_orders(delivery_date, location) if location else None
		on_truck = None
		if vehicle:
			on_truck = {
				it.name for it, _so in loaded_boxes_by_vehicle(delivery_date, location, mine).get(vehicle, [])
			}
			mine = truck_sales_orders(delivery_date, location, vehicle, mine)
		departures = location_departures(ls_name) if frappe.db.exists("Loading Sheet", ls_name) else {}

		if not frappe.db.exists("Loading Sheet", ls_name):
			frappe.response["message"] = {
				"status": "error",
				"message": "No loading sheet for " + str(delivery_date),
			}
		elif vehicle and truck_key(location, vehicle) in departures:
			frappe.response["message"] = {
				"status": "error",
				"message": "{0} has already been dispatched on {1} (seal {2}).".format(
					vehicle, delivery_date, departures[truck_key(location, vehicle)].get("seal") or "-"
				),
			}
		elif vehicle and not on_truck:
			frappe.response["message"] = {
				"status": "error",
				"message": "Nothing loaded on {0} for {1}.".format(vehicle, delivery_date),
			}
		elif location and location in departures:
			frappe.response["message"] = {
				"status": "error",
				"message": "Dispatch for {0} on {1} has already been confirmed (seal {2}).".format(
					location, delivery_date, departures[location].get("seal") or "-"
				),
			}
		elif location and not mine:
			frappe.response["message"] = {
				"status": "error",
				"message": "Nothing for {0} to dispatch on {1}.".format(location, delivery_date),
			}
		elif frappe.db.get_value("Loading Sheet", ls_name, "status") == "Departed" and (
			not location or not departures
		):
			# Dispatch is a one-time confirmation, not a repeatable save -- once
			# the truck has departed for this date, this endpoint refuses to
			# touch its Delivery Notes again rather than silently re-running.
			frappe.response["message"] = {
				"status": "error",
				"message": "Dispatch for "
				+ str(delivery_date)
				+ " has already been confirmed and the truck marked departed.",
			}
		elif missing_boxes:
			# A picker pulled these into the dispatch coldstore (staged=1) but
			# they never got scanned onto the truck -- confirming dispatch now
			# would leave them behind with no record of why. Block outright
			# rather than warn-and-allow, and hand back exactly which boxes
			# (with their staging location) so the operator can go get them.
			frappe.response["message"] = {
				"status": "error",
				"message": str(len(missing_boxes))
				+ " staged box(es) for "
				+ str(delivery_date)
				+ " have not been loaded yet. Load them before confirming dispatch.",
				"missing_boxes": missing_boxes,
			}
		else:
			ls = frappe.get_doc("Loading Sheet", ls_name)

			# Group loaded boxes by SALES ORDER: one Delivery Note per order.
			# A customer's orders for the same day are NOT merged here --
			# they are billed together later, by selecting the submitted
			# Delivery Notes to consolidate (see roses_invoice.py), so the
			# invoice never mixes orders the user did not choose to combine.
			by_order = {}
			so_cache = {}
			skipped_unstaged = []
			for it in ls.items:
				if on_truck is not None and it.name not in on_truck:
					continue  # another truck's box: its own dispatch takes it
				box_name = it.get("box_label") or it.get("box_label_link")
				if not box_name or not frappe.db.exists("Box Label", box_name):
					continue
				box = frappe.get_doc("Box Label", box_name)
				# Defence in depth: createLoadingEntry already refuses to load
				# an unstaged box, so every box on the sheet should already be
				# staged=1 -- but a box loaded before that check existed, or
				# edited directly, must still not be allowed to reach dispatch
				# having skipped a real pipeline stage.
				if not box.staged or not box.loaded:
					skipped_unstaged.append(box_name)
					continue
				so_name = box.customer_purchase_order
				if not so_name or not frappe.db.exists("Sales Order", so_name):
					continue
				if mine is not None and so_name not in mine:
					continue  # another location's box: its own dispatch takes it
				if so_name not in so_cache:
					so_cache[so_name] = frappe.get_doc("Sales Order", so_name)
				so = so_cache[so_name]
				by_order.setdefault(so.name, []).append((box, so))

			results = []
			for _order_name, box_so_pairs in by_order.items():
				customer = box_so_pairs[0][1].customer
				# Aggregate box contents by (Sales Order, variety, length, mix).
				var = {}
				total_boxes = 0
				orders_seen = set()
				for box, so in box_so_pairs:
					total_boxes = total_boxes + 1
					orders_seen.add(so.name)
					for bi in box.box_item:
						v = bi.variety
						size_digits = "".join([c for c in str(bi.uom or "") if c.isdigit()])
						bunch_size = int(size_digits) if size_digits else 1
						stems = (bi.qty or 0) * bunch_size
						# By length too: an order asks for one variety at several
						# lengths, each its own Sales Order line.
						# And by mix: one variety can sit in two mixes and again in a
						# straight box of the same order, each its own order line with
						# its own real box count.
						key = (so.name, v, bi.length or "", box.get("mix_name") or "")
						d = var.setdefault(
							key,
							{
								"stems": 0,
								"boxes": 0,
								"length": bi.length,
								"source_farm": bi.source_farm,
							},
						)
						d["stems"] = d["stems"] + stems
						d["boxes"] = d["boxes"] + 1

				first_so = box_so_pairs[0][1]

				# One draft Delivery Note per (Sales Order, delivery date).
				# Scoped by custom_delivery_date
				# (the Loading Sheet's planned delivery day), NOT
				# posting_date: posting_date is when stock actually left
				# (today, when this dispatch is built/submitted) -- setting
				# it to the future delivery_date instead used to make
				# set_missing_values()/the stock ledger silently reset it
				# back to today anyway (a stock transaction can't post to
				# the future), so the (customer, posting_date) lookup below
				# never matched the doc it had just written, and every
				# re-run created a fresh Delivery Note instead of updating
				# the existing draft.
				dn_filters = {"customer": customer, "custom_delivery_date": delivery_date, "docstatus": 0}
				if location:
					# Per location: a customer served from both locations the same day gets
					# one Delivery Note from each, never one location rewriting the other's.
					dn_filters["farm"] = first_so.get("farm")
				if vehicle:
					# Per truck: a customer split over two trucks gets one from each.
					dn_filters["vehicle_no"] = vehicle
				# The order itself: only a draft already built for THIS order is
				# rebuilt, never another order's of the same customer.
				drafts_of_order = frappe.get_all(
					"Delivery Note Item",
					filters={
						"against_sales_order": first_so.name,
						"parenttype": "Delivery Note",
						"docstatus": 0,
					},
					pluck="parent",
				)
				existing = (
					frappe.get_all(
						"Delivery Note", filters=dict(dn_filters, name=["in", drafts_of_order]), pluck="name"
					)
					if drafts_of_order
					else []
				)
				if existing:
					dn = frappe.get_doc("Delivery Note", existing[0])
					dn.set("items", [])
					action = "updated"
				else:
					dn = frappe.new_doc("Delivery Note")
					action = "created"

				dn.customer = customer
				dn.company = first_so.company
				dn.posting_date = frappe.utils.today()
				if vehicle:
					dn.vehicle_no = vehicle
				dn.custom_delivery_date = delivery_date
				if dn.meta.get_field("custom_shipment_date"):
					# The order's flight date: invoices are consolidated per customer per shipment date.
					dn.custom_shipment_date = first_so.get("custom_shipment_date") or delivery_date
				dn.currency = first_so.currency
				dn.selling_price_list = first_so.selling_price_list
				dn.business_unit = "Roses"
				dn.farm = first_so.get("farm")
				dn.po_no = first_so.get("po_no")

				farm_codes = {}
				for so_name, v, d, soi in split_over_order_lines(var, so_cache):
					so = so_cache[so_name]
					rate = soi.rate if soi else 0
					# soi.warehouse is the farm's Receiving Cold Store (the
					# Sales Order's own source, not a delivery target -- see
					# spec_autofill.build_spec_rows / stock_movement.py).
					# By the time a Delivery Note is built, real stock has
					# already walked the full SO Warehouse Mapping chain past
					# Graded Sold -- Sold (allocation) -> Packing (issuing) ->
					# Dispatch (staging) -> Loading (a box scanned onto the
					# truck) -- so the Delivery Note must deduct from the
					# LAST stage, Delivery Truck, resolved via the same
					# mapping-driven routing stock_movement.py's other events
					# use (stage_warehouse falls back to `source` itself when
					# a farm has no mapped route at all, same as every other
					# caller of this function -- no hardcoded warehouse name
					# stands in for a missing mapping).
					warehouse = None
					if soi and soi.warehouse:
						warehouse = stock_movement.stage_warehouse(
							soi.warehouse, "Roses", stage=stock_movement.LAST_STAGE
						)
					# Item rows built by hand here never go through the Desk
					# form's own item-picker JS (the only place that
					# normally resolves these), and Delivery Note's
					# controller validate() doesn't re-derive them either --
					# confirmed empirically: dn.set_missing_values() left
					# both blank, which then makes make_gl_entries() throw
					# "Expense Account not set". Resolve the same
					# real cascade ERPNext's own get_default_expense_account
					# uses (Item -> Item Group -> Company), and take
					# cost_center from the destination warehouse's own
					# custom_cost_center -- the same "cost centre lives on
					# the warehouse" rule stock_entry_cost_center.py already
					# applies everywhere else in this pipeline.
					ig = frappe.db.get_value("Item", v, "item_group") or ""
					expense_account = (
						frappe.db.get_value(
							"Item Default",
							{"parent": v, "parenttype": "Item", "company": so.company},
							"default_cogs_account",
						)
						or frappe.db.get_value(
							"Item Default",
							{"parent": ig, "parenttype": "Item Group", "company": so.company},
							"default_cogs_account",
						)
						or frappe.get_cached_value("Company", so.company, "default_expense_account")
					)
					cost_center = frappe.db.get_value("Warehouse", warehouse, "custom_cost_center")
					# HS code is the item's own Customs Tariff Number (dried / dyed stems share an
					# Item Group with fresh ones); crop is Std Rose / Spr Rose, else the parent group.
					hsc = hs_code(v, ig)
					crop = crop_name(ig)
					stems = d["stems"]
					boxes_ct = d["boxes"]
					# The farm code is the one of the farm these stems came from (a mix or an order
					# can be packed from several), "X_TRACE" when that farm has none; the order's
					# own farm only when no source farm was recorded.
					src_farm = d.get("source_farm")
					if src_farm:
						if src_farm not in farm_codes:
							farm_codes[src_farm] = (
								frappe.db.get_value("Farm", src_farm, "farm_code") or "X_TRACE"
							)
						farm_code = farm_codes[src_farm]
					else:
						farm_code = (
							frappe.db.get_value("Farm", so.get("farm"), "farm_code") if so.get("farm") else ""
						)
					# uom/conversion_factor must match the referenced Sales
					# Order Item's OWN values exactly -- now that so_detail
					# is a real link (see below), ERPNext's own
					# validate_with_previous_doc enforces item_code/uom/
					# conversion_factor equality against it and throws
					# "Incorrect value in row N: UOM must be equal to
					# '<so uom>'" otherwise. The order was placed in bunches
					# (e.g. "Bunch (15)"), not stems, so qty here is bunches
					# too; stock_qty (real stems moved) is still qty *
					# conversion_factor, computed by the framework as usual.
					from upande_packhouse.sales_order_engine import _uom_factor

					uom = (soi.uom if soi else None) or "Stems"
					conversion_factor = (soi.conversion_factor if soi else None) or _uom_factor(uom) or 1
					dn.append(
						"items",
						{
							"item_code": v,
							"qty": stems / conversion_factor if conversion_factor else stems,
							"uom": uom,
							"conversion_factor": conversion_factor,
							"rate": rate,
							"warehouse": warehouse,
							"expense_account": expense_account,
							"cost_center": cost_center,
							# Native Sales Order linkage (ERPNext's own
							# against_sales_order/so_detail) -- previously only
							# a custom header field, which native "% delivered"
							# tracking on the Sales Order never recognised at
							# all since this DN was never built via the
							# standard make_delivery_note(so_name) mapper.
							"against_sales_order": so_name,
							"so_detail": soi.name if soi else None,
							"custom_length": d["length"],
							"custom_total_boxes": boxes_ct,
							"custom_total_stems": stems,
							"custom_stems_per_box": (stems / boxes_ct) if boxes_ct else 0,
							"custom_source_farm": d["source_farm"],
							"custom_farm_codes": farm_code,
							"custom_hsc": hsc,
							"custom_crop_type": crop,
							# Per-order dispatch data -- used to live on the DN
							# header (custom_so/consignee/delivery_point/freight/
							# transport_mode/brn_ref/truck_details), meaningless
							# there once one DN can span several orders. See
							# custom/delivery_note_item.json.
							"custom_consignee": so.get("custom_consignee"),
							"custom_delivery_point": so.get("custom_delivery_point"),
							"custom_freight": so.get("custom_shipping_agent"),
							"custom_transport_mode": so.get("custom_mode_of_transport"),
							"custom_brn_ref": so.get("custom_s_number"),
							"custom_truck_details": so.get("custom_truck_details"),
						},
					)

				dn.flags.ignore_permissions = True
				dn.flags.ignore_mandatory = True
				# Item rows were built here by hand (item_code/qty/rate/
				# warehouse/custom_* only) -- none of the standard selling
				# defaults (expense_account, income_account, cost_center)
				# ever got attached, since those normally only get set by
				# the Desk form's own item-picker JS. Without them the
				# Delivery Note still inserts fine as a draft but its
				# on_submit -> make_gl_entries always throws "Expense
				# Account not set", so submitting one built this way was
				# never actually possible. set_missing_values() is
				# SellingController's own standard defaulting pass (Item ->
				# Item Group -> Company cascade) -- the same one the Desk
				# form relies on -- so this fills the same real per-row
				# accounts a manually-entered Delivery Note would get.
				dn.set_missing_values()
				if action == "updated":
					# NOT insert(): Document.insert() forces __islocal=True
					# and regenerates the name from the naming series
					# regardless of whether this doc already has a real one
					# -- calling it on an already-existing, get_doc()-loaded
					# draft silently created a SECOND Delivery Note instead
					# of updating the first one (confirmed against
					# frappe/model/document.py's insert()). save() is the
					# correct call for an already-existing document.
					dn.save(ignore_permissions=True)
				else:
					dn.insert(ignore_permissions=True)

				# Stamp the Delivery Note back onto every Box Label that fed
				# into it -- the only link recorded before this was the
				# reverse of customer_purchase_order (a Data field storing
				# the Sales Order name, not the Delivery Note), so there was
				# previously no way to go from a physical box to the
				# Delivery Note it shipped on at all. db_set: this is a
				# system-managed, read_only field (box_label.json), not
				# something a full box.save() cycle should be re-validating.
				for box, _so in box_so_pairs:
					if box.delivery_note != dn.name:
						box.db_set("delivery_note", dn.name, update_modified=False)

				results.append(
					{
						"delivery_note": dn.name,
						"action": action,
						"customer": customer,
						"sales_orders": sorted(orders_seen),
						"boxes": total_boxes,
					}
				)

			# Confirming dispatch is a one-time action, not a resave: record the
			# truck's seal number and mark the sheet Departed so a repeat call
			# for this date is refused above (see the Departed check at the top)
			# rather than silently rebuilding these Delivery Notes again.
			ls.seal_number = seal_number
			if location:
				gone = {"seal": seal_number, "at": str(frappe.utils.now()), "by": frappe.session.user}
				if vehicle:
					departures[truck_key(location, vehicle)] = dict(gone, vehicle=vehicle)
					# The location has gone once every truck it planned or loaded has.
					left = [t for t in dispatch_trucks(delivery_date, location) if t["vehicle"] != vehicle]
					if all(departures.get(truck_key(location, t["vehicle"])) for t in left):
						departures[location] = gone
				else:
					departures[location] = gone
				ls.location_departures = json.dumps(departures)
				# Departed once every location with a Loading Plan that day has gone.
				planned = set(
					frappe.get_all("Loading Plan", filters={"delivery_date": delivery_date}, pluck="location")
				) - {None, ""}
				if planned <= set(departures):
					ls.status = "Departed"
			else:
				ls.status = "Departed"
			ls.save(ignore_permissions=True)

			frappe.db.commit()

			# Reflect what actually happened -- this used to always say
			# "Built N delivery note(s)" regardless of whether each one was a
			# fresh insert or an update to an existing draft, so pressing the
			# button a second time (the normal case: boxes keep loading
			# through the day) looked identical to the very first press.
			created_count = sum(1 for r in results if r["action"] == "created")
			updated_count = sum(1 for r in results if r["action"] == "updated")
			parts = []
			if created_count:
				parts.append(f"created {created_count}")
			if updated_count:
				parts.append(f"updated {updated_count}")
			summary = " and ".join(parts) if parts else "processed 0"
			message = f"{summary[0].upper()}{summary[1:]} delivery note(s) for {delivery_date}" + (
				f" ({location})" if location else ""
			)
			if skipped_unstaged:
				message += ". Skipped {0} box(es) not staged: {1}".format(
					len(skipped_unstaged), ", ".join(skipped_unstaged)
				)

			frappe.response["message"] = {
				"status": "success",
				"message": message,
				"delivery_notes": results,
				"skipped_unstaged": skipped_unstaged,
				"seal_number": seal_number,
				"dispatched": True,
			}
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error("createOrUpdateDispatch (DN) error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


def _throw_if_pack_blocked(opl_name):
	team, seq, blockers = _schedule_blockers(opl_name, "pack")
	if blockers:
		frappe.throw(
			_(
				"Schedule order for team {0}: pack #{1} first. #{1} isn't fully packed yet, so #{2} can't be packed before it."
			).format(team, min(blockers), seq),
			title=_("Packing order"),
		)


@frappe.whitelist()
def createOrUpdateFarmPackList():
	try:
		# Get incoming JSON payload
		data = frappe.request.get_json()
		frappe.log_error("Packing payload", data)

		# Extract values from JSON
		sale_order_id = data.get("custom_sales_order")
		customer_id = data.get("custom_customer")
		user_farm = data.get("custom_farm")
		# The app sometimes sends a warehouse (e.g. "Kapkolia Receiving Cold
		# Store - UFL") where a Farm is expected. Resolve it to the real Farm
		# via the warehouse's custom_farm so the Farm Pack List link is valid.
		if user_farm and not frappe.db.exists("Farm", user_farm):
			_resolved = frappe.db.get_value("Warehouse", user_farm, "custom_farm")
			if _resolved:
				user_farm = _resolved
		order_pick_list_id = data.get("custom_order_pick_list")
		items = data.get("items")

		if not sale_order_id:
			frappe.throw(_("Sale Order ID is required"))
		_throw_if_pack_blocked(order_pick_list_id)

		if isinstance(items, str):
			import json

			items = json.loads(items)

		if not items or not isinstance(items, list):
			frappe.throw(_("Invalid or missing item list"))
		# Progressive Issuing: a draft pick list packs only its complete boxes
		from upande_packhouse import progressive

		progressive.throw_if_box_not_ready(
			order_pick_list_id, [i.get("box_id") for i in items if isinstance(i, dict)]
		)

		# One pack of a pick list at a time: a resend or a second packer waits here for the first to finish, and
		# what is read below (packed so far, the pack list) is read after it, never from an older snapshot.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- nothing of this request written yet
		frappe.db.sql("SELECT name FROM `tabOrder Pick List` WHERE name = %s FOR UPDATE", order_pick_list_id)
		# A scan resent after it was recorded (the app retries when it hears nothing back) is answered with
		# what was recorded, not packed again: the same pick list and the same items within the app's retry
		# window (a packer packing the same bunches again a minute later packs them), or the same request id
		# when the app sends one.
		import hashlib
		import json as _json

		scan_key = (
			"upande_pack_scan:"
			+ hashlib.sha1(
				(
					str(data.get("client_request_id") or "")
					or _json.dumps({"opl": order_pick_list_id, "items": items}, sort_keys=True, default=str)
				).encode()
			).hexdigest()
		)
		recorded = frappe.cache().get_value(scan_key)
		if recorded:
			frappe.response["data"] = {
				**recorded,
				"status": "already_recorded",
				"message": _("This scan was already recorded: nothing was packed twice."),
			}
			return

		# Get the Order Pick List to fetch correct warehouse
		order_pick_list = frappe.get_doc("Order Pick List", order_pick_list_id)

		processed_items = []
		already_packed_bunches = []
		seen_bunches = set()

		for idx, entry in enumerate(items):
			item_code = entry.get("item_code")
			bunch_uom = entry.get("bunch_uom")
			bunch_id = entry.get("bunch_id")  # Will be None for standard roses
			# a spray bunch scanned twice in one send is packed once
			if bunch_id:
				if bunch_id.lower() in seen_bunches:
					continue
				seen_bunches.add(bunch_id.lower())
			stem_length = entry.get("custom_stem_length")
			box_id = entry.get("box_id") or "1"
			bunch_qty = entry.get("bunch_qty") or 1

			# bunch_id is NOT required for standard roses (manual entry). The
			# length is only required up front for those -- a scanned bunch gets
			# its length from its grading entry / pick row below.
			if not item_code or not bunch_uom:
				continue
			if not stem_length and not bunch_id:
				continue

			# === Only validate bunch grading for spray roses (when bunch_id exists) ===
			if bunch_id:
				grading_stock_entry = frappe.get_all(
					"Stock Entry",
					fields=BUNCH_GRADING_FIELDS,
					filters={"custom_bunch_id": bunch_id},
					limit=1,
				)

				if not grading_stock_entry:
					frappe.throw(
						_(
							"This bunch has not been graded in the system. Perform the grading scan on it to enable packing"
						)
					)

				if grading_stock_entry[0].get("custom_scanned_packing") == 1:
					already_packed_bunches.append(
						{
							"bunch_id": bunch_id,
							"item_code": item_code,
							"stem_length": stem_length,
							"box_id": box_id,
						}
					)
					continue

				# Pack the bunch at what the ORDER asked for, not at what its QR
				# label says, whenever this pick list took the bunch's own bucket
				# down to a shorter length. The label never changes, so refusing
				# the scan over that difference would make every downgraded
				# bucket unpackable. An upgrade is still refused -- there is no
				# way to pack a 50cm bunch into a 60cm line.
				target_length, target_detail = _bunch_packing_target(
					grading_stock_entry[0], opl_name=order_pick_list_id
				)
				if target_length:
					stem_length = target_length
				elif target_detail.get("upgrade_only"):
					wanted = ", ".join(
						sorted({c["target"] for c in target_detail["candidates"] if c.get("target")})
					)
					frappe.throw(
						_(
							"Stem length mismatch: bunch {0} is graded {1} but {2} needs {3}. "
							"A bunch can be packed into a shorter length, never a longer one."
						).format(
							bunch_id,
							target_detail.get("graded_stem_length") or "?",
							order_pick_list_id,
							wanted or "?",
						)
					)

			if not stem_length:
				continue

			# Resolve the pick row this bunch came from. Exact length first; a
			# downgraded bunch now carries the ORDER's length while its pick row
			# still carries the bucket's graded length, so fall back to variety +
			# bunch UOM before the whole-OPL default -- that default is row 1's
			# warehouse, which is simply wrong on a pick list spanning farms.
			source_warehouse = None
			for location in order_pick_list.table_ytkc:
				if (
					location.item_code == item_code
					and location.get("stem_length") == stem_length
					and location.uom == bunch_uom
				):
					source_warehouse = location.source_warehouse
					break

			if not source_warehouse:
				for location in order_pick_list.table_ytkc:
					if location.item_code == item_code and location.uom == bunch_uom:
						source_warehouse = location.source_warehouse
						break

			if not source_warehouse and order_pick_list.table_ytkc:
				source_warehouse = order_pick_list.table_ytkc[0].source_warehouse

			try:
				stems_per_bunch = int(bunch_uom.split("(")[1].split(")")[0])
			except (IndexError, ValueError, AttributeError):
				# UOM without a "(N)" bunch size (e.g. "Stems") = 1 stem per unit.
				stems_per_bunch = 1

			# For standard roses: bunch_qty comes from frontend, stems = qty * stems_per_bunch
			# For spray roses: bunch_qty = 1, stems = stems_per_bunch
			number_of_stems = stems_per_bunch * bunch_qty

			item_entry = {
				"doctype": "pack_list_item",
				"item_code": item_code,
				"bunch_uom": bunch_uom,
				"bunch_qty": bunch_qty,
				"source_warehouse": source_warehouse,
				"sales_order": sale_order_id,
				"customer": customer_id,
				"stock_qty": number_of_stems,
				"stem_length": stem_length,
				"box_id": box_id,
				"bunch_id": bunch_id,
			}
			processed_items.append(item_entry)

		if already_packed_bunches and not processed_items:
			bunch_list = ", ".join([b["bunch_id"] for b in already_packed_bunches])
			frappe.throw(_(f"All scanned bunches have already been packed: {bunch_list}"))

		if not processed_items:
			frappe.throw(_("No valid entries to process"))

		# =========================================================
		# OVER-PACK GUARD (authoritative server-side backstop)
		# Rejects writes that would exceed (a) the ordered quantity per
		# variety, or (b) a box's packrate. The app enforces these too;
		# this protects against any client/API that doesn't.
		# =========================================================
		def guard_int(v):
			try:
				return int(float(v))
			except (ValueError, TypeError):
				return 0

		def ordered_stems_of(it):
			# custom_ordered_quantity is the confirmed/ordered stems when set, but
			# it is frequently left at 0 (unpopulated). Treat 0/blank as "unset"
			# and fall back to the line's real ordered stems (qty x conversion),
			# otherwise the over-pack guard blocks packing the whole order.
			oq = it.get("custom_ordered_quantity")
			try:
				oq = float(oq) if oq not in (None, "") else 0
			except (ValueError, TypeError):
				oq = 0
			if oq:
				return oq
			return (it.get("qty") or 0) * (it.get("conversion_factor") or 1)

		# Match the SO lines THIS OPL covers — by the exact Sales Order Item its
		# rows reference when available, else by item_code (older OPLs).
		opl_so_item_names = set()
		opl_item_codes = set()
		for loc in order_pick_list.table_ytkc:
			if loc.get("custom_sale_order_item"):
				opl_so_item_names.add(loc.get("custom_sale_order_item"))
			if loc.item_code:
				opl_item_codes.add(loc.item_code)

		guard_so = frappe.get_doc("Sales Order", sale_order_id)
		# Keyed by (item_code, stem_length) everywhere below, not item_code
		# alone. A single variety can be ordered at more than one length in
		# the same order (Spray Roses graded at multiple lengths in one
		# bucket is the normal case, not an edge case) -- keying by
		# item_code only made the ordered-quantity cap the SUM of every
		# length's target and let one length's box packing silently eat
		# into another length's allowance without ever tripping the guard,
		# since the combined total could still look "not yet over".
		ordered_by_item = {}
		packrate_by_item = {}
		for soi in guard_so.items:
			if opl_so_item_names:
				if soi.name not in opl_so_item_names:
					continue
			elif soi.item_code not in opl_item_codes:
				continue
			guard_key = (soi.item_code, soi.get("custom_length") or "")
			ordered_by_item[guard_key] = ordered_by_item.get(guard_key, 0) + ordered_stems_of(soi)
			# Mixed box/bunch lines keep their stems-per-box in
			# custom_packrate_mixed_box, not custom_packrate (see
			# sales_order_engine._line_packrate) -- this used to only ever
			# read custom_packrate, so packrate_by_item was never populated
			# for a mixed line and the box-capacity guard below silently
			# no-op'd for every mixed order (straight boxes were protected,
			# mixed ones could be packed with unlimited stems into one box).
			if soi.get("custom_mixed_box") or soi.get("custom_mixed_bunch"):
				pr = guard_int(soi.get("custom_packrate_mixed_box"))
			else:
				pr = guard_int(soi.get("custom_packrate"))
			if pr and guard_key not in packrate_by_item:
				packrate_by_item[guard_key] = pr

		# A Packing Guide packs whole boxes of its group: a mixed box or bunch spec released over
		# several pick lists lists every line of the box on each of them, so the caps come from the
		# guide's boxes and from what is packed on every pick list sharing those lines.
		guide_plan = _pack_guide_plan(order_pick_list, sale_order_id)
		box_cap_by_item = {}
		guard_opls = [order_pick_list_id]
		if guide_plan:
			ordered_by_item, packrate_by_item, box_cap_by_item, guard_opls = guide_plan

		# Stems already packed.
		existing_total_by_item = {}
		existing_by_item_box = {}
		for r in frappe.get_all(
			"Farm Packlist Item",
			filters={
				"parenttype": "Farm Pack List",
				"parent": (
					"in",
					frappe.get_all(
						"Farm Pack List", filters={"order_pick_list": ("in", guard_opls)}, pluck="name"
					)
					or [""],
				),
			},
			fields=["item_code", "stem_length", "box_id", "stock_qty"],
		):
			st = r.stock_qty or 0
			guard_key = (r.item_code, r.stem_length or "")
			existing_total_by_item[guard_key] = existing_total_by_item.get(guard_key, 0) + st
			bx = str(r.box_id or "1")
			existing_by_item_box[(guard_key, bx)] = existing_by_item_box.get((guard_key, bx), 0) + st

		# Stems arriving in this request.
		incoming_total_by_item = {}
		incoming_by_item_box = {}
		for it in processed_items:
			st = it.get("stock_qty") or 0
			guard_key = (it.get("item_code"), it.get("stem_length") or "")
			bx = str(it.get("box_id") or "1")
			incoming_total_by_item[guard_key] = incoming_total_by_item.get(guard_key, 0) + st
			incoming_by_item_box[(guard_key, bx)] = incoming_by_item_box.get((guard_key, bx), 0) + st

		# (a) Ordered-quantity cap per variety+length.
		for guard_key, inc in incoming_total_by_item.items():
			ic, length = guard_key
			ordered = ordered_by_item.get(guard_key)
			if ordered is None:
				continue
			already = existing_total_by_item.get(guard_key, 0)
			if already + inc > ordered:
				allowed = max(0, int(ordered - already))
				frappe.throw(
					_(
						f"Over-pack blocked for {ic} ({length}): {int(ordered)} stems ordered, "
						f"{int(already)} already packed - only {allowed} more allowed."
					)
				)

		# (b) Box-capacity cap per variety+length per box (where a packrate is set).
		for (guard_key, bx), inc in incoming_by_item_box.items():
			ic, length = guard_key
			cap = box_cap_by_item.get((guard_key, bx)) or packrate_by_item.get(guard_key)
			if not cap:
				continue
			already = existing_by_item_box.get((guard_key, bx), 0)
			if already + inc > cap:
				allowed = max(0, int(cap - already))
				frappe.throw(
					_(
						f"Over-pack blocked: box {bx} for {ic} ({length}) holds {int(cap)} stems "
						f"({int(already)} already in it, only {allowed} more allowed). Use another box."
					)
				)

		# (c) Issued cap: an order sent to packing before all of it was issued packs the full
		# boxes its issued buckets fill; more opens up as replacements are issued.
		issued_cap_error = _issued_cap_error(
			order_pick_list_id,
			flt(
				frappe.db.sql(
					"""SELECT SUM(i.stock_qty) FROM `tabFarm Packlist Item` i
					JOIN `tabFarm Pack List` f ON f.name = i.parent
					WHERE f.order_pick_list = %s AND f.docstatus < 2""",
					order_pick_list_id,
				)[0][0]
			),
			sum(incoming_total_by_item.values()),
		)
		if issued_cap_error:
			frappe.throw(issued_cap_error, exc=IssuedCapError, title=_("Not issued yet"))
		# ===== END OVER-PACK GUARD =====

		existing_doc = frappe.get_all(
			"Farm Pack List",
			filters={
				"order_pick_list": order_pick_list_id
			},  # one Farm Pack List per OPL (name is per-OPL); farm/SO can differ across buckets
			fields=["name", "docstatus"],
			order_by="docstatus asc",
			limit=1,
		)
		if existing_doc and existing_doc[0].docstatus == 1:
			frappe.throw(
				_(
					"{0} is fully packed: its pack list {1} is submitted. Nothing more can be packed on it."
				).format(order_pick_list_id, existing_doc[0].name),
				title=_("Already packed"),
			)

		if existing_doc:
			doc = frappe.get_doc("Farm Pack List", existing_doc[0].name)

			# Group incoming items
			grouped_incoming = {}
			for item in processed_items:
				key = (item["item_code"], item["stem_length"], item["bunch_uom"], item["box_id"])
				if key not in grouped_incoming:
					grouped_incoming[key] = {
						"bunch_qty": 0,
						"stock_qty": 0,
						"source_warehouse": item["source_warehouse"],
					}
				current_qty = grouped_incoming[key]["bunch_qty"]
				current_stems = grouped_incoming[key]["stock_qty"]
				grouped_incoming[key]["bunch_qty"] = current_qty + item["bunch_qty"]
				grouped_incoming[key]["stock_qty"] = current_stems + item["stock_qty"]

			# Update existing rows
			for key_tuple, vals in grouped_incoming.items():
				item_code = key_tuple[0]
				stem_length = key_tuple[1]
				bunch_uom = key_tuple[2]
				box_id = key_tuple[3]

				matched = False
				for row in doc.pack_list_item:
					if (
						row.item_code == item_code
						and row.stem_length == stem_length
						and row.bunch_uom == bunch_uom
						and str(row.box_id or "") == str(box_id)
					):
						row.bunch_qty = (row.bunch_qty or 0) + vals["bunch_qty"]
						row.stock_qty = (row.stock_qty or 0) + vals["stock_qty"]
						matched = True
						break

				if not matched:
					doc.append(
						"pack_list_item",
						{
							"item_code": item_code,
							"bunch_uom": bunch_uom,
							"bunch_qty": vals["bunch_qty"],
							"source_warehouse": vals["source_warehouse"],
							"sales_order": sale_order_id,
							"customer": customer_id,
							"stock_qty": vals["stock_qty"],
							"stem_length": stem_length,
							"box_id": box_id,
						},
					)

			doc.save()

			# === Only mark Stock Entry for spray roses (items with bunch_id) ===
			for item in processed_items:
				if item.get("bunch_id"):
					stock_entries = frappe.get_all(
						"Stock Entry", filters={"custom_bunch_id": item["bunch_id"]}, limit=1
					)
					if stock_entries:
						se = frappe.get_doc("Stock Entry", stock_entries[0].name)
						se.db_set("custom_scanned_packing", 1)
						se.db_set("custom_opl_scanned", order_pick_list_id)

			frappe.db.commit()

			# Auto-submit + generate Box Labels once every Packing Guide row
			# this Farm Pack List owns is fully packed -- see
			# farm_pack_list.py's docstring. Failure here must never mask a
			# pack that otherwise succeeded, so it's best-effort and logged.
			fpl_submitted, fpl_box_labels = False, None
			try:
				from upande_packhouse.farm_pack_list import sync_and_maybe_submit_fpl

				fpl_submitted, fpl_box_labels = sync_and_maybe_submit_fpl(doc.name)
			except Exception:
				frappe.log_error(title="FPL auto-submit failed", message=frappe.get_traceback())

			response_message = f"Farm Pack List updated with {len(processed_items)} bunch(es) across boxes"
			if already_packed_bunches:
				packed_list = ", ".join([b["bunch_id"] for b in already_packed_bunches])
				response_message += f". Skipped already packed: {packed_list}"
			if fpl_submitted:
				response_message += ". Fully packed -- Farm Pack List submitted and Box Labels generated."

			frappe.response["data"] = {
				"status": "updated",
				"message": response_message,
				"docname": doc.name,
				"already_packed": already_packed_bunches,
				"newly_packed": len(processed_items),
				"fpl_submitted": fpl_submitted,
				"box_labels": fpl_box_labels,
			}

		else:
			# CREATE NEW - Group by box + variety + length + uom
			grouped_items = {}
			for item in processed_items:
				key = (item["item_code"], item["stem_length"], item["bunch_uom"], item["box_id"])
				if key not in grouped_items:
					grouped_items[key] = {
						"doctype": "pack_list_item",
						"item_code": item["item_code"],
						"bunch_uom": item["bunch_uom"],
						"bunch_qty": 0,
						"source_warehouse": item["source_warehouse"],
						"sales_order": sale_order_id,
						"customer": customer_id,
						"stock_qty": 0,
						"stem_length": item["stem_length"],
						"box_id": item["box_id"],
					}
				current_qty = grouped_items[key]["bunch_qty"]
				current_stems = grouped_items[key]["stock_qty"]
				grouped_items[key]["bunch_qty"] = current_qty + item["bunch_qty"]
				grouped_items[key]["stock_qty"] = current_stems + item["stock_qty"]

			aggregated_items = list(grouped_items.values())

			doc = frappe.new_doc("Farm Pack List")
			doc.sales_order = sale_order_id
			doc.customer = customer_id
			doc.farm = user_farm
			doc.order_pick_list = order_pick_list_id

			for item in aggregated_items:
				doc.append("pack_list_item", item)

			doc.insert()

			# === Only mark Stock Entry for spray roses (items with bunch_id) ===
			for item in processed_items:
				if item.get("bunch_id"):
					stock_entries = frappe.get_all(
						"Stock Entry", filters={"custom_bunch_id": item["bunch_id"]}, limit=1
					)
					if stock_entries:
						se = frappe.get_doc("Stock Entry", stock_entries[0].name)
						se.db_set("custom_scanned_packing", 1)
						se.db_set("custom_opl_scanned", order_pick_list_id)

			frappe.db.commit()

			# Auto-submit + generate Box Labels once every Packing Guide row
			# this Farm Pack List owns is fully packed -- see
			# farm_pack_list.py's docstring. Failure here must never mask a
			# pack that otherwise succeeded, so it's best-effort and logged.
			fpl_submitted, fpl_box_labels = False, None
			try:
				from upande_packhouse.farm_pack_list import sync_and_maybe_submit_fpl

				fpl_submitted, fpl_box_labels = sync_and_maybe_submit_fpl(doc.name)
			except Exception:
				frappe.log_error(title="FPL auto-submit failed", message=frappe.get_traceback())

			response_message = f"Farm Pack List created with {len(aggregated_items)} grouped box entries"
			if already_packed_bunches:
				packed_list = ", ".join([b["bunch_id"] for b in already_packed_bunches])
				response_message += f". Skipped already packed: {packed_list}"
			if fpl_submitted:
				response_message += ". Fully packed -- Farm Pack List submitted and Box Labels generated."

			frappe.response["data"] = {
				"status": "created",
				"message": response_message,
				"docname": doc.name,
				"already_packed": already_packed_bunches,
				"newly_packed": len(aggregated_items),
				"fpl_submitted": fpl_submitted,
				"box_labels": fpl_box_labels,
			}

		# recorded: a resend of this scan is answered with this, not packed again
		frappe.cache().set_value(
			scan_key, frappe.response.get("data"), expires_in_sec=600 if data.get("client_request_id") else 45
		)

	except IssuedCapError:
		raise
	except Exception as e:
		frappe.log_error(message=str(e), title="Farm Pack List Packing Error")
		frappe.throw(_("Error processing packing:") + " " + str(e))


@frappe.whitelist()
def getUnderPackReasons():
	"""List the Under Pack Reason master, for the packing app's reason picker."""
	reasons = frappe.get_all(
		"Under Pack Reason",
		fields=["name", "reason", "description"],
		order_by="reason asc",
	)
	frappe.response["data"] = reasons


@frappe.whitelist()
def setPackListBoxUnderPackReason():
	"""Save an Under Pack Reason against a box on the Farm Pack List for one
	OPL. Stored on every Farm Packlist Item row already packed for that
	box_id -- there is nothing to attach it to until at least one bunch/qty
	has been packed into the box.
	"""
	try:
		data = frappe.request.get_json()
		order_pick_list_id = data.get("order_pick_list") or data.get("custom_order_pick_list")
		box_id = str(data.get("box_id") or "1")
		reason = (data.get("reason") or data.get("under_pack_reason") or "").strip()

		if not order_pick_list_id:
			frappe.throw(_("Order Pick List is required"))
		if not reason:
			frappe.throw(_("Reason is required"))
		if not frappe.db.exists("Under Pack Reason", reason):
			frappe.throw(_("Unknown Under Pack Reason: {0}").format(reason))

		fpl_name = frappe.db.get_value("Farm Pack List", {"order_pick_list": order_pick_list_id})
		if not fpl_name:
			frappe.throw(_("Pack at least one item into this box before adding a reason."))

		row_names = frappe.get_all(
			"Farm Packlist Item",
			filters={
				"parent": fpl_name,
				"parenttype": "Farm Pack List",
				"parentfield": "pack_list_item",
				"box_id": box_id,
			},
			pluck="name",
		)
		if not row_names:
			frappe.throw(_("Pack at least one item into this box before adding a reason."))

		for row_name in row_names:
			frappe.db.set_value("Farm Packlist Item", row_name, "under_pack_reason", reason)
		frappe.db.commit()

		# Closing this box may be the LAST thing this Farm Pack List was
		# waiting on -- nothing else re-checks completion once packing on an
		# under-packed box has stopped for good, so without this it could sit
		# in draft forever with no Box Label ever generated for ANY of its
		# boxes (confirmed live: FPL-2026-00013 stuck exactly this way).
		from upande_packhouse.farm_pack_list import sync_and_maybe_submit_fpl

		fpl_submitted, fpl_box_labels = sync_and_maybe_submit_fpl(fpl_name)

		frappe.response["data"] = {
			"status": "success",
			"message": f"Reason saved for box {box_id}",
			"docname": fpl_name,
			"rows_updated": len(row_names),
			"fpl_submitted": fpl_submitted,
			"box_labels": fpl_box_labels,
		}
	except Exception as e:
		frappe.log_error(message=str(e), title="Farm Pack List Under Pack Reason Error")
		frappe.throw(_("Error saving reason:") + " " + str(e))


@frappe.whitelist()
def getPackingBypassReasons():
	"""List the Packing Bypass Reason master, for the packing app's bypass picker."""
	reasons = frappe.get_all(
		"Packing Bypass Reason",
		fields=["name", "reason", "description"],
		order_by="reason asc",
	)
	frappe.response["data"] = reasons


def _opl_traceability(order_pick_list_id):
	"""Distinct greenhouse, harvester, and supervisor NAMES (lists) off the
	OPL's own buckets' Harvesting/Grading entries -- a bypassed bunch's own QR
	can't be read (that is the whole reason it's being bypassed), so this
	reports who/where fed this OPL overall rather than the one bunch, the
	same traceability query api/stem_movement.py uses per bucket.

	Greenhouse/harvester come from Harvesting entries only (the field the
	bunch was actually cut in). Supervisor is broader -- whoever was LOGGED
	IN and submitted either the Harvesting or the Grading entry, which is a
	different person from the harvester/grader picked on that entry (those
	are Employee dropdown picks, not the app's own session user).
	"""
	if not frappe.get_meta("Pick List Item").get_field("bucket"):
		return [], [], []
	bucket_ids = frappe.get_all(
		"Pick List Item",
		filters={"parent": order_pick_list_id, "parenttype": "Order Pick List", "bucket": ["is", "set"]},
		pluck="bucket",
	)
	bucket_ids = sorted({b for b in bucket_ids if b})
	if not bucket_ids:
		return [], [], []

	harvest_rows = frappe.get_all(
		"Stock Entry",
		filters={"custom_bucket_id": ["in", bucket_ids], "stock_entry_type": "Harvesting", "docstatus": 1},
		fields=["custom_greenhouse", "custom_harvester", "owner"],
	)
	greenhouses = sorted({r.custom_greenhouse for r in harvest_rows if r.custom_greenhouse})
	harvesters = sorted({r.custom_harvester for r in harvest_rows if r.custom_harvester})

	grading_rows = frappe.get_all(
		"Stock Entry",
		filters={"custom_bucket_id": ["in", bucket_ids], "stock_entry_type": "Grading", "docstatus": 1},
		fields=["owner"],
	)
	supervisors = sorted(
		{r.owner for r in harvest_rows if r.owner} | {r.owner for r in grading_rows if r.owner}
	)
	return greenhouses, harvesters, supervisors


@frappe.whitelist()
def createPackingBypass():
	"""Log a packing bypass: the operator can't scan a bunch (damaged/missing
	QR code, or it was never graded) but still needs to record how many
	bunches had the issue so packing can move on. This ONLY writes the audit
	log -- it does not touch the Farm Pack List/box tally itself, which the
	app still updates the normal way (createOrUpdateFarmPackList), exactly
	as a manually-entered pack would.
	"""
	try:
		data = frappe.request.get_json() or {}
		order_pick_list_id = data.get("order_pick_list")
		box_id = str(data.get("box_id") or "1")
		reason = (data.get("reason") or "").strip()
		bunches = data.get("bunches")

		if not order_pick_list_id:
			frappe.throw(_("Order Pick List is required"))
		if not reason:
			frappe.throw(_("Reason is required"))
		if not frappe.db.exists("Packing Bypass Reason", reason):
			frappe.throw(_("Unknown Packing Bypass Reason: {0}").format(reason))
		try:
			bunches_val = int(bunches)
		except Exception:
			bunches_val = 0
		if bunches_val <= 0:
			frappe.throw(_("Enter a bunches count greater than zero."))

		greenhouses, harvesters, supervisors = _opl_traceability(order_pick_list_id)
		# Derived server-side, not trusted from the client -- the app only
		# knows the pick-list line's WAREHOUSE (a Receiving Cold Store), not
		# a real Farm doctype name, so a client-supplied value would fail
		# this Link field's validation.
		sales_order = frappe.db.get_value("Order Pick List", order_pick_list_id, "sales_order")
		farm = frappe.db.get_value("Sales Order", sales_order, "farm") if sales_order else None

		doc = frappe.new_doc("Packing Bypass Log")
		doc.order_pick_list = order_pick_list_id
		doc.box_id = box_id
		doc.reason = reason
		doc.bunches = bunches_val
		doc.farm = farm
		doc.packed_by = frappe.session.user
		for gh in greenhouses:
			doc.append("greenhouses", {"greenhouse": gh})
		for hv in harvesters:
			doc.append("harvesters", {"harvester": hv})
		for sv in supervisors:
			doc.append("supervisors", {"supervisor": sv})
		doc.insert(ignore_permissions=True)
		frappe.db.commit()

		frappe.response["data"] = {
			"status": "success",
			"message": f"Bypass logged for box {box_id} ({bunches_val} bunch(es)).",
			"docname": doc.name,
		}
	except Exception as e:
		frappe.log_error(message=str(e), title="Packing Bypass Log Error")
		frappe.throw(_("Error logging packing bypass:") + " " + str(e))


def _post_box_leg(box, leg, title):
	"""Run one per-box stock leg (stock_movement.post_stage_to_dispatch) for
	every variety in the box. box_item qty is in
	the box's own bunch-group UOM ("Bunch (15)"), so convert to raw stems the
	same way spec_autofill's rows already do, and aggregate by variety in case
	a mixed box has more than one row for the same one."""
	from upande_packhouse.sales_order_engine import _uom_factor

	stems_by_variety = {}
	for row in box.box_item:
		factor = _uom_factor(row.uom) or 1
		stems_by_variety[row.variety] = stems_by_variety.get(row.variety, 0) + (row.qty or 0) * factor
	for variety, stems in stems_by_variety.items():
		result = leg(
			box_label=box.name,
			item_code=variety,
			qty=stems,
			business_unit="Roses",
			farm=box.farm,
		)
		if not result.get("moved") and result.get("reason"):
			frappe.log_error(
				title=title,
				message=f"box={box.name} variety={variety} farm={box.farm} -- {result.get('reason')}",
			)


def _undo_to(save_point):
	"""Roll a failed best-effort step back to before it, so nothing of it is saved half done. A step that already
	committed has no savepoint left: what it committed stands."""
	try:
		frappe.db.rollback(save_point=save_point)
	except Exception:
		pass


def _no_cross_site_get():
	"""A box scan changes stock: refuse one a browser makes from another site (a link or image elsewhere, opened by
	someone logged in here). The scanner apps send no Sec-Fetch-Site and go through as before."""
	request = getattr(frappe.local, "request", None)
	if (
		request is not None
		and request.method == "GET"
		and (request.headers.get("Sec-Fetch-Site") or "").lower() in ("cross-site", "same-site")
	):
		frappe.throw(_("Scans are sent from the app."), frappe.PermissionError)


def _scan_payload():
	payload = frappe.request.get_json(silent=True) or {}
	if not payload:
		payload = dict(frappe.form_dict)
	return payload


def _box_or_error(box_label_id):
	if not box_label_id:
		frappe.response.update({"status": "error", "message": "'box_label' is required"})
		return None
	if not frappe.db.exists("Box Label", box_label_id):
		frappe.response.update({"status": "error", "message": "Box Label %s does not exist" % box_label_id})
		return None
	return frappe.get_doc("Box Label", box_label_id)


def _stages_for_transfer(box):
	"""The box was packed at a sales farm that sends its boxes to the main one, and has not been received there
	yet: it is staged for the internal transfer, never precooled at its own farm."""
	from upande_packhouse.api.box_transfer import RECEIVED, needs_transfer

	return needs_transfer(box) and box.get("transfer_status") != RECEIVED


@frappe.whitelist()
def createPrecoolingEntry():
	_no_cross_site_get()
	"""Pack -> Stage -> Precool -> Load. `action` "in" puts a staged box into the precooling room, "out" marks it
	precooled. Flags only -- staging already moved its stems to the dispatch cold store on the ledger. Same top-level
	{status: success|duplicate|error, message} shape as createStagingEntry."""
	payload = _scan_payload()
	action = (payload.get("action") or "in").strip().lower()
	box = _box_or_error(payload.get("box_label"))
	if not box:
		return

	if action not in ("in", "out"):
		frappe.response.update({"status": "error", "message": "Unknown precooling action '%s'" % action})
	elif box.loaded or box.delivered:
		frappe.response.update({"status": "error", "message": "Box %s has already been loaded" % box.name})
	elif action == "in" and _stages_for_transfer(box) and box.staged:
		frappe.response.update(
			{"status": "duplicate", "message": "Box %s has already been staged" % box.name}
		)
	elif action == "in" and _stages_for_transfer(box):
		# A sales farm that sends its boxes to the main one does not precool: staging marks the box packed and
		# ready to go on the internal transfer; it is precooled at the main sales farm after it is received.
		from upande_packhouse import stock_movement
		from upande_packhouse.api.box_transfer import main_sales_farm

		box.staged = 1
		box.staged_at = frappe.utils.now_datetime()
		box.save(ignore_permissions=True)
		_post_box_leg(box, stock_movement.post_stage_to_dispatch, "Stage -> Dispatch: nothing moved")
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		frappe.response.update(
			{
				"status": "success",
				"message": "Box %s staged, ready for transfer to %s" % (box.name, main_sales_farm()),
			}
		)
	elif not box.staged:
		# Enforce the pipeline order: Pack -> Stage -> Precool -> Load.
		frappe.response.update(
			{"status": "error", "message": "Box %s must be staged before it goes into precooling" % box.name}
		)
	elif action == "in":
		if box.precooling:
			frappe.response.update(
				{"status": "duplicate", "message": "Box %s is already in precooling" % box.name}
			)
		else:
			box.precooling = 1
			box.precooling_in_at = frappe.utils.now_datetime()
			box.save(ignore_permissions=True)
			# Whitelisted without `methods`, so reachable over GET; frappe rolls
			# back GET writes unless they are committed here.
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
			frappe.response.update({"status": "success", "message": "Box %s in precooling" % box.name})
	elif box.precooled:
		frappe.response.update({"status": "duplicate", "message": "Box %s is already precooled" % box.name})
	elif not box.precooling:
		frappe.response.update(
			{"status": "error", "message": "Box %s has not been put into precooling" % box.name}
		)
	else:
		box.precooled = 1
		box.precooled_at = frappe.utils.now_datetime()
		box.save(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		frappe.response.update({"status": "success", "message": "Box %s precooled" % box.name})


@frappe.whitelist()
def fetchPrecoolingSummary(delivery_date: str | None = None, station: str | None = None):
	"""Box counts for one delivery date (default tomorrow, like the loading
	screens), per Sales Order and in total: packed = every Box Label;
	awaiting = packed, not yet staged; staged = staged, not yet in precooling;
	in_precooling = in the room now; precooled = out of precooling (or loaded).
	`station` (the device's farm) keeps it to the boxes at its sales farm: packed
	there, or received there from another sales farm."""
	delivery_date = delivery_date or frappe.utils.add_days(frappe.utils.nowdate(), 1)
	station = (station or "").strip()
	farm = (_station_sales_farm() or station) if station else ""
	boxes = frappe.db.sql(
		"""
		SELECT bl.farm, bl.transfer_status, bl.transfer_to,
			so.name AS sales_order, so.customer, so.custom_delivery_point AS delivery_point,
			IFNULL(bl.precooling, 0) AS precooling, IFNULL(bl.precooled, 0) AS precooled,
			IFNULL(bl.staged, 0) AS staged, IFNULL(bl.loaded, 0) AS loaded
		FROM `tabBox Label` bl
		JOIN `tabSales Order` so ON so.name = bl.customer_purchase_order
		WHERE so.delivery_date = %(d)s AND so.docstatus = 1
		ORDER BY so.customer, so.name
		""",
		{"d": delivery_date},
		as_dict=True,
	)
	keys = ("packed", "awaiting", "in_precooling", "precooled", "staged")
	by_order = {}
	for b in boxes:
		if farm and _box_station(b) != farm:
			continue
		o = by_order.setdefault(
			b.sales_order,
			{
				"sales_order": b.sales_order,
				"customer": b.customer,
				"delivery_point": b.delivery_point,
				**{k: 0 for k in keys},
			},
		)
		o["packed"] += 1
		if b.precooled or b.loaded:
			o["precooled"] += 1
		elif b.precooling:
			o["in_precooling"] += 1
		elif b.staged:
			o["staged"] += 1
		else:
			o["awaiting"] += 1
	orders = list(by_order.values())
	totals = {k: sum(o[k] for o in orders) for k in keys}
	return {"delivery_date": delivery_date, "station": farm, "totals": totals, "orders": orders}


@frappe.whitelist()
def fetchColdstoreBoxes(location: str | None = None, station: str | None = None):
	"""Boxes staged in the dispatch coldstore and not yet loaded, for orders delivering
	today or later, grouped by drop-off (delivery) point: each box with the spot it was
	scanned to and when it got there. `location` (Ravine / Karen, else the caller's
	station) keeps it to that location's own orders; `station` (the device's sales farm)
	to the boxes at that farm: packed there, or received there from another sales farm."""
	station = (station or "").strip()
	location = (location or "").strip() or (_station_location() or "")
	today = frappe.utils.nowdate()
	rows = frappe.db.sql(
		"""
		SELECT bl.name, bl.box_number, bl.customer, bl.staging_location, bl.delivery_point,
			bl.farm, bl.transfer_status, bl.transfer_to,
			bl.customer_purchase_order AS sales_order, so.delivery_date,
			COALESCE(bl.staged_at, bl.precooled_at, bl.modified) AS since
		FROM `tabBox Label` bl
		JOIN `tabSales Order` so ON so.name = bl.customer_purchase_order
		WHERE bl.staged = 1 AND IFNULL(bl.loaded, 0) = 0
			AND so.docstatus = 1 AND so.delivery_date >= %(today)s
		ORDER BY since ASC
		""",
		{"today": today},
		as_dict=True,
	)
	if location:
		mine = set()
		for d in {r.delivery_date for r in rows}:
			mine |= location_sales_orders(d, location)
		rows = [r for r in rows if r.sales_order in mine]
	if station:
		station = _sales_farm_of(station) or station
		rows = [r for r in rows if _box_station(r) == station]
	groups = {}
	for r in rows:
		dp = r.delivery_point or ""
		groups.setdefault(dp, []).append(
			{
				"box_label": r.name,
				"box_number": r.box_number or 0,
				"customer": r.customer or "",
				"sales_order": r.sales_order,
				"delivery_date": str(r.delivery_date),
				"staging_location": r.staging_location or "",
				"since": str(r.since) if r.since else "",
			}
		)
	return {
		"location": location,
		"station": station,
		"now": str(frappe.utils.now_datetime()),
		"total": len(rows),
		"delivery_points": [
			{"delivery_point": dp, "boxes": boxes}
			for dp, boxes in sorted(groups.items(), key=lambda g: (g[0] == "", g[0]))
		],
	}


@frappe.whitelist()
def createStagingEntry():
	_no_cross_site_get()
	payload = frappe.request.get_json()
	frappe.log_error("Staging Payload", payload)
	if not payload:
		frappe.response.update({"status": "error", "message": "No JSON payload received"})
	else:
		location = payload.get("location")
		box = _box_or_error(payload.get("box_label"))

		if box:
			if box.staged == 1:
				frappe.response.update(
					{"status": "duplicate", "message": "Box %s has already been staged" % box.name}
				)
			elif _stages_for_transfer(box):
				from upande_packhouse.api.box_transfer import main_sales_farm

				frappe.response.update(
					{
						"status": "error",
						"message": "Box %s is precooled at %s: stage it and send it on the internal transfer"
						% (box.name, main_sales_farm()),
					}
				)
			else:
				# Pack -> Stage -> Precool -> Load: a packed box is staged (location scan, then box scan), then
				# goes into precooling (createPrecoolingEntry).
				box.staged = 1
				# When it reached the spot: the coldstore list counts its time there from this.
				box.staged_at = frappe.utils.now_datetime()
				# Record WHERE the box was staged in the dispatch coldstore
				# (QR that maps to a physical place). Optional for older callers.
				if location:
					box.staging_location = location
				box.save(ignore_permissions=True)

				# Packhouse -> Dispatch Cold Store. Box-level
				# (custom_box_label), not bucket-level -- by this point several
				# buckets' stems have already been combined into this one box.
				from upande_packhouse import stock_movement

				# A box received from another sales farm is in the main one's dispatch cold room
				# already (its receipt moved it there): staged here, nothing more to move.
				if box.get("transfer_status") != "Received":
					_post_box_leg(
						box, stock_movement.post_stage_to_dispatch, "Stage -> Dispatch: nothing moved"
					)
				# Committed explicitly: this endpoint is whitelisted without `methods`, so it
				# is reachable over GET, and frappe rolls back writes made during a GET
				# request -- without this the caller gets a success response and no change.
				frappe.db.commit()  # nosemgrep: frappe-manual-commit

				frappe.response.update(
					{
						"status": "success",
						"location": location,
						"message": "Box %s staged successfully%s"
						% (box.name, (" at %s" % location) if location else ""),
					}
				)

	# Catch-all for any unhandled exception
	if "status" not in frappe.response or frappe.response["status"] not in ["success", "error", "duplicate"]:
		try:
			frappe.log_error("Box staging script - unhandled error", frappe.get_traceback())
			frappe.db.rollback()
		except:
			pass
		frappe.response.update(
			{"status": "error", "message": "Unexpected server error while processing box scan"}
		)


@frappe.whitelist()
def dispatchBucketTrip():
	# Shared with the Transfer Scheduling page: besides flipping the trip to
	# Dispatched it flags the buckets the trip carries as in transit on their Pick
	# List Items (the app used to change only the trip status, so no bucket ever
	# showed as in transit anywhere). Same form_dict in, same response shape out.
	from upande_packhouse.api import transfer_control

	transfer_control.dispatchBucketTrip()


@frappe.whitelist()
def fetchDispatchLoadedOrders():
	# Fetch Dispatch Loaded Orders
	# API: fetchDispatchLoadedOrders
	# The dispatch "clipboard": every Sales Order planned for this delivery
	# date, boxes REQUIRED (from its OPL's Packing Guide, real_box_count_for_opl)
	# next to boxes LOADED so far (from the day's Loading Sheet LS-<delivery_date>)
	# -- a planned order with nothing loaded yet still shows, at 0 loaded, so a
	# gap is visible before dispatch is confirmed, not just what's already done.
	# Param: delivery_date (optional; defaults to tomorrow, matching loading).
	# Param: location (optional, Loading Plan > Location): only the orders that
	# location's Loading Plans carry, and its own departure.
	# Param: vehicle (optional, with location): only that truck -- its orders, the
	# boxes loaded on it and its own departure. `trucks` lists the location's trucks.
	try:
		delivery_date = frappe.form_dict.get("delivery_date") or frappe.utils.add_days(
			frappe.utils.today(), 1
		)
		location = _station_location() or ""
		vehicle = (frappe.form_dict.get("vehicle") or "").strip() if location else ""
		ls_name = "LS-" + str(delivery_date)
		mine = location_sales_orders(delivery_date, location) if location else None
		trucks = dispatch_trucks(delivery_date, location, mine) if location else []
		on_truck = None
		if vehicle:
			on_truck = {
				it.name for it, _so in loaded_boxes_by_vehicle(delivery_date, location, mine).get(vehicle, [])
			}
			mine = truck_sales_orders(delivery_date, location, vehicle, mine)

		orders_by_so = {}
		total_boxes = 0

		# 1. PLANNED -- every Sales Order due this delivery date, with its real
		# required box count (same source loading's own planning screen uses).
		planned_sos = frappe.get_all(
			"Sales Order",
			filters={"delivery_date": delivery_date, "docstatus": 1},
			fields=[
				"name",
				"customer",
				"custom_order_name",
				"custom_delivery_point",
				"farm",
				"custom_consignee",
			],
		)
		for so in planned_sos:
			if mine is not None and so.name not in mine:
				continue
			opls = frappe.get_all(
				"Order Pick List", filters={"sales_order": so.name, "docstatus": 1}, pluck="name"
			)
			boxes_required = sum(real_box_count_for_opl(opl_name) for opl_name in opls)
			orders_by_so[so.name] = {
				"sales_order": so.name,
				"order_name": so.custom_order_name or so.name,
				"customer": so.customer or "",
				"delivery_point": so.custom_delivery_point or "",
				"farm": so.farm or "",
				"consignee": so.custom_consignee or "",
				"boxes_required": boxes_required,
				"boxes_loaded": 0,
			}

		# 2. LOADED -- actual boxes on the day's Loading Sheet, matched onto the
		# planned order above by Sales Order; a loaded box whose order wasn't in
		# the planned set (a customer/date mismatch) still gets its own row so
		# nothing loaded is silently dropped from the clipboard.
		if frappe.db.exists("Loading Sheet", ls_name):
			ls_doc = frappe.get_doc("Loading Sheet", ls_name)
			for it in ls_doc.items:
				if on_truck is not None and it.name not in on_truck:
					continue  # another truck's box
				bl_name = it.box_label_link or it.box_label or ""
				if not bl_name or not frappe.db.exists("Box Label", bl_name):
					continue
				bl = frappe.db.get_value(
					"Box Label",
					bl_name,
					[
						"customer_purchase_order",
						"customer",
						"delivery_point",
						"farm",
						"consignee",
						"order_pick_list",
					],
					as_dict=True,
				)
				so_name = (bl.customer_purchase_order or "") if bl else ""
				if mine is not None and so_name not in mine:
					continue  # another location's box
				key = so_name or bl_name
				if key not in orders_by_so:
					order_name = so_name
					if so_name and frappe.db.exists("Sales Order", so_name):
						order_name = (
							frappe.db.get_value("Sales Order", so_name, "custom_order_name") or so_name
						)
					orders_by_so[key] = {
						"sales_order": so_name,
						"order_name": order_name or key,
						"customer": (bl.customer or "") if bl else "",
						"delivery_point": (bl.delivery_point or "") if bl else "",
						"farm": (bl.farm or "") if bl else "",
						"consignee": (bl.consignee or "") if bl else "",
						"boxes_required": 0,
						"boxes_loaded": 0,
					}
				orders_by_so[key]["boxes_loaded"] = orders_by_so[key]["boxes_loaded"] + 1
				total_boxes = total_boxes + 1

		# Dispatch lists what is on the truck: the orders with boxes loaded (an order
		# planned but with nothing loaded yet is not dispatched; the staged-but-not-
		# loaded check below still blocks a dispatch that would leave boxes behind).
		orders = sorted(
			(o for o in orders_by_so.values() if o["boxes_loaded"] > 0),
			key=lambda o: (o["delivery_point"], o["order_name"]),
		)

		ls_status = ""
		seal_number = ""
		if frappe.db.exists("Loading Sheet", ls_name):
			ls_row = frappe.db.get_value("Loading Sheet", ls_name, ["status", "seal_number"], as_dict=True)
			ls_status = ls_row.status or ""
			seal_number = ls_row.seal_number or ""

		# Surfaced here too (not just as a rejection from createOrUpdateDispatch)
		# so the clipboard shows the gap before the operator even tries to
		# confirm dispatch.
		missing_boxes = missing_staged_boxes_for_date(delivery_date, location or None, vehicle or None)
		departed = ls_status == "Departed"
		if location:
			gone = location_departures(ls_name).get(location)
			if vehicle:
				# The truck's own departure, or the whole location dispatched at once.
				gone = location_departures(ls_name).get(truck_key(location, vehicle)) or (
					gone if gone and not gone.get("vehicle") else None
				)
			# Departed for this location -- or the whole sheet was dispatched before
			# dispatch went per location (no departures recorded).
			departed = bool(gone) or (departed and not location_departures(ls_name))
			if gone:
				seal_number = gone.get("seal") or seal_number
			elif not departed:
				# The sheet's seal is whichever truck or location left last, not this one's.
				seal_number = ""

		frappe.response["message"] = {
			"status": "success",
			"message": "Loaded orders fetched",
			"data": {
				"delivery_date": str(delivery_date),
				"location": location,
				"locations": dispatch_locations(),
				"vehicle": vehicle,
				"trucks": trucks,
				"loading_sheet": ls_name if frappe.db.exists("Loading Sheet", ls_name) else None,
				"loading_sheet_status": ls_status,
				"dispatched": departed,
				"seal_number": seal_number,
				"total_boxes": total_boxes,
				"total_orders": len(orders),
				"orders": orders,
				"missing_boxes": missing_boxes,
			},
		}
	except Exception as e:
		frappe.log_error("fetchDispatchLoadedOrders error: " + str(e))
		frappe.response["message"] = {"status": "error", "message": str(e), "data": {}}


def _loading_location(farm):
	"""(Loading Plan location, sales farm) for a station farm: Karen's farms load the
	"Karen" plans, every other location's (Kapkolia and the farms trucking to it) the
	"Ravine" plans -- the same two the Loading Plan form builds from. (None, None)
	without a farm."""
	if not farm:
		return None, None
	from upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation import (
		_get_production_config,
	)

	for loc, farms in (_get_production_config().get("farms_by_location") or {}).items():
		if farm == loc or farm in farms:
			return ("Karen", "Karen") if loc == "Karen" else ("Ravine", loc)
	return ("Karen", "Karen") if farm == "Karen" else ("Ravine", "Kapkolia")


def _remember_station(station):
	"""The station this user's app last sent: for its requests that come without one (older app builds
	ask for the teams without it)."""
	if not station or frappe.session.user == "Guest":
		return
	if frappe.cache.hget("packhouse_app_station", frappe.session.user) != station:
		frappe.cache.hset("packhouse_app_station", frappe.session.user, station)


def _caller_station():
	"""?station=<farm>, else the station this user's app last sent -- for getPackingTeams only (older app
	builds ask for the teams without it); one login on several devices shares the remembered one."""
	station = (frappe.form_dict.get("station") or "").strip()
	if station:
		_remember_station(station)
		return station
	return (frappe.cache.hget("packhouse_app_station", frappe.session.user) or "").strip()


def _station_sales_farm():
	"""The sales farm the caller's station is (?station=<farm>, a Sales Shelf farm), else None: a
	remote farm's station, or none."""
	station = (frappe.form_dict.get("station") or "").strip()
	_remember_station(station)
	return _sales_farm_of(station)


def _sales_farm_of(farm):
	"""The sales farm `farm` belongs to: itself when it is a Sales Shelf farm, else the sales farm of its
	Farm Location (a growing farm); None when it has none."""
	if not farm:
		return None
	cache = getattr(frappe.local, "_sales_farm_of", None)
	if cache is None:
		cache = frappe.local._sales_farm_of = {}
	if farm not in cache:
		ps = frappe.get_cached_doc("Production Settings")
		sales = {r.farm for r in ps.get("shelf_locations") or [] if r.enabled and r.sales_shelf and r.farm}
		if farm in sales:
			cache[farm] = farm
		else:
			from upande_packhouse.api.v2.allocation_teams import sales_farm_for_location

			found = sales_farm_for_location(frappe.db.get_value("Farm", farm, "farm_location"))
			cache[farm] = found if found in sales else None
	return cache[farm]


def _box_station(box):
	"""The sales farm a box is counted at: where it is dispatched from (the main sales farm once received
	there), a growing farm's box at that farm's sales farm."""
	from upande_packhouse.api.box_transfer import dispatch_farm

	farm = dispatch_farm(box) or ""
	return _sales_farm_of(farm) or farm


def _list_location():
	"""The location a station's order lists are filtered on: none when the station's farm has a sales
	farm (the lists then hold that sales farm's orders, see _for_station_farm), else _station_location()."""
	return None if _station_sales_farm() else _station_location()


def _for_station_farm(opl_names):
	"""The pick lists of `opl_names` a sales farm's station works: its own orders only (the order's
	sales farm, Remote Transfer Sales Farms) -- a Chepsito station never lists Kapkolia's orders.
	Every one when the station is not a sales farm."""
	farm = _station_sales_farm()
	opl_names = [o for o in opl_names or [] if o]
	if not farm or not opl_names:
		return set(opl_names)
	from upande_packhouse.api.transfer_control import opl_hubs

	hubs = opl_hubs(opl_names)
	return {o for o in opl_names if (hubs.get(o) or "") == farm}


def _station_location():
	"""The location (Ravine, Karen) the caller works at: ?station=<farm>, else
	?location=. None = every location (Desk, or an app with no station set). The
	Employee group is no guide: most staff at both sites are in "Ravine"."""
	station = (frappe.form_dict.get("station") or "").strip()
	if station:
		return _loading_location(station)[0]
	return (frappe.form_dict.get("location") or "").strip() or None


def _short_info(opl_names):
	"""opl -> {not_found, short_stems, short_pct, short_accepted}: the buckets a farm
	marked not found (no replacement yet), as a share of the order's stems."""
	opl_names = [o for o in opl_names or [] if o]
	if not opl_names:
		return {}
	out = {}
	for r in frappe.db.sql(
		"""SELECT parent, COUNT(DISTINCT CASE WHEN IFNULL(not_found, 0) = 1 THEN bucket END) AS nf,
		       SUM(CASE WHEN IFNULL(not_found, 0) = 1 THEN IFNULL(stock_qty, 0) ELSE 0 END) AS short,
		       SUM(IFNULL(stock_qty, 0)) AS total
		FROM `tabPick List Item`
		WHERE parenttype = 'Order Pick List' AND parent IN %(o)s AND COALESCE(bucket, '') != ''
		GROUP BY parent""",
		{"o": tuple(opl_names)},
		as_dict=True,
	):
		out[r.parent] = {
			"not_found": int(r.nf or 0),
			"short_stems": float(r.short or 0),
			"short_pct": round(100.0 * float(r.short or 0) / float(r.total)) if r.total else 0,
		}
	for o in frappe.get_all(
		"Order Pick List",
		filters={"name": ["in", opl_names]},
		fields=["name", "short_accepted", "short_stems"],
	):
		cur = out.setdefault(o.name, {"not_found": 0, "short_stems": 0.0, "short_pct": 0})
		cur["short_accepted"] = int(o.short_accepted or 0)
	return out


def submit_issued_drafts():
	"""Scheduled: draft pick lists of the coming days whose every bucket is issued are submitted (an order
	issued before this rule, or by a path that does not submit)."""
	names = frappe.db.sql_list(
		"""SELECT o.name FROM `tabOrder Pick List` o
		WHERE o.docstatus = 0 AND o.name NOT LIKE %(rel)s AND o.delivery_date >= %(since)s
		  AND EXISTS (SELECT 1 FROM `tabPick List Item` p WHERE p.parent = o.name AND p.parenttype = 'Order Pick List'
		              AND IFNULL(p.issued, 0) = 1)
		  AND NOT EXISTS (SELECT 1 FROM `tabPick List Item` p WHERE p.parent = o.name
		                  AND p.parenttype = 'Order Pick List' AND COALESCE(p.bucket, '') != ''
		                  AND IFNULL(p.issued, 0) = 0 AND IFNULL(p.not_found, 0) = 0)""",
		{"rel": "%~released", "since": frappe.utils.add_days(frappe.utils.today(), -1)},
	)
	if names:
		_submit_for_packing(names)


def _submit_for_packing(opl_names):
	"""After an issue scan: a draft order (it waited on a remote transfer) is submitted once
	nothing is still coming by truck and every bucket not marked not found is issued, so
	packing lists it without anyone confirming. Never fails the scan: an order not ready
	stays a draft."""
	from upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation import (
		opl_submit_blockers,
	)

	drafts = [o for o in opl_names or [] if frappe.db.get_value("Order Pick List", o, "docstatus") == 0]
	if not drafts:
		return
	stems = _issued_stems(drafts)
	progress = _issue_progress(drafts)
	for name in drafts:
		st = stems.get(name)
		done = progress.get(name) or {}
		if not st or st["moving"] or not st["issued"]:
			continue
		all_issued = bool(done.get("total") and done["issued"] >= done["total"])
		if not all_issued:
			continue
		try:
			opl = frappe.get_doc("Order Pick List", name)
			# every bucket issued: nothing more comes on this pick list, its lines' rest follows on a later one
			if opl_submit_blockers(opl, lines_follow=all_issued):
				continue
			opl.flags.ignore_opl_submit_checks = all_issued
			opl.flags.ignore_permissions = True
			# The rows are as allocated: a shelf emptied or removed since must not stop it.
			opl.flags.ignore_links = True
			opl.submit()
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the packing list reads it next
		except Exception:
			frappe.db.rollback()
			frappe.clear_last_message()
			frappe.log_error(
				title="Issue: submit for packing failed", message=f"opl={name}\n{frappe.get_traceback()}"
			)


@frappe.whitelist(methods=["POST"])
def completeOplShort(opl_name: str, reason: str | None = None):
	"""Complete an order without the buckets a farm marked not found (no replacement):
	once nothing is still coming by truck and every other bucket is issued, the order is
	recorded as short by those stems and submitted, so packing takes it."""
	from upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation import (
		opl_submit_blockers,
	)

	if not opl_name or not frappe.db.exists("Order Pick List", opl_name):
		return {"success": False, "message": _("Order Pick List not found.")}
	opl = frappe.get_doc("Order Pick List", opl_name)
	if opl.docstatus == 2:
		return {"success": False, "message": _("{0} is cancelled.").format(opl_name)}
	if opl.docstatus == 1 and opl.short_accepted:
		return {
			"success": True,
			"message": _("{0} is already completed short.").format(opl.order_name or opl_name),
		}
	rows = [r for r in opl.table_ytkc if r.bucket]
	missing = [r for r in rows if r.not_found]
	if not missing:
		return {"success": False, "message": _("No bucket of {0} is marked not found.").format(opl_name)}
	moving = sorted(
		{
			r.bucket
			for r in rows
			if not r.not_found and (r.awaiting_transfer or r.loaded_in_trolley or r.in_transit)
		}
	)
	if moving:
		return {
			"success": False,
			"message": _("Bucket(s) {0} are still coming by truck.").format(", ".join(moving)),
		}
	open_rows = sorted({r.bucket for r in rows if not r.not_found and not r.issued})
	if open_rows:
		return {
			"success": False,
			"message": _("Issue bucket(s) {0} first.").format(", ".join(open_rows)),
		}
	short_stems = sum(float(r.stock_qty or 0) for r in missing)
	total = sum(float(r.stock_qty or 0) for r in rows)
	pct = round(100.0 * short_stems / total) if total else 0
	opl.short_accepted = 1
	opl.short_stems = short_stems
	# the not-found buckets' allocations were kept for a replacement: completed short, they are let go
	from upande_packhouse import allocation_plan

	allocation_plan.release_not_found([r.name for r in missing], "completed short")
	opl.flags.ignore_permissions = True
	# The rows are as allocated: a shelf emptied or removed since must not stop it.
	opl.flags.ignore_links = True
	try:
		if opl.docstatus == 0:
			blockers = opl_submit_blockers(opl)
			if blockers:
				return {"success": False, "message": "; ".join(blockers)}
			opl.submit()
		else:
			opl.save()
	except frappe.ValidationError as e:
		frappe.db.rollback()
		frappe.clear_last_message()
		return {"success": False, "message": str(e)}
	opl.add_comment(
		"Info",
		_("Completed short by {0} stems ({1}%): {2} not found{3}").format(
			int(short_stems),
			pct,
			", ".join(sorted({r.bucket for r in missing})),
			(" -- " + reason.strip()) if reason and reason.strip() else "",
		),
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the app's packing list reads it next
	return {
		"success": True,
		"message": _("{0} completed short by {1}% -- it is ready for packing.").format(
			opl.order_name or opl_name, pct
		),
		"short_stems": short_stems,
		"short_pct": pct,
	}


def _stock_here(opl_names, location):
	"""The OPLs with stock at `location`'s farms (Karen: Karen; Ravine: Kapkolia and
	its remote farms). Issuing and packing follow the stock, not the order: a Karen
	order picked from Kapkolia's shelves is issued and packed at Kapkolia."""
	if not opl_names or not location:
		return set(opl_names or [])
	farms = location_farms(location)
	out = set()
	for r in frappe.get_all(
		"Pick List Item",
		filters={"parent": ["in", list(opl_names)], "parenttype": "Order Pick List"},
		fields=["parent", "farm", "source_warehouse"],
	):
		if _row_farm(r) in farms:
			out.add(r.parent)
	return out


def _opl_locations(opl_names):
	"""opl -> location, from its Sales Order's farm."""
	from upande_packhouse.api.remote_transfer.transfer_scheduling import order_locations

	return order_locations(opl_names)


def _stock_locations(opl_names):
	"""opl -> the location its stock is at (where it is issued and packed): Karen when
	a bucket is at a Karen farm, else Ravine. A pick list draws from one location."""
	opl_names = [o for o in opl_names or [] if o]
	if not opl_names:
		return {}
	# Locations with farms of their own (Karen); the rest is the catch-all (Ravine).
	specific = {
		loc: location_farms(loc)
		for loc in dispatch_locations()
		if location_farms(loc) and None not in location_farms(loc)
	}
	out = {o: "Ravine" for o in opl_names}
	for r in frappe.get_all(
		"Pick List Item",
		filters={"parent": ["in", opl_names], "parenttype": "Order Pick List"},
		fields=["parent", "farm", "source_warehouse"],
	):
		for loc, farms in specific.items():
			if _row_farm(r) in farms:
				out[r.parent] = loc
	return out


@frappe.whitelist()
def fetchLoadingData():
	# Get Loading Data
	# API: get_loading_data

	try:
		farm = frappe.form_dict.get("farm", "")
		vehicle = frappe.form_dict.get("vehicle", "")

		today = frappe.utils.today()
		# Delivery date to view: caller-supplied (any day) or default to tomorrow.
		tomorrow = frappe.form_dict.get("delivery_date") or frappe.utils.add_days(today, 1)

		# 1. DISPATCH TRUCKS
		vehicles_raw = frappe.get_all(
			"Vehicle",
			filters={"custom_dispatch_truck": 1},
			fields=["name", "license_plate"],
			order_by="license_plate asc",
		)

		vehicles = [{"name": v.name, "license_plate": v.license_plate} for v in vehicles_raw]

		# 2. LOADING SHEET
		ls_name = "LS-" + str(tomorrow)
		loaded_boxes = []
		loading_sheet_status = ""
		ls_loaded_by_stop = {}
		ls_loaded_by_opl = {}

		if frappe.db.exists("Loading Sheet", ls_name):
			ls_doc = frappe.get_doc("Loading Sheet", ls_name)
			loading_sheet_status = ls_doc.status or ""

			for ls_item in ls_doc.items:
				bl_customer = ls_item.customer or ""
				bl_dp = ls_item.delivery_point or ""

				loaded_boxes.append(
					{
						"box_label": ls_item.box_label or "",
						"box_id": ls_item.box_id or 0,
						"customer": bl_customer,
						"delivery_point": bl_dp,
						"position": ls_item.position or 0,
						"farm_pack_list": ls_item.farm_pack_list or "",
						"temperature": ls_item.temperature or 0,
					}
				)

				stop_key = bl_customer + "|" + bl_dp
				ls_loaded_by_stop[stop_key] = ls_loaded_by_stop.get(stop_key, 0) + 1

				bl_name = ls_item.box_label_link or ls_item.box_label or ""
				if bl_name and frappe.db.exists("Box Label", bl_name):
					opl_name = frappe.db.get_value("Box Label", bl_name, "order_pick_list") or ""
					if opl_name:
						ls_loaded_by_opl[opl_name] = ls_loaded_by_opl.get(opl_name, 0) + 1

		# 3. LOADING PLAN
		loading_plan = None
		plan_items = []
		plan_name = ""

		# The station's location: a Ravine farm (Kapkolia and the farms trucking to it)
		# loads Ravine's plans and Kapkolia's orders; Karen loads Karen's. Plans and
		# orders are always those of the selected delivery date.
		plan_location, sales_farm = _loading_location(farm)
		plan_filters = {"delivery_date": tomorrow}
		if plan_location:
			plan_filters["location"] = plan_location

		# Get all plans for UI
		all_plans = frappe.get_all(
			"Loading Plan",
			filters=plan_filters,
			fields=["name", "vehicle"],
			order_by="name asc",
		)

		available_plans = [{"name": ap.name, "vehicle": ap.vehicle or ""} for ap in all_plans]

		# Fetch specific plan — by explicit plan NAME (preferred; plans may have no
		# vehicle and there can be several per day), else by vehicle, else first of day.
		plan_param = frappe.form_dict.get("plan")
		if plan_param and frappe.db.exists("Loading Plan", {"name": plan_param, **plan_filters}):
			plan_name = plan_param
			loading_plan = frappe.get_doc("Loading Plan", plan_name)
		elif vehicle:
			plan_search = frappe.get_all(
				"Loading Plan",
				filters={**plan_filters, "vehicle": vehicle},
				fields=["name"],
				limit_page_length=1,
			)

			if plan_search:
				plan_name = plan_search[0].name
				loading_plan = frappe.get_doc("Loading Plan", plan_name)

		else:
			# fallback: first plan of the day
			if all_plans:
				plan_name = all_plans[0].name
				loading_plan = frappe.get_doc("Loading Plan", plan_name)

		# 4. PROCESS PLAN ITEMS
		#
		# A Loading Plan can have SEVERAL rows for the same (customer,
		# delivery_point) -- e.g. one row per box type, or a delivery split
		# across loading positions (confirmed on real data: FLAMINGO UK /
		# AIRFLO has two identical "Flower Pack Pro" rows at positions 1
		# and 2). A Sales Order can ALSO have several OPLs (confirmed:
		# SAL-ORD-2026-00099 has two -- one packed into real boxes, one
		# not packed yet). Counting box stats per SALES ORDER used to blend
		# every OPL of that order into one shared figure, so a row for the
		# OPL you were actually scanning showed a denominator inflated by a
		# sibling OPL that had nothing to do with it (e.g. 3/6 instead of
		# 3/3). Box Label carries order_pick_list, so stats are computed per
		# OPL instead (get_opl_stats, cached once per OPL for the whole
		# plan). Each stop's rows are matched 1:1 to that stop's OPLs, in
		# order (loading position <-> OPL creation order) -- there is no
		# field linking a Loading Plan Item to a specific OPL today, so this
		# positional pairing is the best available signal. Any OPLs beyond
		# the number of rows at a stop are bundled onto its last row rather
		# than silently dropped.
		opl_stats_cache = {}

		def get_opl_stats(so, opl):
			opl_name = opl.name
			if opl_name in opl_stats_cache:
				return opl_stats_cache[opl_name]

			so_name = so.name

			# ALLOCATED -- this one OPL's own box count. Prefer the OPL's
			# own Packing Guide (table_nade). box_number is only unique
			# WITHIN one packing_guide.sync_packing_guide() group -- each
			# straight line is its own group, and a mixed box/bunch group's
			# colours share one sequence only when they carry the same
			# custom_mix_group/custom_bunch_group (see packing_guide._group_key)
			# -- so a bare `set(box_number)` across the WHOLE OPL silently
			# collapses SEPARATE groups' overlapping ranges into each other.
			# Confirmed on real data: OPL-2026-00019 has 4 independent Mixed
			# Box lines (no shared mix_group), each numbered 1..2 -- 8 real
			# boxes read back as 2. Group by the same key the write side
			# used, then count distinct box_number PER group, and sum.
			guide_rows = frappe.get_all(
				"Packing Guide", filters={"parent": opl_name}, fields=["sales_order_item", "box_number"]
			)
			if guide_rows:
				soi_names = list({r.sales_order_item for r in guide_rows if r.sales_order_item})
				soi_flags = frappe.get_all(
					"Sales Order Item",
					filters={"name": ["in", soi_names]},
					fields=[
						"name",
						"custom_mixed_bunch",
						"custom_mixed_box",
						"custom_bunch_group",
						"custom_mix_group",
						"custom_line",
					],
				)
				soi_by_name = {d.name: d for d in soi_flags}
				boxes_by_group = {}
				for row in guide_rows:
					soi = soi_by_name.get(row.sales_order_item)
					if soi:
						# Namespaced by kind: confirmed on real data (OPL-2026-00022)
						# that custom_mix_group and custom_bunch_group are independent
						# per-order counters that can both land on the same value
						# (e.g. both "1") -- without the kind in the key, a mix group
						# and an unrelated bunch group collide into one, under-counting
						# again exactly like the bug above.
						group = (
							bool(soi.get("custom_mixed_bunch")),
							bool(soi.get("custom_mixed_box")),
							_packing_guide_group_key(soi),
						)
					else:
						group = row.sales_order_item
					boxes_by_group.setdefault(group, set()).add(row.box_number)
				boxes_allocated = sum(len(nums) for nums in boxes_by_group.values())
			else:
				total_stems = round(flt(opl.custom_total_stems))
				packrate_data = frappe.get_all(
					"Pick List Item", filters={"parent": opl_name}, fields=["packrate"], limit_page_length=1
				)
				packrate = 200
				if packrate_data and packrate_data[0].packrate:
					packrate = int(packrate_data[0].packrate or 200)
				boxes_allocated = -(-total_stems // packrate) if packrate > 0 and total_stems > 0 else 0

			# PACKED -- Farm Pack List(s) for THIS OPL only (v16: Farm Pack
			# List links to the Order Pick List, not the Sales Order).
			boxes_packed = 0
			fpls = frappe.get_all(
				"Farm Pack List",
				filters={"order_pick_list": opl_name, "docstatus": ["!=", 2]},
				fields=["name"],
			)
			if fpls:
				fpl_names = [f.name for f in fpls]
				packed_box_data = frappe.db.sql(
					"""
                    SELECT COUNT(DISTINCT box_id) as box_count
                    FROM `tabFarm Packlist Item`
                    WHERE parent IN %(fpl_names)s
                    AND bunch_qty > 0
                """,
					{"fpl_names": fpl_names},
					as_dict=True,
				)
				if packed_box_data:
					boxes_packed = int(packed_box_data[0].box_count or 0)

			# STAGED (currently staged, not yet loaded -- a WIP count for
			# "how many boxes are sitting in the coldstore ready to load"),
			# scoped to this OPL's own Box Labels. staged_boxes carries the
			# individual boxes too (number + where in the coldstore it was
			# scanned staged, from createStagingEntry's location QR) so the
			# loading screen can tell the operator WHERE to physically find
			# each one, not just how many are left.
			staged_box_rows = frappe.get_all(
				"Box Label",
				filters={"order_pick_list": opl_name, "staged": 1, "loaded": 0},
				fields=["box_number", "staging_location"],
				order_by="box_number asc",
			)
			boxes_staged = len(staged_box_rows)
			staged_boxes = [
				{"box_number": r.box_number, "staging_location": r.staging_location or ""}
				for r in staged_box_rows
			]

			# LOADED
			bl_loaded = frappe.db.count("Box Label", filters={"order_pick_list": opl_name, "loaded": 1}) or 0

			ls_loaded = ls_loaded_by_opl.get(opl_name, 0)
			boxes_loaded = max(bl_loaded, ls_loaded)

			# VARIETY / MIX NAME -- a straight OPL's Pick List Item rows all
			# share one real flower variety as item_code (e.g. "Athena"). A
			# mixed box/bunch OPL's rows all share one item_code TOO, but it
			# names the bouquet/mix product itself (e.g. "Fireworks"), not a
			# single flower -- same field, different meaning, driven by the
			# underlying Sales Order Item's custom_mixed_box/custom_mixed_bunch
			# (confirmed on real data: OPL-2026-00002's Pick List Item rows are
			# all item_code "Fireworks" with custom_mixed_box=1 on their SOI).
			variety_or_mix = ""
			is_mixed = False
			pli_row = frappe.get_all(
				"Pick List Item",
				filters={"parent": opl_name, "parenttype": "Order Pick List"},
				fields=["item_code", "sales_order_item", "custom_sale_order_item"],
				limit_page_length=1,
			)
			if pli_row:
				variety_or_mix = pli_row[0].item_code or ""
				soi_name = pli_row[0].sales_order_item or pli_row[0].custom_sale_order_item
				if soi_name:
					soi_flags = frappe.db.get_value(
						"Sales Order Item", soi_name, ["custom_mixed_box", "custom_mixed_bunch"], as_dict=True
					)
					if soi_flags:
						is_mixed = bool(soi_flags.custom_mixed_box or soi_flags.custom_mixed_bunch)

			stats = {
				"sales_order": so_name,
				"order_pick_list": opl_name,
				"order_name": so.custom_order_name or so_name,
				"truck_details": so.custom_truck_details or "",
				"consignee": so.custom_consignee or "",
				"shipping_agent": so.custom_shipping_agent or "",
				"total_qty": float(so.total_qty or 0),
				"variety": variety_or_mix,
				"is_mixed": is_mixed,
				"boxes_allocated": boxes_allocated,
				"boxes_packed": boxes_packed,
				"boxes_staged": boxes_staged,
				"boxes_loaded": boxes_loaded,
				# What goes on the truck: the boxes staged (still waiting) plus those
				# loaded already -- planned 200, staged 190: 190 to load, and loading
				# is done at 190/190.
				"boxes_to_load": boxes_staged + boxes_loaded,
				"staged_boxes": staged_boxes,
			}
			opl_stats_cache[opl_name] = stats
			return stats

		if loading_plan:
			sorted_items = sorted(loading_plan.loading_plan_items, key=lambda x: x.loading_position or 0)

			# OPLs another truck's plan carries never join this one as "made after the plan".
			other_plan_opls = set(
				frappe.get_all(
					"Loading Plan Item",
					filters={
						"parenttype": "Loading Plan",
						"parent": ["in", [p.name for p in all_plans if p.name != plan_name] or [""]],
						"order_pick_list": ["is", "set"],
					},
					pluck="order_pick_list",
				)
			)

			# Group rows by (customer, delivery_point) -- several rows can
			# share one real stop -- keeping each stop's rows in position
			# order (plain dict: insertion-ordered since Python 3.7).
			stops = {}
			for item in sorted_items:
				customer = item.customer or ""
				delivery_point = item.delivery_point or ""
				if not customer:
					continue
				stops.setdefault((customer, delivery_point), []).append(item)

			for (customer, delivery_point), stop_rows in stops.items():
				so_filters = {"delivery_date": tomorrow, "docstatus": 1, "customer": customer}

				if delivery_point:
					so_filters["custom_delivery_point"] = delivery_point

				if sales_farm:
					so_filters["custom_farm"] = sales_farm

				sales_orders = frappe.get_all(
					"Sales Order",
					filters=so_filters,
					fields=[
						"name",
						"custom_order_name",
						"customer_name",
						"custom_truck_details",
						"custom_consignee",
						"custom_shipping_agent",
						"total_qty",
					],
					order_by="creation asc",
				)

				# Flatten this stop's Sales Order(s) into an ordered queue of
				# (so, opl) pairs -- one entry per real OPL, in creation order.
				opl_queue = []
				for so in sales_orders:
					opls = frappe.get_all(
						"Order Pick List",
						filters={"sales_order": so.name, "docstatus": 1},
						fields=["name", "custom_total_stems"],
						order_by="creation asc",
					)
					for opl in opls:
						opl_queue.append((so, opl))

				# Plan rows built from the OPLs carry their OPL: pair each row with
				# exactly that OPL so the row's planned boxes and its progress are the
				# same order's. OPLs made after the plan was built go on the last row.
				row_opls = {}
				linked_names = [
					item.get("order_pick_list") for item in stop_rows if item.get("order_pick_list")
				]
				if linked_names:
					so_by_name = {so.name: so for so in sales_orders}
					for opl in frappe.get_all(
						"Order Pick List",
						filters={"name": ["in", linked_names], "docstatus": ["<", 2]},
						fields=["name", "sales_order", "custom_total_stems"],
					):
						so = so_by_name.get(opl.sales_order)
						if so is None:
							so = frappe.db.get_value(
								"Sales Order",
								opl.sales_order,
								[
									"name",
									"custom_order_name",
									"customer_name",
									"custom_truck_details",
									"custom_consignee",
									"custom_shipping_agent",
									"total_qty",
								],
								as_dict=True,
							)
						if so:
							row_opls[opl.name] = (so, opl)
					linked = set(linked_names)
					unplanned = [
						pair
						for pair in opl_queue
						if pair[1].name not in linked and pair[1].name not in other_plan_opls
					]

				stop_key = customer + "|" + delivery_point
				ls_stop_loaded = ls_loaded_by_stop.get(stop_key, 0)
				# A stop's Loading Plan can have MORE box-position rows than
				# there are real OPLs to pair them with -- packing hasn't
				# necessarily produced one for every planned box yet (confirmed
				# on real data: Freight Wings/FRESH EXCHANGE FZE(USD) had 27
				# rows worth 29 planned boxes but only 2 real OPLs so far,
				# covering 4 packed/loaded boxes). `stop_has_any_orders` tells
				# the two fallbacks below whether this is that ordinary
				# "still catching up" case (some real OPLs exist) or the fully
				# degraded case (a customer/SO name mismatch left NONE of the
				# stop's rows matched at all).
				stop_has_any_orders = len(opl_queue) > 0
				stop_loaded_fallback_used = False

				for row_idx, item in enumerate(stop_rows):
					position = item.loading_position or 0
					item_box_type = item.box_type or ""
					item_number_of_boxes = item.number_of_boxes or 0

					is_last_row = row_idx == len(stop_rows) - 1
					if linked_names:
						pair = row_opls.get(item.get("order_pick_list"))
						assigned = [pair] if pair else []
						if is_last_row:
							assigned = assigned + unplanned
					else:
						assigned = opl_queue[row_idx:] if is_last_row else opl_queue[row_idx : row_idx + 1]

					orders = [get_opl_stats(so, opl) for so, opl in assigned]

					item_boxes_packed = sum(o["boxes_packed"] for o in orders)
					item_boxes_staged = sum(o["boxes_staged"] for o in orders)
					item_boxes_loaded = sum(o["boxes_loaded"] for o in orders)
					item_boxes_to_load = sum(o["boxes_to_load"] for o in orders)

					if orders:
						item_boxes_allocated = sum(o["boxes_allocated"] for o in orders)
					else:
						# No OPL exists yet for this loading-plan position --
						# packing hasn't caught up to it. The plan's OWN
						# number_of_boxes is still real, known demand (it's
						# what the truck was planned to carry here), so surface
						# THAT instead of a misleading 0 -- a bare 0 read as
						# "nothing required", which made a stop with only a
						# few of its many boxes actually loaded show as fully
						# "DONE" (0 required in the denominator satisfies
						# "loaded >= required" immediately).
						item_boxes_allocated = item_number_of_boxes
						# The Loading Sheet's real loaded count for this stop
						# only gets attributed here in the FULLY degraded case
						# (no OPL matched ANY of the stop's rows), and only
						# ONCE (the first such row) -- broadcasting it onto
						# EVERY unmatched row re-added the same already-loaded
						# boxes on top of each other, ballooning "loaded" far
						# past "required" and triggering the same false "DONE".
						if not stop_has_any_orders and ls_stop_loaded > 0 and not stop_loaded_fallback_used:
							item_boxes_loaded = ls_stop_loaded
							stop_loaded_fallback_used = True

					plan_items.append(
						{
							"loading_position": position,
							"customer": customer,
							"delivery_point": delivery_point,
							"box_type": item_box_type,
							"number_of_boxes": item_number_of_boxes,
							"orders": orders,
							"boxes_allocated": item_boxes_allocated,
							"boxes_packed": item_boxes_packed,
							"boxes_staged": item_boxes_staged,
							"boxes_loaded": item_boxes_loaded,
							"boxes_to_load": max(item_boxes_to_load, item_boxes_loaded),
						}
					)

		# 5. TOTALS -- packed/staged/loaded are summed over each UNIQUE OPL
		# once (opl_stats_cache), never over plan_items/rows, which can
		# repeat the same OPL. Allocated is summed over plan_items instead:
		# every real OPL still appears in exactly one plan_item's row (either
		# alone or bundled onto its stop's last row), so this is equal to
		# summing opl_stats_cache PLUS each row's own number_of_boxes
		# fallback for a position with no OPL yet -- without that, this
		# truck-wide total silently excluded every not-yet-packed box,
		# disagreeing with the per-stop totals above which DO count them.
		# Stops likewise dedupes by (customer, delivery_point) -- several
		# rows can share one real stop (see note above).
		unique_stops = {(p["customer"], p["delivery_point"]) for p in plan_items}
		totals = {
			"total_boxes_allocated": sum(p["boxes_allocated"] for p in plan_items),
			"total_boxes_packed": sum(o["boxes_packed"] for o in opl_stats_cache.values()),
			"total_boxes_staged": sum(o["boxes_staged"] for o in opl_stats_cache.values()),
			"total_boxes_loaded": sum(o["boxes_loaded"] for o in opl_stats_cache.values()),
			"total_boxes_to_load": sum(o["boxes_to_load"] for o in opl_stats_cache.values()),
			"total_stops": len(unique_stops),
		}

		response_data = {
			"delivery_date": str(tomorrow),
			"selected_vehicle": (loading_plan.get("vehicle") if loading_plan else "") or vehicle,
			"has_loading_plan": loading_plan is not None,
			"loading_plan_name": plan_name if loading_plan else None,
			"available_plans": available_plans,
			"plan_items": plan_items,
			"vehicles": vehicles,
			"totals": totals,
			"loading_sheet": {
				"name": ls_name if frappe.db.exists("Loading Sheet", ls_name) else None,
				"status": loading_sheet_status,
				"total_boxes": len(loaded_boxes),
				"loaded_boxes": loaded_boxes,
			},
		}

		frappe.response["message"] = {
			"status": "success",
			"message": "Loading data fetched successfully",
			"data": response_data,
		}

	except Exception as e:
		frappe.log_error("get_loading_data error: " + str(e))
		frappe.response["message"] = {"status": "error", "message": str(e), "data": {}}


def _plan_location(farm=None, location=None):
	"""The Loading Plan location for a station farm, an explicit location, or the
	caller's station (?station= / ?location=). None when none of them names Ravine or
	Karen (a Loading Plan's only locations)."""
	loc = _known_plan_location(location)
	if loc:
		return loc
	if farm:
		return _loading_location(farm)[0]
	return _known_plan_location(_station_location())


def _known_plan_location(value):
	"""Ravine / Karen for that name in any case, else None."""
	value = (value or "").strip().lower() if isinstance(value, str) else ""
	return {"ravine": "Ravine", "karen": "Karen"}.get(value)


def _plan_summary(doc):
	return {
		"name": doc.name,
		"delivery_date": str(doc.delivery_date),
		"location": doc.location,
		"vehicle": doc.vehicle or "",
		"items": len(doc.loading_plan_items),
	}


@frappe.whitelist(methods=["POST"])
def createLoadingPlan(
	vehicle: str,
	delivery_date: str | None = None,
	farm: str | None = None,
	location: str | None = None,
):
	"""Create the Loading Plan for a delivery date (default tomorrow, as the loading
	screen), the station's location and a truck, with the orders' Order Pick Lists as
	its rows -- what the Loading Plan form's "Fetch Orders" builds. A plan for that
	date, location and truck already there is returned (status "exists"), not doubled."""
	if not frappe.has_permission("Loading Plan", "create"):
		return {"status": "error", "message": _("You are not allowed to create a Loading Plan.")}
	delivery_date = delivery_date or frappe.utils.add_days(frappe.utils.today(), 1)
	plan_location = _plan_location(farm, location)
	if not plan_location:
		return {"status": "error", "message": _("No station location set.")}
	if not vehicle or not frappe.db.exists("Vehicle", vehicle):
		return {"status": "error", "message": _("Select a truck.")}

	existing = frappe.db.get_value(
		"Loading Plan",
		{"delivery_date": delivery_date, "location": plan_location, "vehicle": vehicle},
		"name",
	)
	if existing:
		doc = frappe.get_doc("Loading Plan", existing)
		return {
			"status": "exists",
			"message": _("{0} already has a loading plan for {1}.").format(vehicle, delivery_date),
			"data": _plan_summary(doc),
		}

	doc = frappe.new_doc("Loading Plan")
	doc.update({"delivery_date": delivery_date, "location": plan_location, "vehicle": vehicle})
	if not doc.fill_from_orders():
		return {
			"status": "error",
			"message": _("No orders with pick lists for {0} at {1}.").format(delivery_date, plan_location)
			if doc.flags.fill_message == "0 orders found"
			else (doc.flags.fill_message or "") + ".",
		}
	try:
		doc.insert()
	except frappe.DuplicateEntryError:
		frappe.clear_last_message()
		return {
			"status": "error",
			"message": _("A loading plan named {0} already exists.").format(doc.name),
		}
	return {
		"status": "success",
		"message": _("{0} created with {1} orders.").format(doc.name, len(doc.loading_plan_items)),
		"data": _plan_summary(doc),
	}


@frappe.whitelist(methods=["POST"])
def refreshLoadingPlan(plan: str):
	"""Re-fetch a Loading Plan's rows from its date and location's Order Pick Lists,
	as the form's "Fetch Orders" button does (rows replaced)."""
	if not plan or not frappe.db.exists("Loading Plan", plan):
		return {"status": "error", "message": _("Loading Plan not found.")}
	doc = frappe.get_doc("Loading Plan", plan)
	if not doc.has_permission("write"):
		return {"status": "error", "message": _("You are not allowed to change {0}.").format(plan)}
	if not doc.location:
		return {"status": "error", "message": _("{0} has no location.").format(plan)}
	before = len(doc.loading_plan_items)
	if not doc.fill_from_orders():
		return {
			"status": "error",
			"message": _("No orders with pick lists for {0} at {1}.").format(doc.delivery_date, doc.location)
			if doc.flags.fill_message == "0 orders found"
			else (doc.flags.fill_message or "") + ".",
		}
	doc.save()
	return {
		"status": "success",
		"message": _("{0} refreshed: {1} orders (was {2}).").format(
			doc.name, len(doc.loading_plan_items), before
		),
		"data": _plan_summary(doc),
	}


def _listed_opls(opl_names, sched):
	"""The OPLs a station lists for issuing / packing: those on a Packhouse Schedule
	(`sched`). A sales farm's own orders (Karen) are never on the Scheduler, so they
	are always listed, and so are sea freight orders: their pick lists are made when
	the packhouse receives the order (api/sea_freight.receive), not by scheduling.
	Quality B (webstore) pick lists likewise: they get their team when the order is
	submitted (quality_b.make_pick_lists) and never go on the Scheduler."""
	opl_names = list(opl_names)
	sea_freight = set()
	if opl_names:
		sea_freight = set(
			frappe.db.sql_list(
				"""SELECT o.name FROM `tabOrder Pick List` o
				JOIN `tabSales Order` so ON so.name = o.sales_order
				WHERE o.name IN %(o)s AND (so.custom_mode_of_transport = 'Sea Freight' OR o.quality_b = 1)""",
				{"o": tuple(opl_names)},
			)
		)
	from upande_packhouse.api.remote_transfer.scheduler import _own_packing_farms

	own_farms = tuple(_own_packing_farms())
	own = set()
	rest = [o for o in opl_names if o not in sched]
	if own_farms and rest:
		own = set(
			frappe.db.sql_list(
				"""SELECT o.name FROM `tabOrder Pick List` o
				JOIN `tabSales Order` so ON so.name = o.sales_order
				WHERE o.name IN %(o)s AND so.farm IN %(f)s""",
				{"o": tuple(rest), "f": own_farms},
			)
		)
	return {o for o in opl_names if o in sched or o in own or o in sea_freight}


@frappe.whitelist()
def fetchPicklists():
	try:
		# Optional ?date=YYYY-MM-DD to view a past day's picklists; defaults to today.
		requested_date = frappe.form_dict.get("date")
		today = requested_date if requested_date else frappe.utils.today()
		# With a station, the orders whose stock is at its farms -- packing happens where
		# the stock was issued. This used to filter on opl.farm, which is Kapkolia on
		# every order (and by the Employee group, "Ravine" for most staff at both sites).
		location = _list_location()

		# Filter by the Sales Order's DELIVERY date (pack today for tomorrow's
		# shipments), not the pick list creation date. `opl.sales_order` is the real
		# link; `order_name` is only a display label.
		from upande_packhouse import progressive

		result = frappe.db.sql(
			"""
                SELECT opl.name AS opl_name, opl.order_name AS order_name,
                       opl.item_group AS item_group, opl.custom_total_stems AS planned_stems,
                       opl.team AS team, opl.customer AS customer, opl.quality_b AS quality_b,
                       opl.docstatus AS docstatus
                FROM `tabOrder Pick List` opl
                INNER JOIN `tabSales Order` so ON so.name = opl.sales_order
                WHERE (opl.docstatus = 1 OR (%s AND opl.docstatus = 0)) AND so.delivery_date = %s
                ORDER BY opl.creation DESC LIMIT 500
            """,
			(1 if progressive.enabled() else 0, today),
			as_list=True,
		)
		# Progressive Issuing: a draft still waiting for buckets is packed box by box once it is open and
		# something of its complete boxes is issued
		progress_of = progressive.readiness_many([r[0] for r in result if not cint(r[7])])
		packing_draft = {
			o
			for o, st in progress_of.items()
			if st["open"]
			and frappe.db.exists(
				"Pick List Item", {"parent": o, "parenttype": "Order Pick List", "issued": 1}
			)
		}
		result = [r for r in result if cint(r[7]) or r[0] in packing_draft]
		where = _stock_locations([r[0] for r in result])
		if location:
			here = _stock_here([r[0] for r in result], location)
			result = [r for r in result if r[0] in here]
		# a sales farm's station: its own orders only
		mine = _for_station_farm([r[0] for r in result])
		result = [r for r in result if r[0] in mine]

		# NOTE: this used to hide an OPL once it was "fully packed" (packed >=
		# planned stems from the latest Farm Pack List), so a submitted/finished
		# order would vanish from this list entirely with no way to find it
		# again from the picking screen. Submitted OPLs are kept visible here
		# now — `opl.docstatus = 1` above already means only real, confirmed
		# pick lists show up; being fully packed is no longer a reason to hide
		# one.
		opl_names = [r[0] for r in result]

		# Packing takes an order once it is fully issued (not-found buckets don't count),
		# the same 100% the issue scan's schedule order uses.
		issue = _issue_progress(opl_names)
		packed = _packed_stems(opl_names)
		shorts = _short_info(opl_names)
		# ...or one with stems issued: it packs up to the issued stems, from Production
		# Settings > Start Packing From (Boxes), and the rest is packed as it is issued --
		# no confirmation. (Orders sent with the old Pack what's issued button stay listed too.)
		issued_now = _issued_stems(opl_names)
		pack_now = {o for o, st in issued_now.items() if st["issued"] > 0}
		pack_now |= packing_draft
		if opl_names and frappe.db.has_column("Order Pick List", "pack_issued_now"):
			pack_now |= set(
				frappe.get_all(
					"Order Pick List",
					filters={"name": ["in", opl_names], "pack_issued_now": 1},
					pluck="name",
				)
			)
		result = [
			r
			for r in result
			if r[0] in pack_now or (issue.get(r[0]) and issue[r[0]]["issued"] >= issue[r[0]]["total"])
		]
		stems = _issued_stems([r[0] for r in result])
		opl_names = [r[0] for r in result]
		# What the packer sees as issued: every bucket of the order, the ones not found
		# included -- an order sent to packing at 80% reads 80% (4/5), not 100% of the
		# buckets that were found.
		all_buckets = _all_bucket_counts(opl_names)

		# Varieties + stem lengths per OPL, for the picklist picker label
		# (customer · variety · stem length), same as the issuing screen.
		varieties_by_opl = {}
		lengths_by_opl = {}
		pairs_by_opl = {}
		if opl_names:
			variety_rows = frappe.get_all(
				"Pick List Item",
				filters={"parent": ["in", opl_names], "parenttype": "Order Pick List"},
				fields=["parent", "item_code", "stem_length"],
				distinct=True,
			)
			for vr in variety_rows:
				if vr.item_code:
					varieties_by_opl.setdefault(vr.parent, set()).add(vr.item_code)
					lens = pairs_by_opl.setdefault(vr.parent, {}).setdefault(vr.item_code, set())
					if vr.stem_length:
						lens.add(vr.stem_length)
				if vr.stem_length:
					lengths_by_opl.setdefault(vr.parent, set()).add(vr.stem_length)

		# Packhouse Schedule: each order's team and place, and the team's first order not
		# fully packed (Farm Pack List submitted) at the same location -- later ones wait for it.
		sched, first_open = {}, {}
		if opl_names:
			for sc in frappe.db.sql(
				"""SELECT pso.order_pick_list, pso.parent, ps.team, pso.sequence
				FROM `tabPackhouse Schedule Order` pso JOIN `tabPackhouse Schedule` ps ON ps.name = pso.parent
				WHERE pso.order_pick_list IN %(o)s ORDER BY ps.schedule_date ASC, ps.modified ASC""",
				{"o": tuple(opl_names)},
				as_dict=True,
			):
				sched[sc.order_pick_list] = sc
			parents = tuple({sc.parent for sc in sched.values()})
			if parents:
				open_rows = frappe.db.sql(
					"""SELECT pso.parent, pso.order_pick_list, pso.sequence
					FROM `tabPackhouse Schedule Order` pso
					JOIN `tabOrder Pick List` opl ON opl.name = pso.order_pick_list AND opl.docstatus = 1
					WHERE pso.parent IN %(p)s AND NOT """
					+ PACK_DONE_SQL,
					{"p": parents},
					as_dict=True,
				)
				where.update(_stock_locations([r.order_pick_list for r in open_rows]))
				for r in open_rows:
					k = (r.parent, where.get(r.order_pick_list))
					first_open[k] = min(first_open.get(k, 10**9), int(r.sequence or 0))
		pack_bypass = frappe.utils.cint(
			frappe.get_cached_doc("Production Settings").get(SEQUENCE_BYPASS["pack"])
		)

		# Only scheduled orders are packed here.
		listed = _listed_opls([r[0] for r in result], sched)
		opl_list = []
		for r in result:
			if r[0] not in listed:
				continue
			sc = sched.get(r[0])
			seq = int(sc.sequence or 0) if sc else 0
			waits = first_open.get((sc.parent, where.get(r[0])), 0) if sc else 0
			opl_list.append(
				dict(
					opl_name=r[0],
					order_name=r[1],
					item_group=r[2],
					team=r[4],
					customer=r[5],
					quality_b=cint(r[6]),
					# Progressive Issuing: a draft packed box by box -- its complete boxes of all of them
					progressive=(
						{k: progress_of[r[0]][k] for k in ("ready", "total")} if r[0] in progress_of else None
					),
					varieties=sorted(varieties_by_opl.get(r[0], set())),
					stem_lengths=sorted(lengths_by_opl.get(r[0], set())),
					variety_lengths=_variety_lengths(pairs_by_opl.get(r[0])),
					qty=r[3],
					issued_buckets=int((all_buckets.get(r[0]) or {}).get("issued") or issue[r[0]]["issued"]),
					total_buckets=int((all_buckets.get(r[0]) or {}).get("total") or issue[r[0]]["total"]),
					# By stems over the whole order (not-found buckets included).
					issued_pct=(stems.get(r[0]) or {}).get(
						"pct", round(100.0 * issue[r[0]]["issued"] / issue[r[0]]["total"])
					),
					packed_pct=_packed_pct(packed.get(r[0], 0), r[3]),
					# Sent to packing before all of it was issued: packing stops at the stems issued.
					issued_stems=(stems.get(r[0]) or {}).get("issued", 0),
					total_stems=(stems.get(r[0]) or {}).get("total", 0),
					issued_stem_pct=(stems.get(r[0]) or {}).get("pct", 100),
					packed_stems=packed.get(r[0], 0),
					schedule=seq,
					schedule_team=(sc.team if sc else "") or "",
					is_next=bool(sc) and waits == seq,
					waits_for=waits if not pack_bypass and waits and seq > waits else 0,
					short_pct=(shorts.get(r[0]) or {}).get("short_pct", 0),
					short_accepted=(shorts.get(r[0]) or {}).get("short_accepted", 0),
				)
			)

		# Schedule order: every team's #1, then #2 …, the unscheduled after -- and the
		# fully packed ones at the bottom whatever their place.
		opl_list.sort(
			key=lambda o: (o["packed_pct"] >= 100, not o["schedule"], o["schedule"], o["schedule_team"])
		)
		frappe.response["message"] = {"success": True, "data": opl_list, "count": len(opl_list)}
	except Exception as e:
		frappe.response["message"] = {"success": False, "error": str(e), "data": []}


@frappe.whitelist()
def fetchStockEntryByBunch():
	try:
		data = frappe.request.get_json()
		bunch_id = data.get("custom_bunch_id")
		action = data.get("action", "packing")  # Default to "packing" if not provided
		# The pick list being packed, when the app knows it. Optional: without it
		# the bunch's bucket is matched against every submitted pick list holding
		# it, which is the same answer for all but the rare re-allocated bucket.
		opl_name = (
			data.get("custom_order_pick_list")
			or data.get("order_pick_list")
			or data.get("opl_name")
			or data.get("pick_list_id")
		)

		if not bunch_id:
			frappe.throw(_("Bunch ID is required"))

		# Fetch Stock Entry with the given bunch_id
		stock_entries = frappe.get_all(
			"Stock Entry",
			filters={"custom_bunch_id": bunch_id},
			fields=[
				"name",
				"custom_stem_length",
				"custom_bucket_id",
				"custom_bunched_by",
				"custom_bunch_id",
				"custom_scanned_grading",
				"custom_scanned_packing",
				"custom_greenhouse",
				"stock_entry_type",
				"custom_graded_by",
				"to_warehouse",
				"posting_date",
				"posting_time",
			],
			limit=1,
		)

		# Initialize result variable
		result = {}

		# If no stock entry found
		if not stock_entries:
			if action == "packing":
				frappe.throw(
					_(
						"This bunch has not been graded in the system. Perform the grading scan on it to enable packing"
					)
				)
			elif action == "grading":
				# For grading action, return empty object
				result = {}
		else:
			stock_entry = stock_entries[0]

			# For packing action: check if already packed
			if action == "packing":
				if stock_entry.custom_scanned_packing:
					frappe.throw(_("This bunch has already been packed"))
				from upande_packhouse.api.sea_freight import not_dipped

				undipped = not_dipped(bunch_id)
				if undipped:
					frappe.throw(undipped)

			# Get item details from Stock Entry Detail child table
			items = frappe.get_all(
				"Stock Entry Detail",
				filters={"parent": stock_entry.name, "parenttype": "Stock Entry"},
				fields=["item_code", "qty", "uom"],
			)

			# Extract item details (assuming first item in the list is the main item)
			item_code = items[0].get("item_code") if items else None
			qty = items[0].get("qty") if items else 0
			uom = items[0].get("uom") if items else None

			# A downgraded bucket is packed at the ORDER's length while every bunch
			# in it still wears the QR label it was graded with. Report the length
			# this bunch may actually be packed at, so scanning the unchanged
			# label does not read as a mismatch; graded_stem_length keeps the
			# label's own value for display. An upgrade resolves to nothing and
			# still shows the graded length, so it still fails the app's check.
			packing_length, packing_detail = _bunch_packing_target(stock_entry, opl_name=opl_name)

			# Format the response as a single object (Map) to match your Flutter app's expectation
			result = {
				"name": stock_entry.name,
				"scanned_grading": stock_entry.custom_scanned_grading,  # Note: matches fromJson expectation
				"scanned_packing": stock_entry.custom_scanned_packing,  # Note: matches fromJson expectation
				"greenhouse": stock_entry.custom_greenhouse,  # Note: matches fromJson expectation
				"stock_entry_type": stock_entry.stock_entry_type,
				"graded_by": stock_entry.custom_graded_by,  # Note: matches fromJson expectation
				"bunch_id": stock_entry.custom_bunch_id,  # Note: matches fromJson expectation
				"stem_length": packing_length
				or stock_entry.custom_stem_length,  # Note: matches fromJson expectation
				# What the bunch was graded at, i.e. what its QR label reads.
				"graded_stem_length": stock_entry.custom_stem_length,
				"bucket": stock_entry.custom_bucket_id,
				"downgraded": bool(packing_detail.get("is_downgrade")),
				"bunch_size": stock_entry.custom_bunched_by,  # Note: matches fromJson expectation
				"to_warehouse": stock_entry.to_warehouse,
				"posting_date": stock_entry.posting_date,
				"posting_time": stock_entry.posting_time,
				# Item details
				"items": items,  # This will be used by fromJson to extract item_code and uom
			}

		frappe.response["message"] = result

	except Exception as e:
		frappe.log_error(f"Error fetching Stock Entry by Bunch ID: {bunch_id}", str(e))
		frappe.response["message"] = {"error": True, "message": str(e)}


@frappe.whitelist()
def getCurrentUserRoles():
	try:
		user = frappe.session.user
		rows = frappe.get_all(
			"Has Role",
			filters={"parent": user, "parenttype": "User"},
			fields=["role"],
		)
		roles = [r["role"] for r in rows if r.get("role")]
		frappe.response["data"] = {
			"user": user,
			# The app shows people by name, and most users cannot read their own
			# User record (only System Managers can), so the name comes from here.
			"full_name": frappe.utils.get_fullname(user),
			"roles": roles,
		}
	except Exception as e:
		frappe.log_error("getCurrentUserRoles error: " + str(e))
		frappe.response["http_status_code"] = 500
		frappe.response["data"] = {"error": str(e)}


@frappe.whitelist()
def getPostHarvestStaff():
	graders = frappe.get_all(
		"Employee",
		filters={"custom_farm": "Post Harvest", "designation": "Grader", "status": "Active"},
		fields=["name", "employee_name"],
		order_by="employee_name asc",
	)
	packers = frappe.get_all(
		"Employee",
		filters={"custom_farm": "Post Harvest", "designation": "Packer", "status": "Active"},
		fields=["name", "employee_name"],
		order_by="employee_name asc",
	)
	frappe.response["message"] = {"status": "success", "graders": graders, "packers": packers}


SEQUENCE_BYPASS = {"issue": "allow_issue_out_of_sequence", "pack": "allow_pack_out_of_sequence"}

# An order's place on the packing sequence is done once its Farm Pack List is submitted,
# or -- packing while waiting for a replacement (the pack_while_waiting_replacement
# Server Script submitted it with buckets not found) -- once its packing has started:
# the team packs what was issued and moves on; the replacement is packed into it later.
# Likewise an order only partly issued so far is done for now once every stem issued to it
# is packed (issued 80%, packed all 80%): the next order packs while the rest is issued.
PACK_DONE_SQL = """(EXISTS(SELECT 1 FROM `tabFarm Pack List` f
	      WHERE f.order_pick_list = pso.order_pick_list AND f.docstatus = 1)
	OR (opl.docstatus = 1 AND IFNULL(opl.short_accepted, 0) = 0
	    AND EXISTS(SELECT 1 FROM `tabFarm Pack List` f
	               WHERE f.order_pick_list = pso.order_pick_list AND f.docstatus = 0)
	    AND EXISTS(SELECT 1 FROM `tabPick List Item` nf
	               WHERE nf.parent = pso.order_pick_list AND nf.parenttype = 'Order Pick List'
	                 AND IFNULL(nf.not_found, 0) = 1))
	OR (EXISTS(SELECT 1 FROM `tabPick List Item` u
	           WHERE u.parent = pso.order_pick_list AND u.parenttype = 'Order Pick List'
	             AND COALESCE(u.bucket, '') != '' AND IFNULL(u.issued, 0) = 0)
	    AND (SELECT COALESCE(SUM(COALESCE(NULLIF(fi.stock_qty, 0), IFNULL(fi.bunch_qty, 0) * 10)), 0)
	         FROM `tabFarm Pack List` f
	         JOIN `tabFarm Packlist Item` fi ON fi.parent = f.name AND fi.parenttype = 'Farm Pack List'
	         WHERE f.order_pick_list = pso.order_pick_list AND f.docstatus < 2)
	        >= (SELECT SUM(IF(IFNULL(i.issued, 0) = 1, IFNULL(i.stock_qty, 0), 0)) FROM `tabPick List Item` i
	            WHERE i.parent = pso.order_pick_list AND i.parenttype = 'Order Pick List'
	              AND COALESCE(i.bucket, '') != '') - 0.5
	    AND (SELECT SUM(IF(IFNULL(i.issued, 0) = 1, IFNULL(i.stock_qty, 0), 0)) FROM `tabPick List Item` i
	         WHERE i.parent = pso.order_pick_list AND i.parenttype = 'Order Pick List'
	           AND COALESCE(i.bucket, '') != '') > 0))"""


def _schedule_blockers(opl_name, kind):
	"""The Packhouse Schedule per team: an order waits until every earlier order on its
	team's schedule is done -- fully issued (kind "issue": every bucket not marked
	not-found) or fully packed ("pack": its Farm Pack List submitted). Teams never wait
	on each other. Returns (team, sequence, [earlier sequence numbers not done]); no
	blockers when Production Settings allows this kind out of order."""
	if not opl_name or frappe.utils.cint(
		frappe.get_cached_doc("Production Settings").get(SEQUENCE_BYPASS[kind])
	):
		return None, 0, []
	from upande_packhouse.api.quality_b_receive import quality_b_issue_bypass

	if quality_b_issue_bypass(kind):
		return None, 0, []
	cur = frappe.db.sql(
		"""SELECT pso.parent, pso.sequence, ps.team FROM `tabPackhouse Schedule Order` pso
		JOIN `tabPackhouse Schedule` ps ON ps.name = pso.parent
		WHERE pso.order_pick_list = %s ORDER BY ps.schedule_date DESC LIMIT 1""",
		opl_name,
		as_dict=True,
	)
	if not cur or int(cur[0].sequence or 0) <= 1:
		return (cur[0].team, int(cur[0].sequence or 0), []) if cur else (None, 0, [])
	cur = cur[0]
	if kind == "pack":
		done_sql = (
			"""SELECT pso.sequence, pso.order_pick_list, """
			+ PACK_DONE_SQL
			+ """ AS done
		FROM `tabPackhouse Schedule Order` pso
		JOIN `tabOrder Pick List` opl ON opl.name = pso.order_pick_list AND opl.docstatus = 1
		WHERE pso.parent = %s AND pso.sequence < %s"""
		)
	else:
		done_sql = """SELECT pso.sequence, pso.order_pick_list,
		       SUM(IFNULL(pli.not_found, 0) = 0 AND IFNULL(pli.issued, 0) = 0) = 0 AS done
		FROM `tabPackhouse Schedule Order` pso
		JOIN `tabOrder Pick List` opl ON opl.name = pso.order_pick_list AND opl.docstatus = 1
		LEFT JOIN `tabPick List Item` pli ON pli.parent = pso.order_pick_list
		     AND pli.parenttype = 'Order Pick List' AND COALESCE(pli.bucket, '') != ''
		WHERE pso.parent = %s AND pso.sequence < %s
		GROUP BY pso.order_pick_list, pso.sequence"""
	# Karen and Ravine share teams, not orders: only earlier orders worked at the same
	# location (where their stock is) hold it back.
	earlier = frappe.db.sql(done_sql, (cur.parent, cur.sequence), as_dict=True)
	loc = _stock_locations([opl_name] + [r.order_pick_list for r in earlier])
	blockers = sorted(
		{
			int(r.sequence)
			for r in earlier
			if not int(r.done or 0) and loc.get(r.order_pick_list) == loc.get(opl_name)
		}
	)
	return cur.team, int(cur.sequence), blockers


def _issue_progress(opl_names):
	"""opl -> {total, issued} buckets (not-found ones left out): a bucket counts as
	issued once every row of it is."""
	out = {}
	if not opl_names:
		return out
	for r in frappe.db.sql(
		"""SELECT parent, bucket, MIN(IFNULL(issued, 0)) AS done
		FROM `tabPick List Item`
		WHERE parenttype = 'Order Pick List' AND parent IN %(o)s
		  AND COALESCE(bucket, '') != '' AND IFNULL(not_found, 0) = 0
		GROUP BY parent, bucket""",
		{"o": tuple(opl_names)},
		as_dict=True,
	):
		st = out.setdefault(r.parent, {"total": 0, "issued": 0})
		st["total"] += 1
		st["issued"] += 1 if int(r.done or 0) else 0
	return out


def _variety_lengths(by_variety):
	"""{variety: {lengths}} -> ["Wham (50cm)", "Fuchsiana (50cm, 60cm)"]."""
	return [
		"{0} ({1})".format(v, ", ".join(sorted(ls))) if ls else v
		for v, ls in sorted((by_variety or {}).items())
	]


def _packed_stems(opl_names):
	"""opl -> stems packed so far on its Farm Pack List."""
	if not opl_names:
		return {}
	return {
		r[0]: float(r[1] or 0)
		for r in frappe.db.sql(
			"""SELECT f.order_pick_list,
			       SUM(COALESCE(NULLIF(i.stock_qty, 0), IFNULL(i.bunch_qty, 0) * 10))
			FROM `tabFarm Pack List` f
			JOIN `tabFarm Packlist Item` i ON i.parent = f.name AND i.parenttype = 'Farm Pack List'
			WHERE f.order_pick_list IN %(o)s AND f.docstatus < 2
			GROUP BY f.order_pick_list""",
			{"o": tuple(opl_names)},
		)
	}


class IssuedCapError(frappe.ValidationError):
	"""Packing past what an order has issued so far (see _issued_cap_error)."""


def _all_bucket_counts(opl_names):
	"""opl -> {total, issued}: every bucket of the order, the ones not found included --
	what the line sees as issued (4 of 5 buckets is 80%, not 100% of the 4 found)."""
	out = {}
	if not opl_names:
		return out
	for b in frappe.db.sql(
		"""SELECT parent, COUNT(DISTINCT UPPER(bucket)) AS total,
		       COUNT(DISTINCT CASE WHEN IFNULL(issued, 0) = 1 THEN UPPER(bucket) END) AS issued
		FROM `tabPick List Item`
		WHERE parenttype = 'Order Pick List' AND parent IN %(o)s AND IFNULL(bucket, '') != ''
		GROUP BY parent""",
		{"o": tuple(opl_names)},
		as_dict=True,
	):
		out[b.parent] = b
	return out


def _issued_stems(opl_names):
	"""opl -> {issued, total, pct, moving}: stems of its bucket rows issued vs all of
	them, not-found ones included (the basis Pack While Waiting uses), and how many
	unissued rows are still coming by truck."""
	out = {}
	if not opl_names:
		return out
	for r in frappe.db.sql(
		"""SELECT parent,
		       SUM(IFNULL(stock_qty, 0)) AS total,
		       SUM(IF(IFNULL(issued, 0) = 1, IFNULL(stock_qty, 0), 0)) AS issued,
		       SUM(IFNULL(issued, 0) = 0 AND IFNULL(not_found, 0) = 0
		           AND (IFNULL(awaiting_transfer, 0) = 1 OR IFNULL(loaded_in_trolley, 0) = 1
		                OR IFNULL(in_transit, 0) = 1)) AS moving
		FROM `tabPick List Item`
		WHERE parenttype = 'Order Pick List' AND parent IN %(o)s AND COALESCE(bucket, '') != ''
		GROUP BY parent""",
		{"o": tuple(opl_names)},
		as_dict=True,
	):
		total = flt(r.total)
		issued = flt(r.issued)
		out[r.parent] = {
			"issued": issued,
			"total": total,
			"pct": round(100.0 * issued / total) if total else 0,
			"moving": int(r.moving or 0),
		}
	return out


def _can_pack_waiting(stems, short):
	"""pack_while_waiting_replacement's check, read-only: not completed short, nothing
	still coming by truck, some but not all of its stems issued."""
	if not stems or (short or {}).get("short_accepted") or stems["moving"]:
		return False
	return 0 < stems["issued"] < stems["total"]


def _pack_guide_plan(order_pick_list, sales_order):
	"""(ordered, packrate, box cap, pick lists) for the over-pack guard from the pick list's Packing
	Guide, or None without one. Keyed by (variety, length): ordered stems of the guide's lines, the
	largest box's stems, stems per box number, and every live pick list of the order whose guide
	shares a line with this one (they pack the same boxes)."""
	rows = order_pick_list.get("table_nade") or []
	lines = {r.get("sales_order_item") for r in rows if r.get("sales_order_item")}
	if not rows or not lines:
		return None

	box_cap = {}
	for r in rows:
		if not r.get("variety") or not r.get("box_number"):
			continue
		key = ((r.get("variety"), r.get("length") or ""), str(cint(r.get("box_number"))))
		box_cap[key] = box_cap.get(key, 0) + cint(r.get("stems"))
	packrate = {}
	for (item_key, _box), stems in box_cap.items():
		packrate[item_key] = max(packrate.get(item_key, 0), stems)

	ordered = {}
	for soi in frappe.get_all(
		"Sales Order Item",
		filters={"name": ("in", list(lines))},
		fields=["item_code", "custom_length", "custom_ordered_quantity", "qty", "conversion_factor"],
	):
		key = (soi.item_code, soi.custom_length or "")
		ordered[key] = ordered.get(key, 0) + (
			flt(soi.custom_ordered_quantity) or flt(soi.qty) * (flt(soi.conversion_factor) or 1)
		)

	opls = set(
		frappe.get_all(
			"Packing Guide",
			filters={
				"parenttype": "Order Pick List",
				"parentfield": "table_nade",
				"sales_order_item": ("in", list(lines)),
			},
			pluck="parent",
			distinct=True,
		)
	)
	opls = set(
		frappe.get_all(
			"Order Pick List",
			filters={"name": ("in", list(opls) or [""]), "sales_order": sales_order, "docstatus": ("!=", 2)},
			pluck="name",
		)
	)
	opls.add(order_pick_list.name)
	return ordered, packrate, box_cap, sorted(opls)


def _issued_cap_error(opl_name, packed, incoming):
	"""Why packing `incoming` more stems on `opl_name` (with `packed` already on it) is
	refused, or None: an order sent to packing before all of it was issued (Pack While
	Waiting) packs only the full boxes its issued buckets fill (_issued_full_boxes); one
	sent before it was fully allocated (Allow Partial Packing) packs complete boxes only. A mixed box or
	bunch split over several pick lists of the order counts them all: what is issued and packed on each."""
	siblings = _mix_siblings(opl_name)
	if len(siblings) > 1:
		packed = flt(packed) + _packed_on([o for o in siblings if o != opl_name])
	cap = _mix_cap(siblings)
	# a straight pick list with every stem issued is in the packer's hands, whatever the allocation rows
	# say (a mixed box or bunch still waits for its other lines)
	if (
		cap
		and cap["total"]
		and cap["issued"] >= cap["total"]
		and not any(frappe.db.get_value("Order Pick List", opl_name, ["mix_group", "bunch_group"]) or [])
	):
		return None
	boxes_error = _complete_boxes_error(opl_name, packed, incoming)
	if boxes_error:
		return boxes_error
	if not cap:
		return None
	# packed in full boxes only: what is issued so far packs as the boxes it fills
	boxes, stems = _issued_full_boxes(opl_name)
	if flt(packed) + flt(incoming) <= min(stems, cap["issued"]) + 0.001:
		return None
	return _(
		"Full boxes only: {0} stems ({1} box(es)) are issued so far. Pack the rest once more stock is issued."
	).format(int(min(stems, cap["issued"])), boxes)


def _mix_siblings(opl_name):
	"""`opl_name` and every other live pick list of its order in the same mix (or bunch) group: one mixed box or
	bunch whose lines were released on more than one pick list. Just `opl_name` for a straight pick list."""
	opl = frappe.db.get_value(
		"Order Pick List", opl_name, ["sales_order", "mix_group", "bunch_group"], as_dict=True
	)
	if not opl or not opl.sales_order or not (opl.mix_group or opl.bunch_group):
		return [opl_name]
	field = "mix_group" if opl.mix_group else "bunch_group"
	others = frappe.get_all(
		"Order Pick List",
		filters={
			"sales_order": opl.sales_order,
			field: opl.mix_group or opl.bunch_group,
			"docstatus": ["!=", 2],
			"name": ["!=", opl_name],
		},
		pluck="name",
		order_by="name",
	)
	return [opl_name, *others]


def _mix_cap(opl_names):
	"""_issued_stems of the pick lists together: {issued, total, ...} summed, or None when none has bucket rows."""
	caps = [c for c in _issued_stems(opl_names).values() if c]
	if not caps:
		return None
	issued = sum(c["issued"] for c in caps)
	total = sum(c["total"] for c in caps)
	return {
		"issued": issued,
		"total": total,
		"pct": round(100.0 * issued / total) if total else 0,
		"moving": sum(c["moving"] for c in caps),
	}


def _packed_on(opl_names):
	"""Stems packed on the pick lists' Farm Pack Lists."""
	if not opl_names:
		return 0.0
	return flt(
		frappe.db.sql(
			"""SELECT SUM(i.stock_qty) FROM `tabFarm Packlist Item` i
			JOIN `tabFarm Pack List` f ON f.name = i.parent
			WHERE f.order_pick_list IN %(o)s AND f.docstatus < 2""",
			{"o": tuple(opl_names)},
		)[0][0]
	)


def _issued_full_boxes(opl_name):
	"""(boxes, stems) of `opl_name` that may be packed from what is issued: per order line, the full
	boxes (its pack rate) its issued stems fill, and all of it once the line's buckets on this pick list
	are all issued (its last box may be the order's own part box). A mixed box or bunch takes every line
	of its group and packs as many boxes as its scarcest line fills; all of it once every line is fully
	issued. A pick list completed short packs what was issued."""
	opl = frappe.db.get_value(
		"Order Pick List",
		opl_name,
		["sales_order", "mix_group", "bunch_group", "short_accepted"],
		as_dict=True,
	)
	if not opl:
		return 0, 0.0
	on_pick = {}
	# a mixed box or bunch split over several pick lists of the order: the rows of them all
	for r in frappe.get_all(
		"Pick List Item",
		filters={
			"parent": ["in", _mix_siblings(opl_name)],
			"parenttype": "Order Pick List",
			"bucket": ["is", "set"],
		},
		fields=["sales_order_item", "stock_qty", "issued", "not_found"],
	):
		if not r.sales_order_item or cint(r.not_found):
			continue
		line = on_pick.setdefault(r.sales_order_item, {"total": 0.0, "issued": 0.0})
		line["total"] += flt(r.stock_qty)
		if cint(r.issued):
			line["issued"] += flt(r.stock_qty)
	issued = sum(x["issued"] for x in on_pick.values())
	if opl.short_accepted:
		return 0, issued
	grouped = bool(opl.mix_group or opl.bunch_group)
	lines = set(on_pick)
	if grouped:
		field = "custom_mix_group" if opl.mix_group else "custom_bunch_group"
		lines |= set(
			frappe.get_all(
				"Sales Order Item",
				filters={"parent": opl.sales_order, field: opl.mix_group or opl.bunch_group},
				pluck="name",
			)
		)
	if not lines:
		return 0, 0.0
	per_line = []  # (full boxes, stems per box, issued, fully issued)
	for so in frappe.get_all(
		"Sales Order Item",
		filters={"name": ("in", list(lines))},
		fields=[
			"name",
			"stock_qty",
			"custom_number_of_boxes",
			"custom_packrate",
			"custom_packrate_mixed_box",
			"custom_mixed_box",
			"custom_mixed_bunch",
		],
	):
		line = on_pick.get(so.name) or {"total": 0.0, "issued": 0.0}
		done = line["total"] > 0 and line["issued"] >= line["total"] - 0.001
		rate = flt(
			so.custom_packrate_mixed_box
			if cint(so.custom_mixed_box) or cint(so.custom_mixed_bunch)
			else so.custom_packrate
		)
		per_box = rate or flt(so.stock_qty) / (cint(so.custom_number_of_boxes) or 1)
		boxes = int(line["issued"] / per_box + 1e-9) if per_box > 0 else 0
		if per_box > 0 and cint(so.custom_number_of_boxes):
			boxes = min(boxes, cint(so.custom_number_of_boxes))
		per_line.append((boxes, per_box, line["issued"], done))
	if grouped:
		if all(d for _, _, _, d in per_line):
			return min(b for b, _, _, _ in per_line), issued
		boxes = min(b for b, _, _, _ in per_line)
		return boxes, boxes * sum(p for _, p, _, _ in per_line)
	boxes = sum(b for b, _, _, _ in per_line)
	stems = sum(i if (d or p <= 0) else b * p for b, p, i, d in per_line)
	return boxes, stems


def _complete_boxes_error(opl_name, packed, incoming):
	"""Production Settings > Allow Partial Packing: an order packing before all of it is allocated
	packs only the stems of its complete boxes; the cap rises as more is allocated."""
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2 import (
		complete_boxes,
		partial_packing_on,
	)

	if not opl_name or not partial_packing_on():
		return None
	opl = frappe.db.get_value(
		"Order Pick List",
		opl_name,
		["sales_order", "mix_group", "bunch_group", "short_accepted"],
		as_dict=True,
	)
	if not opl or opl.short_accepted:
		return None
	if opl.mix_group or opl.bunch_group:
		field = "custom_mix_group" if opl.mix_group else "custom_bunch_group"
		lines = frappe.get_all(
			"Sales Order Item",
			filters={"parent": opl.sales_order, field: opl.mix_group or opl.bunch_group},
			pluck="name",
		)
	else:
		lines = frappe.get_all(
			"Pick List Item",
			filters={"parent": opl_name, "parenttype": "Order Pick List"},
			pluck="sales_order_item",
			distinct=True,
		)
	lines = [x for x in lines if x]
	ordered = sum(
		flt(v) for v in frappe.get_all("Sales Order Item", filters={"name": ("in", lines)}, pluck="stock_qty")
	)
	boxes, stems = complete_boxes(lines, grouped=bool(opl.mix_group or opl.bunch_group))
	if not lines or stems >= ordered - 0.001 or flt(packed) + flt(incoming) <= stems + 0.001:
		return None
	return _(
		"Only {0} complete box(es) are allocated so far ({1} stems): pack the rest once more is allocated."
	).format(boxes, int(stems))


def _packed_pct(packed, planned):
	planned = flt(planned)
	return min(100, round(100.0 * packed / planned)) if planned > 0 else 0


def _issue_hub(opl=None):
	"""Where an order's buckets are issued: its sales farm (Remote Transfer Sales Farms),
	else the first one."""
	from upande_packhouse.api.transfer_control import opl_hub, transfer_hub

	return (opl_hub(opl) if opl else None) or transfer_hub(required=False)


def _row_farm(row):
	return (row.get("farm") or (row.get("source_warehouse") or "").split(" ")[0] or "").strip()


def _not_here_yet(row, hub):
	"""An unissued pick row whose bucket isn't at the sales farm yet: picked from another farm's store (with no
	sales farm known, flagged awaiting a transfer), and not shelved here."""
	if row.get("issued") or row.get("shelved") or row.get("custom_ready_for_packing"):
		return False
	# flagged awaiting at the farm that packs it (a Chepsito team's pick list, Chepsito's own bucket): here
	farm = _row_farm(row)
	if hub and farm:
		return farm != hub
	return bool(row.get("awaiting_transfer"))


_PLACES = ("farm", "trolley", "transit", "arrived", "here")


def _row_place(row, hub, submitted):
	"""Where an unissued, found pick row's bucket is, as Issuing sees it: "here" once Issuing lists it to scan
	(at the sales farm, and on a draft its own rows on the shelf), else still at a remote farm, on a trolley,
	on a truck, or off the truck at the sales farm but not shelved."""
	from upande_packhouse import progressive

	if not _not_here_yet(row, hub) and (submitted or not progressive.waiting_reason(row)):
		return "here"
	if row.get("arrived_at") and not cint(row.get("shelved")):
		return "arrived"
	if cint(row.get("in_transit")):
		return "transit"
	if cint(row.get("loaded_in_trolley")) and not cint(row.get("shelved")):
		return "trolley"
	return "farm"


def _scheduler_readiness(rows, hub, submitted, progress=None):
	"""An order's buckets by place, and its stage, on the rules Issuing uses (_not_here_yet, Progressive
	Issuing's box readiness `progress`). A bucket counts once (by its rows: issued once every row is, else
	the place of its furthest-behind row). stage: farm / transit / sales_farm / issued; ready = Issuing has
	a bucket of it to scan now."""
	by_bucket = {}
	for r in rows or []:
		by_bucket.setdefault((r.get("bucket") or r.get("name") or "").upper(), []).append(r)
	counts = dict.fromkeys((*_PLACES, "issued", "not_found"), 0)
	for rs in by_bucket.values():
		if all(cint(r.get("issued")) for r in rs):
			counts["issued"] += 1
			continue
		open_rows = [r for r in rs if not cint(r.get("issued"))]
		if any(cint(r.get("not_found")) for r in open_rows):
			counts["not_found"] += 1
			continue
		counts[min((_row_place(r, hub, submitted) for r in open_rows), key=_PLACES.index)] += 1
	total = len(by_bucket)
	issuable = submitted or bool(progress and progress.get("open"))
	ready = bool(counts["here"] and issuable)
	if counts["issued"] and not any(counts[p] for p in _PLACES):
		stage = "issued"
	elif ready:
		stage = "sales_farm"
	elif counts["farm"] or counts["trolley"]:
		stage = "farm"
	elif counts["transit"] or counts["arrived"]:
		stage = "transit"
	else:
		stage = "sales_farm" if counts["here"] else ""
	return {
		"stage": stage,
		"ready": ready,
		"total": total,
		"at_sales_farm": counts["here"] + counts["issued"],
		"buckets": counts,
		"boxes": {k: progress[k] for k in ("ready", "total", "open")}
		if progress and progress.get("total")
		else None,
	}


@frappe.whitelist()
def getReadySaleOrderItems():
	try:
		# Optional ?date=YYYY-MM-DD (defaults to today). Lists submitted Order Pick Lists
		# created that day that still have at least one UNISSUED bucket — one entry PER OPL
		# (an OPL is the unit of issuing; a Sales Order can have several OPLs, e.g. split by
		# team, and they must not be merged together in this list).
		requested_date = frappe.form_dict.get("date")
		day = requested_date if requested_date else frappe.utils.today()
		# Optional ?station=<farm>: only that station's location (Karen, or Ravine =
		# Kapkolia and its remote farms) -- the two share teams, not orders.
		location, sales_farm = _loading_location((frappe.form_dict.get("station") or "").strip())

		# Filter by the Sales Order DELIVERY date, not the pick list creation date.
		# Every order of the day: a station lists those with stock at its farms (below),
		# whichever location the order is for.
		so_names = frappe.get_all("Sales Order", filters={"delivery_date": day}, pluck="name")
		# the station's farm is the filter: a sales farm's orders (below), not its location's
		if _station_sales_farm():
			location = None
		farms = location_farms(location) if location else None
		ready_orders = (
			frappe.get_all(
				"Order Pick List",
				# Submitted, plus drafts with nothing still coming by truck (below): a draft
				# normally waits on a remote transfer the farms work (getFarmPlannedTrips).
				filters={"docstatus": 1, "sales_order": ["in", so_names]},
				fields=[
					"name",
					"order_name",
					"customer",
					"item_group",
					"team",
					"custom_total_stems",
					"docstatus",
					"quality_b",
				],
			)
			if so_names
			else []
		)

		# A draft whose transfers are all settled -- arrived, or marked not found at the
		# farm (waiting on a replacement) -- never submits, yet its buckets already here
		# must be issued: listed like a submitted order. One with a bucket still at a
		# farm or on the road stays off the list until it arrives.
		# Progressive Issuing: drafts still waiting for buckets that already have enough complete boxes
		from upande_packhouse import progressive

		progress_of = {}
		if progressive.enabled() and so_names:
			waiting = frappe.get_all(
				"Order Pick List",
				filters={"docstatus": 0, "sales_order": ["in", so_names]},
				fields=[
					"name",
					"order_name",
					"customer",
					"item_group",
					"team",
					"custom_total_stems",
					"docstatus",
					"quality_b",
				],
			)
			progress_of = {
				o: st
				for o, st in progressive.readiness_many([o.name for o in waiting]).items()
				if st["open"] or progressive.waiting_transfer(st)
			}
			ready_orders += [o for o in waiting if o.name in progress_of]
		drafts = [o.name for o in ready_orders if not o.docstatus]
		if drafts:
			moving = set(
				frappe.get_all(
					"Pick List Item",
					filters=[["parenttype", "=", "Order Pick List"], ["parent", "in", drafts]],
					or_filters=[
						["awaiting_transfer", "=", 1],
						["loaded_in_trolley", "=", 1],
						["in_transit", "=", 1],
					],
					pluck="parent",
				)
			)
			ready_orders = [
				o for o in ready_orders if o.docstatus or o.name not in moving or o.name in progress_of
			]

		# a sales farm's station: its own orders only
		mine = _for_station_farm([o.name for o in ready_orders])
		ready_orders = [o for o in ready_orders if o.name in mine]
		opl_names = [o.name for o in ready_orders]
		opls_with_unissued = set()
		on_the_way = {}  # opl -> {"buckets": n, "farms": {farm}} still at a remote farm or on the road
		# Production Settings: a pick list whose buckets are all still on their way is listed too, so they can be replaced
		show_waiting = cint(frappe.db.get_single_value("Production Settings", "issuing_show_waiting_buckets"))
		varieties_by_opl = {}
		lengths_by_opl = {}
		pairs_by_opl = {}  # opl -> variety -> stem lengths
		if opl_names:
			unissued_rows = frappe.get_all(
				"Pick List Item",
				filters={
					"parent": ["in", opl_names],
					"parenttype": "Order Pick List",
					"issued": 0,
					"not_found": 0,
				},
				fields=[
					"parent",
					"awaiting_transfer",
					"shelved",
					"custom_ready_for_packing",
					"farm",
					"source_warehouse",
				],
			)
			from upande_packhouse.api.transfer_control import opl_hubs

			hubs = {} if sales_farm else opl_hubs([r.parent for r in unissued_rows])
			for r in unissued_rows:
				hub = sales_farm or hubs.get(r.parent) or _issue_hub()
				# Listed once it has a bucket here to issue: one still at a remote farm
				# or on the truck can't be scanned yet -- and, with a station, one at this
				# station's farms (Karen's buckets are never issued at Kapkolia).
				if farms is not None and _row_farm(r) not in farms:
					continue
				if _not_here_yet(r, hub):
					w = on_the_way.setdefault(r.parent, {"buckets": 0, "farms": set()})
					w["buckets"] += 1
					if _row_farm(r):
						w["farms"].add(_row_farm(r))
					continue
				opls_with_unissued.add(r.parent)

			variety_rows = frappe.get_all(
				"Pick List Item",
				filters={"parent": ["in", opl_names], "parenttype": "Order Pick List"},
				fields=["parent", "item_code", "stem_length"],
				distinct=True,
			)
			for r in variety_rows:
				if r.item_code:
					varieties_by_opl.setdefault(r.parent, set()).add(r.item_code)
					lens = pairs_by_opl.setdefault(r.parent, {}).setdefault(r.item_code, set())
					if r.stem_length:
						lens.add(r.stem_length)
				if r.stem_length:
					lengths_by_opl.setdefault(r.parent, set()).add(r.stem_length)

		# Fully issued orders stay listed (at the bottom), so the line can see them done --
		# with a station, only where their stock was.
		progress = _issue_progress(opl_names)
		shorts = _short_info(opl_names)
		stock_here = _stock_here(opl_names, location) if location else None
		stems = _issued_stems(opl_names)
		all_buckets = _all_bucket_counts(opl_names)
		packing_issued = (
			set(
				frappe.get_all(
					"Order Pick List",
					filters={"name": ["in", opl_names], "pack_issued_now": 1},
					pluck="name",
				)
			)
			if opl_names and frappe.db.has_column("Order Pick List", "pack_issued_now")
			else set()
		)
		orders = []
		for opl in ready_orders:
			done = progress.get(opl.name) or {"total": 0, "issued": 0}
			finished = done["total"] and done["issued"] >= done["total"]
			if stock_here is not None and finished and opl.name not in stock_here:
				continue
			# a pick list waiting for a transfer is listed with nothing here yet: it shows what it waits for
			# a submitted one whose remaining buckets are all still coming stays listed too
			if (
				opl.name not in opls_with_unissued
				and not finished
				and opl.name not in progress_of
				and not ((opl.docstatus or show_waiting) and opl.name in on_the_way)
			):
				continue
			coming = on_the_way.get(opl.name) or {"buckets": 0, "farms": set()}
			shown = all_buckets.get(opl.name) or done
			orders.append(
				{
					"opl_name": opl.name,
					"name": opl.get("order_name") or opl.name,
					"customer": opl.get("customer"),
					"custom_item_group": [opl.get("item_group")] if opl.get("item_group") else [],
					"custom_team": [opl.get("team")] if opl.get("team") else [],
					"varieties": sorted(varieties_by_opl.get(opl.name, set())),
					"stem_lengths": sorted(lengths_by_opl.get(opl.name, set())),
					# "Wham (50cm)", "Fuchsiana (50cm, 60cm)": each variety with its own lengths.
					"variety_lengths": _variety_lengths(pairs_by_opl.get(opl.name)),
					"qty": opl.get("custom_total_stems"),
					# Shown: every bucket, not-found ones included (4/5 = 80%). issue_done is
					# the schedule's "done" (not-found buckets don't hold the team back).
					"issued_buckets": int(shown["issued"] or 0),
					"total_buckets": int(shown["total"] or 0),
					"issued_pct": round(100.0 * int(shown["issued"] or 0) / int(shown["total"]))
					if shown["total"]
					else 0,
					"issue_done": bool(finished),
					# Stems issued of all its buckets' stems (not-found ones too), and whether it
					# can go to packing with that now (Pack While Waiting's own rules).
					"issued_stems": (stems.get(opl.name) or {}).get("issued", 0),
					"total_stems": (stems.get(opl.name) or {}).get("total", 0),
					"issued_stem_pct": (stems.get(opl.name) or {}).get("pct", 0),
					"moving_rows": (stems.get(opl.name) or {}).get("moving", 0),
					# buckets not at the sales farm yet (remote farm / trolley / truck), and from where
					"coming_buckets": coming["buckets"],
					"coming_from": sorted(coming["farms"]),
					"nothing_here": opl.name in on_the_way and opl.name not in opls_with_unissued,
					# the app read the percentage setting, gone now: 0 keeps older app versions working
					"pack_waiting_pct": 0,
					# Already sent to packing with what was issued: packing it, and the rest
					# is issued here as it is found (nothing marked not found).
					"pack_issued_now": 1 if opl.name in packing_issued else 0,
					"pack_waiting": opl.name not in packing_issued
					and _can_pack_waiting(stems.get(opl.name), shorts.get(opl.name)),
					# A draft listed here has buckets a farm marked not found: replace them, or
					# complete the order short (completeOplShort).
					"draft": 0 if opl.docstatus else 1,
					# a webstore (Quality B) order: Grade B flowers, replaced from Grade B buckets only
					"quality_b": cint(opl.get("quality_b")),
					# Progressive Issuing: issued box by box while its other buckets are on their way
					"progressive": (
						{
							**{k: progress_of[opl.name][k] for k in ("ready", "total", "start_from", "open")},
							"waiting": progressive.closed_reason(progress_of[opl.name]),
						}
						if opl.name in progress_of
						else None
					),
					**{
						k: v
						for k, v in (shorts.get(opl.name) or {}).items()
						if k in ("not_found", "short_stems", "short_pct", "short_accepted")
					},
				}
			)
		# The Packhouse Schedule: each order's team and place (its latest schedule), the
		# team's next order flagged, listed in sequence steps (every team's #1, then #2 …)
		# with the unscheduled after -- issuing holds the schedule's order.
		sched = {}
		if orders:
			for r in frappe.db.sql(
				"""SELECT pso.order_pick_list, pso.parent, ps.team, pso.sequence FROM `tabPackhouse Schedule Order` pso
				JOIN `tabPackhouse Schedule` ps ON ps.name = pso.parent
				WHERE pso.order_pick_list IN %(o)s ORDER BY ps.schedule_date ASC, ps.modified ASC""",
				{"o": tuple(o["opl_name"] for o in orders)},
				as_dict=True,
			):
				sched[r.order_pick_list] = r
		# A team's next order is the lowest one on its schedule not fully issued -- drafts
		# and submitted orders together, as the issue scan enforces -- not the lowest
		# one in this (sales or remote) list.
		# Only the order's own location's orders (drafts too) count: Karen's orders never
		# wait behind Ravine's on a shared team schedule.
		nxt = {}
		where = {}
		parents = tuple({sc.parent for sc in sched.values()})
		if parents:
			team_rows = frappe.db.sql(
				"""SELECT pso.parent, pso.order_pick_list, pso.sequence,
				       SUM(IFNULL(pli.not_found, 0) = 0) AS total,
				       SUM(IFNULL(pli.not_found, 0) = 0 AND IFNULL(pli.issued, 0) = 1) AS done
				FROM `tabPackhouse Schedule Order` pso
				JOIN `tabOrder Pick List` opl ON opl.name = pso.order_pick_list AND opl.docstatus = 1
				LEFT JOIN `tabPick List Item` pli ON pli.parent = pso.order_pick_list
				     AND pli.parenttype = 'Order Pick List' AND COALESCE(pli.bucket, '') != ''
				WHERE pso.parent IN %(p)s
				GROUP BY pso.parent, pso.order_pick_list, pso.sequence""",
				{"p": parents},
				as_dict=True,
			)
			where = _stock_locations([r.order_pick_list for r in team_rows] + [o["opl_name"] for o in orders])
			for lo in team_rows:
				k = (lo.parent, where.get(lo.order_pick_list))
				if int(lo.done or 0) < int(lo.total or 0) and int(lo.sequence or 0) < nxt.get(k, 10**9):
					nxt[k] = int(lo.sequence or 0)
		bypass = frappe.utils.cint(frappe.get_cached_doc("Production Settings").get(SEQUENCE_BYPASS["issue"]))
		# Only scheduled orders are issued here.
		listed = _listed_opls([o["opl_name"] for o in orders], sched)
		orders = [o for o in orders if o["opl_name"] in listed]
		for o in orders:
			sc = sched.get(o["opl_name"])
			o["schedule"] = int(sc.sequence or 0) if sc else 0
			o["schedule_team"] = (sc.team if sc else "") or ""
			k = (sc.parent, where.get(o["opl_name"])) if sc else None
			o["is_next"] = bool(sc) and nxt.get(k) == o["schedule"]
			# The team's earlier order (same location) not fully issued yet: this one can't be scanned.
			first_open = nxt.get(k) if sc else None
			o["waits_for"] = (
				first_open
				if not bypass and first_open and o["schedule"] > first_open and not o["issue_done"]
				else 0
			)
		orders.sort(
			key=lambda o: (
				o["issue_done"],
				not o["schedule"],
				o["schedule"],
				o["schedule_team"],
				o["name"],
				o["opl_name"],
			)
		)

		frappe.response["orders"] = orders
		frappe.response["message"] = "Found " + str(len(orders)) + " pick lists ready for packing"
	except Exception as error:
		frappe.log_error("Fetch Ready Orders Error: " + str(error))
		frappe.throw(_("Error fetching ready orders:") + " " + str(error))


@frappe.whitelist()
def getReadySaleOrderItemsData():
	try:
		opl_name = frappe.form_dict.get("opl_name")
		order_name = frappe.form_dict.get("custom_order_name")

		if not opl_name and not order_name:
			frappe.throw(_("opl_name is required. Please provide the 'opl_name' parameter."))

		if opl_name:
			# Scope strictly to this ONE Order Pick List — a Sales Order can have
			# several OPLs sharing the same order_name, and they must stay separate
			# so issuing one never pulls in another OPL's buckets.
			from upande_packhouse import progressive

			matching_opls = (
				[opl_name]
				if frappe.db.exists("Order Pick List", {"name": opl_name, "docstatus": 1})
				# Progressive Issuing: a draft still waiting for buckets, issued box by box (listed while it waits)
				or (progressive.enabled() and _waiting_or_open(opl_name))
				else []
			)
		else:
			# Legacy fallback: match by the free-text order_name field. Kept only for
			# callers that predate opl_name; it can span multiple OPLs of one order.
			order_name = " ".join(order_name.split())
			all_opls = frappe.get_all(
				"Order Pick List",
				fields=["name", "order_name", "sales_order"],
				filters={"docstatus": ["<", 2]},
			)
			matching_opls = []
			for opl in all_opls:
				if opl.order_name:
					normalized = " ".join(opl.order_name.split())
					if normalized == order_name:
						matching_opls.append(opl.name)

		if not matching_opls:
			frappe.response["packing_list"] = []
			frappe.response["message"] = f"No submitted Order Pick List found for: {opl_name or order_name}"
		else:
			# Team each OPL is assigned to (shown to the issuer so they hand the
			# buckets to the right team).
			opl_team = {}
			for opl in frappe.get_all(
				"Order Pick List", filters={"name": ["in", matching_opls]}, fields=["name", "team"]
			):
				opl_team[opl.name] = opl.team or ""

			# Fetch ALL buckets for the order (issued + unissued) so the app can
			# show issuing progress; the app hides issued ones from the scan list.
			pick_list_items = frappe.get_all(
				"Pick List Item",
				# Drafts too (an order waiting on a remote transfer is a draft):
				# getReadySaleOrderItems lists them once a bucket is here to issue.
				filters={
					"parent": ["in", matching_opls],
					"docstatus": ["<", 2],
					"parenttype": "Order Pick List",
				},
				fields=[
					"name",
					"item_code",
					"bucket",
					"stem_length",
					"shelf",
					"custom_sale_order_item",
					"stock_qty",
					"qty",
					"parent as opl_name",
					"custom_ready_for_packing",
					"issued",
					"awaiting_transfer",
					"shelved",
					"not_found",
					"rejected",
					"farm",
					"source_warehouse",
					"creation",
				],
				order_by="creation desc",
			)

			if not pick_list_items:
				frappe.response["packing_list"] = []
				frappe.response["message"] = f"No pick list items found for order: {order_name}"
			else:
				packing_list = []
				show_waiting = cint(
					frappe.db.get_single_value("Production Settings", "issuing_show_waiting_buckets")
				)
				# "Here" is the station's sales farm (?station=): at Karen a bucket picked
				# from Kapkolia's shelves is not here. Without a station, the transfer hub.
				st_loc, st_farm = _loading_location((frappe.form_dict.get("station") or "").strip())
				hub = st_farm or _issue_hub(
					next((p.get("opl_name") for p in pick_list_items if p.get("opl_name")), None)
				)
				st_farms = location_farms(st_loc) if st_loc else None

				# Progressive Issuing: which buckets of a draft pick list sit only in boxes that are not complete
				from upande_packhouse import progressive

				drafts = [
					o for o in matching_opls if frappe.db.get_value("Order Pick List", o, "docstatus") == 0
				]
				progress_of = progressive.readiness_many(drafts)
				box_state = {}
				for o, st in progress_of.items():
					per_bucket = {}
					rows_of = {}
					for r in frappe.get_all(
						"Pick List Item",
						filters={"parent": o, "parenttype": "Order Pick List"},
						fields=list(progressive.ROW_FIELDS),
					):
						rows_of.setdefault(r.bucket, []).append(r)
					# a bucket on the shelf here is issued now, its box complete or not: only its own rows count
					for b, rs in rows_of.items():
						per_bucket[b] = progressive.bucket_reason(rs)
					# not open yet: nothing of it is issued, every bucket waits
					if not st["open"]:
						per_bucket = {b: progressive.closed_reason(st) for b in per_bucket}
					box_state[o] = per_bucket
				for pli in pick_list_items:
					# Another location's bucket (a Karen order picked from Kapkolia, seen at
					# Karen): that station issues it, not this one.
					if st_farms is not None and _row_farm(pli) not in st_farms:
						continue
					so_item_info = None
					try:
						so_item_info = frappe.get_doc("Sales Order Item", pli.custom_sale_order_item)
					except:
						continue

					downgrade_to = None
					if so_item_info and so_item_info.custom_length and pli.stem_length:
						try:
							so_length = int(so_item_info.custom_length.replace("cm", "").strip())
							pli_length = int(pli.stem_length.replace("cm", "").strip())
							if pli_length > so_length:
								downgrade_to = so_item_info.custom_length
						except:
							pass

					qty_stems = pli.stock_qty or pli.qty or 0

					packing_item = {
						"variety": pli.item_code,
						"bucket": pli.bucket,
						"stem_length": pli.stem_length,
						"shelf": pli.shelf,
						"custom_sale_order_item": pli.custom_sale_order_item,
						"opl_name": pli.opl_name,
						"team": opl_team.get(pli.opl_name) or "Unassigned",
						"qty": qty_stems,
						"mixed": 1 if so_item_info and so_item_info.custom_mixed_box else 0,
						"downgrade_to": downgrade_to,
						"is_ready": True,
						"is_issued": 1 if pli.issued else 0,
						"was_marked_ready": pli.custom_ready_for_packing or 0,
					}
					# From a remote farm and not here yet: the app shows it waiting for
					# transfer and the issue scan refuses it until it is shelved.
					if pli.not_found:
						# Marked not found at its farm: never coming -- replace it, or
						# complete the order short.
						packing_item["not_found"] = 1
						packing_item["is_ready"] = False
						# rejected whole in Coldroom QC (in Rejects, not lost): the app says so, Replace as for not found
						packing_item["rejected"] = 1 if pli.get("rejected") else 0
					elif _not_here_yet(pli, hub):
						packing_item["waiting_transfer"] = 1
						packing_item["transfer_farm"] = _row_farm(pli)
						# Production Settings: listed while still on its way, so one that never comes can be replaced
						if show_waiting:
							packing_item["show_while_waiting"] = 1

					# Progressive Issuing: on a draft, a bucket none of whose boxes is complete is greyed out
					if box_state.get(pli.opl_name) and pli.bucket in box_state[pli.opl_name]:
						why = box_state[pli.opl_name][pli.bucket]
						if why:
							packing_item["box_waiting"] = why
							packing_item["is_ready"] = False
					packing_list.append(packing_item)

				# A bucket reported not found (at its farm, or here) -- or the one replacing it: the report, the
				# shelf the QC scanned and its photo, who and when
				from upande_packhouse.api import not_found_report

				nf_reports = not_found_report.reports([(p["opl_name"], p["bucket"]) for p in packing_list])
				for p in packing_list:
					if (p["opl_name"], p["bucket"]) in nf_reports:
						p["not_found_report"] = nf_reports[(p["opl_name"], p["bucket"])]

				# The stems the bucket holds on its shelf: more than the order takes, and the issuer takes only
				# the order's stems and puts the bucket back
				waiting_buckets = list(
					{p["bucket"] for p in packing_list if p["bucket"] and not p["is_issued"]}
				)
				if waiting_buckets:
					# a bucket id is reused: only its shelf row of this variety counts (the latest one)
					on_shelf = {}
					for bucket_id, variety, stems in frappe.db.sql(
						"""SELECT bucket_id, variety, stem_qty FROM `tabShelf Item`
						   WHERE bucket_id IN %(b)s ORDER BY modified""",
						{"b": tuple(waiting_buckets)},
					):
						on_shelf[(bucket_id.upper(), variety)] = flt(stems)
					for p in packing_list:
						key = ((p["bucket"] or "").upper(), p["variety"])
						if not p["is_issued"] and key in on_shelf:
							p["bucket_stems"] = on_shelf[key]

				frappe.response["packing_list"] = packing_list
				frappe.response["progressive"] = {
					o: {k: st[k] for k in ("total", "ready", "start_from", "open")}
					for o, st in progress_of.items()
				}
				frappe.response["message"] = f"Found {len(packing_list)} buckets"

	except Exception as error:
		frappe.log_error(f"Packing List Error: {error!s}")
		frappe.response["packing_list"] = []
		frappe.response["message"] = f"Error generating packing list: {error!s}"


@frappe.whitelist()
def getSchedulerData():
	# Packhouse Scheduler
	# API: getSchedulerData
	# Returns OPLs for a given delivery date with child table items (transfer status + timestamps)

	delivery_date = frappe.form_dict.get("delivery_date") or frappe.utils.today()

	try:
		opls = frappe.db.sql(
			"""
            SELECT
                opl.name,
                opl.customer,
                opl.order_name,
                opl.farm,
                opl.team,
                opl.custom_total_stems,
                NULL AS custom_issuing_percentage,
                NULL AS custom_status,
                NULL AS custom_truck_details,
                NULL AS custom_consignee,
                opl.sales_order,
                opl.date_created,
                opl.docstatus,

                IFNULL(bl.box_count, 0)     AS box_labels_count,
                IFNULL(bl.staged_count, 0)  AS staged_boxes,
                IFNULL(ls.loaded_count, 0)  AS loaded_boxes

            FROM `tabOrder Pick List` opl
            LEFT JOIN `tabSales Order` so ON so.name = opl.sales_order
            LEFT JOIN (
                SELECT bl_i.order_pick_list AS opl_name,
                       COUNT(bl_i.name) AS box_count,
                       SUM(CASE WHEN bl_i.loaded = 1 THEN 1 ELSE 0 END) AS staged_count
                FROM `tabBox Label` bl_i
                GROUP BY bl_i.order_pick_list
            ) bl ON bl.opl_name = opl.name
            LEFT JOIN (
                SELECT bl_ls.order_pick_list AS opl_name,
                       SUM(CASE WHEN 1 = 1 THEN 1 ELSE 0 END) AS loaded_count
                FROM `tabLoading Sheet Item` lsi
                INNER JOIN `tabBox Label` bl_ls ON bl_ls.name = lsi.box_label_link
                GROUP BY bl_ls.order_pick_list
            ) ls ON ls.opl_name = opl.name

            WHERE opl.docstatus IN (0, 1)
              AND (
                  so.delivery_date = %(delivery_date)s
                  OR (opl.sales_order IS NULL AND opl.date_created = %(delivery_date)s)
                  OR (opl.sales_order = '' AND opl.date_created = %(delivery_date)s)
              )
            ORDER BY opl.customer, opl.name
        """,
			{"delivery_date": delivery_date},
			as_dict=True,
		)
		# The station's location only (Karen and Ravine share teams, not orders).
		location = _list_location()
		if location:
			where = _opl_locations([o["name"] for o in opls])
			opls = [o for o in opls if where.get(o["name"]) == location]
		# a sales farm's station: its own orders only
		mine = _for_station_farm([o["name"] for o in opls])
		opls = [o for o in opls if o["name"] in mine]
		# Only scheduled orders, as in issuing and packing.
		if opls:
			on_schedule = set(
				frappe.db.sql_list(
					"""SELECT DISTINCT order_pick_list FROM `tabPackhouse Schedule Order`
					WHERE order_pick_list IN %(o)s""",
					{"o": tuple(o["name"] for o in opls)},
				)
			)
			listed = _listed_opls([o["name"] for o in opls], on_schedule)
			opls = [o for o in opls if o["name"] in listed]

		opl_names = [o["name"] for o in opls]
		items_map = {}
		if opl_names:
			CHUNK = 50
			for i in range(0, len(opl_names), CHUNK):
				chunk = opl_names[i : i + CHUNK]
				placeholders = ", ".join(["%s"] * len(chunk))
				# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
				items = frappe.db.sql(
					f"""
                    SELECT
                        name, parent, idx, item_code, item_name,
                        shelf, bucket, warehouse, farm, source_warehouse,
                        stem_length, stock_qty, custom_box_id,
                        awaiting_transfer,
                        loaded_in_trolley, trolley_id,
                        in_transit, transit_truck,
                        shelved, issued, not_found, arrived_at,
                        custom_ready_for_packing,
                        sales_order_item,
                        modified
                    FROM `tabPick List Item`
                    WHERE parent IN ({placeholders})
                      AND parenttype = 'Order Pick List'
                    ORDER BY parent, idx
                """,
					chunk,
					as_dict=True,
				)
				for item in items:
					p = item["parent"]
					if p not in items_map:
						items_map[p] = []
					# Convert modified to string for JSON
					if item.get("modified"):
						item["modified"] = str(item["modified"])
					items_map[p].append(item)

		# Specs + packrate from the Sales Order Items the OPL's lines reference.
		soi_names = []
		for p in items_map:
			rows = items_map[p]
			j = 0
			while j < len(rows):
				si = rows[j].get("sales_order_item")
				if si and si not in soi_names:
					soi_names = soi_names + [si]
				j = j + 1
		soi_map = {}
		if soi_names:
			for i in range(0, len(soi_names), 50):
				chunk = soi_names[i : i + 50]
				placeholders = ", ".join(["%s"] * len(chunk))
				# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
				srows = frappe.db.sql(
					f"""
                    SELECT name, item_code, custom_line, custom_length,
                           custom_number_of_boxes, custom_box_type
                    FROM `tabSales Order Item`
                    WHERE name IN ({placeholders})
                """,
					chunk,
					as_dict=True,
				)
				for sr in srows:
					soi_map[sr["name"]] = sr

		for opl in opls:
			opl["locations"] = items_map.get(opl["name"], [])
			opl["box_labels_count"] = int(opl.get("box_labels_count") or 0)
			opl["staged_boxes"] = int(opl.get("staged_boxes") or 0)
			opl["loaded_boxes"] = int(opl.get("loaded_boxes") or 0)
			specs = []
			seen_si = {}
			boxes_total = 0
			locs = opl["locations"]
			k = 0
			while k < len(locs):
				si = locs[k].get("sales_order_item")
				if si and si in soi_map and si not in seen_si:
					seen_si[si] = 1
					sr = soi_map[si]
					bx = int(sr.get("custom_number_of_boxes") or 0)
					boxes_total = boxes_total + bx
					specs = specs + [
						{
							"spec": sr.get("custom_line"),
							"variety": sr.get("item_code"),
							"length": sr.get("custom_length"),
							"box_type": sr.get("custom_box_type"),
							"boxes": bx,
						}
					]
				k = k + 1
			opl["specs"] = specs
			opl["planned_boxes"] = boxes_total
			ts = 0
			try:
				ts = int(float(opl.get("custom_total_stems") or 0))
			except:
				ts = 0
			opl["packrate"] = int(round(ts / boxes_total)) if boxes_total > 0 else 0

		# each order's sales farm: where its stock is packed (At Chepsito, At Kapkolia ...)
		from upande_packhouse.api.transfer_control import opl_hubs

		hubs = opl_hubs([o["name"] for o in opls])
		# What Issuing has ready of each order, on its own rules: the station's sales farm is "here", and a
		# draft's boxes as Progressive Issuing reads them
		from upande_packhouse import progressive

		st_farm = _loading_location((frappe.form_dict.get("station") or "").strip())[1]
		progress_of = (
			progressive.readiness_many([o["name"] for o in opls if not cint(o.get("docstatus"))])
			if progressive.enabled()
			else {}
		)
		for o in opls:
			o["sales_farm"] = hubs.get(o["name"]) or ""
			o["readiness"] = _scheduler_readiness(
				o["locations"],
				st_farm or o["sales_farm"] or _issue_hub(),
				cint(o.get("docstatus")) == 1,
				progress_of.get(o["name"]),
			)
		frappe.response["message"] = {"success": True, "data": opls, "date": delivery_date}
	except Exception as e:
		frappe.log_error("getSchedulerData error: " + str(e))
		frappe.response["message"] = {"success": False, "error": str(e), "data": []}


@frappe.whitelist()
def getSchedulerMeta():
	# Frappe Server Script (Type: API), api_method = getSchedulerMeta
	# Companion read endpoint for the Packhouse Scheduler page.
	# Returns the global takt threshold + the persisted queue order (schedule_number)
	# for the supplied OPL names. getSchedulerData (app method) does not return these.
	# Payload: { "names": ["OPL-xxx", ...] }
	# Constraints: no return/def/import/+=/.append — use list=list+[x], dict[k]=v

	frappe.response["message"] = {"success": False, "error": "Script failed"}

	try:
		# names arrive as a "|~|"-joined string (safe_exec blocks json/imports)
		names_raw = frappe.form_dict.get("names") or ""
		names = []
		parts = names_raw.split("|~|")
		p = 0
		while p < len(parts):
			v = parts[p].strip()
			if v != "":
				names = names + [v]
			p = p + 1

		takt = frappe.db.get_single_value("Production Settings", "takt_time") or 0

		schedule = {}
		created = {}
		where = {}
		if names and isinstance(names, list) and len(names) > 0:
			rows = frappe.get_all(
				"Order Pick List",
				filters=[["name", "in", names]],
				fields=["name", "schedule_number", "creation"],
			)
			i = 0
			while i < len(rows):
				r = rows[i]
				num = 0
				try:
					num = int(float(r.schedule_number or 0))
				except:
					num = 0
				schedule[r.name] = num
				created[r.name] = str(r.creation)
				i = i + 1
			# The number the packhouse works to: the order's place on its team's latest
			# Packhouse Schedule (OPL.schedule_number is an old global number, mostly 0).
			for r in frappe.db.sql(
				"""SELECT pso.order_pick_list, pso.sequence FROM `tabPackhouse Schedule Order` pso
				JOIN `tabPackhouse Schedule` ps ON ps.name = pso.parent
				WHERE pso.order_pick_list IN %(o)s ORDER BY ps.schedule_date ASC, ps.modified ASC""",
				{"o": tuple(names)},
				as_dict=True,
			):
				if int(r.sequence or 0):
					schedule[r.order_pick_list] = int(r.sequence)
			# Where each order's stock is, as the Scheduler ranks it: issued, at the hub
			# (Kapkolia -- issue these first), or still coming from a remote farm.
			from upande_packhouse.api.remote_transfer.scheduler import _tiers

			for op, t in _tiers(names).items():
				where[op] = "issued" if t[0] == 0 else ("hub" if t[0] == 1 else "remote")

		# Packed signal = a Farm Pack List exists for the OPL (draft OR submitted).
		# Workflow: Ready = OPL submitted but packing not yet started. The moment packing
		# starts a Farm Pack List is created; it stays DRAFT until the user submits it, but
		# its mere existence means the order has moved into packing -> Packed. So a draft
		# pack list counts as packed (docstatus != 2 excludes only cancelled).
		packed = {}
		if names and isinstance(names, list) and len(names) > 0:
			fpls = frappe.get_all(
				"Farm Pack List",
				filters=[["order_pick_list", "in", names], ["docstatus", "!=", 2]],
				fields=["order_pick_list"],
			)
			q = 0
			while q < len(fpls):
				on = fpls[q].order_pick_list
				if on:
					packed[on] = 1
				q = q + 1

		frappe.response["message"] = {
			"success": True,
			"takt_minutes": takt,
			"schedule": schedule,
			"where": where,
			"created": created,
			"packed": packed,
		}

	except Exception as e:
		frappe.response["message"] = {"success": False, "error": str(e)}


def _box_transfer_refusal(box):
	from upande_packhouse.api.box_transfer import load_refusal

	return load_refusal(box)


# ── Box transfer: a sales farm's packed boxes to the main sales farm for dispatch ──
@frappe.whitelist()
def getBoxTransferData(station: str | None = None, delivery_date: str | None = None):
	"""The Box Transfer screen: what this station sends (a sales farm) or receives (the main one)."""
	from upande_packhouse.api import box_transfer

	try:
		frappe.response["message"] = box_transfer.transfer_data(_box_transfer_station(station), delivery_date)
	except frappe.ValidationError as e:
		frappe.clear_messages()
		frappe.response["message"] = {"status": "error", "message": str(e), "role": "none"}


def _box_transfer_station(station):
	"""The station the app sent: box transfer never falls back to a remembered one (one login can be on
	devices at both farms)."""
	station = (station or "").strip()
	if not station:
		frappe.throw(_("Set this device's station first."))
	_remember_station(station)
	return station


def _box_transfer_call(fn, *args, station=None):
	try:
		frappe.response["message"] = fn(*args, _box_transfer_station(station))
		frappe.db.commit()  # nosemgrep
	except frappe.ValidationError as e:
		frappe.db.rollback()
		frappe.clear_messages()
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist(methods=["POST"])
def loadBoxForTransfer(box_label: str | None = None, vehicle: str | None = None, station: str | None = None):
	"""Scan a staged box onto an internal transfer truck at its own sales farm."""
	from upande_packhouse.api import box_transfer

	_box_transfer_call(box_transfer.load_box, box_label, vehicle, station=station)


@frappe.whitelist(methods=["POST"])
def sendBoxTransfer(vehicle: str | None = None, station: str | None = None):
	"""The transfer truck leaves for the main sales farm with every box loaded on it here."""
	from upande_packhouse.api import box_transfer

	_box_transfer_call(box_transfer.send_truck, vehicle, station=station)


@frappe.whitelist(methods=["POST"])
def receiveTransferTrip(
	vehicle: str | None = None,
	sent_at: str | None = None,
	count: str | int | None = None,
	station: str | None = None,
):
	"""Receive every box of a transfer trip at once, on the count of boxes taken off the truck."""
	from upande_packhouse.api import box_transfer

	_box_transfer_call(box_transfer.receive_trip, vehicle, sent_at, count, station=station)


@frappe.whitelist(methods=["POST"])
def receiveTransferBox(box_label: str | None = None, station: str | None = None):
	"""Scan a transferred box in at the main sales farm."""
	from upande_packhouse.api import box_transfer

	_box_transfer_call(box_transfer.receive_box, box_label, station=station)


@frappe.whitelist()
def getSalesFarms():
	"""The sales farms (Production Settings > Shelf Locations, Sales Shelf): the farms a packhouse
	station can be."""
	from upande_packhouse.api.box_transfer import main_sales_farm
	from upande_packhouse.api.remote_transfer.transfer_scheduling import sales_farms
	from upande_packhouse.api.v2.allocation_teams import sales_farm_names

	# main: where the senders send their boxes on the internal transfer (they stage, it precools)
	main = main_sales_farm()
	frappe.response["message"] = {
		"success": True,
		"farms": sales_farm_names(),
		"main": main,
		"senders": [f for f in sales_farms() if main and f != main],
	}


@frappe.whitelist()
def getPackingTeams():
	"""Canonical team list for the mobile app's team filters (Scheduler,
	Packing, Issuing, Dashboard). Order Pick List.team / Pick List Item.team
	are already declared as Link -> Packing Teams in their doctype JSON, but
	every mobile screen was deriving its filter's OPTIONS from whatever team
	strings happened to appear on already-loaded orders -- so a team with no
	orders today (or not yet) never showed up as a choice at all, and there
	was no single source of truth. This reads Packing Teams directly instead.
	"""
	try:
		# a sales farm's station (?station=Chepsito): only the teams of that farm
		from upande_packhouse.api.v2.allocation_teams import sales_farm_names, team_sales_farms

		# the station sent, else the one this user's app last sent (an older build asks without it)
		station = _caller_station()
		station_farm = station if station in sales_farm_names() else None
		if station and not station_farm:
			# a farm that is not a sales farm itself: the sales farm of its location (Simotwo -> Kapkolia)
			loc = frappe.db.get_value("Farm", station, "farm_location")
			station_farm = loc if loc in sales_farm_names() else None

		teams = sorted(t for t, f in team_sales_farms().items() if not station_farm or f == station_farm)
		frappe.response["message"] = {"success": True, "teams": teams, "sales_farm": station_farm or ""}
	except Exception as e:
		frappe.log_error("getPackingTeams error: " + str(e))
		frappe.response["message"] = {"success": False, "error": str(e), "teams": []}


@frappe.whitelist()
def getTransferScheduleData():
	# The app's Bucket Logistics reads the SAME feed as the desktop Transfer Scheduling
	# page (transfer_scheduling._transfer_schedule_payload): one implementation, so the
	# two never disagree -- this used to be a separate copy that had drifted (it listed
	# no trips where the page listed them). The app's top-level shape is kept, and each
	# trip line carries its buckets' stages (awaiting / loaded / in_transit / shelved).
	from upande_packhouse.api.remote_transfer.transfer_scheduling import _transfer_schedule_payload

	fd = frappe.form_dict
	from_date = fd.get("from_date") or frappe.utils.add_days(frappe.utils.today(), 1)
	to_date = fd.get("to_date") or from_date
	# trip_date: the app's day filter -- that day's trips too, e.g. an earlier day's.
	data = _transfer_schedule_payload(
		from_date,
		to_date,
		trip_date=fd.get("trip_date") or None,
		route_date=fd.get("route_date") or None,
	)
	_trip_bucket_stages(data.get("trips") or [])
	for key in (
		"orders",
		"vehicles",
		"trips",
		"truck_status",
		"distances",
		"routes",
		"packhouse",
		"window",
		"generated_at",
		"unscheduled",
		"auto_planning",
	):
		frappe.response[key] = data.get(key)


def _trip_bucket_stages(trips):
	"""The app shows each trip's numbers as the dashboard and the farm app do
	(transfer_scheduling.trip_numbers, on every trip as `numbers`): the trip's
	planned / loaded / arrived totals, and each order line's buckets on THIS trip by
	stage -- awaiting at the farm, loaded (on a trolley or the truck there), in transit,
	shelved at the packhouse. A line no longer counted on the trip (its pick list was
	deleted, or it is past delivery with nothing loaded) is left out."""
	from upande_packhouse.api.remote_transfer.transfer_scheduling import trip_order_numbers

	for t in trips:
		n = t.get("numbers") or {}
		if not n:
			continue
		t["total_buckets"] = n.get("buckets") or 0
		t["loaded_buckets"] = n.get("on_truck") or 0
		t["shelved_buckets"] = n.get("shelved") or 0
		by = trip_order_numbers(n)
		lines, seen = [], set()
		for line in t.get("orders") or []:
			key = (line.get("order_pick_list"), line.get("farm") or "")
			p = by.get(key)
			if not p or not p["counts"]:
				continue
			# The order's buckets on this trip, once (a second plan row of it adds none).
			line["buckets"] = 0 if key in seen else p["buckets"]
			seen.add(key)
			line["awaiting"] = p["awaiting"]
			line["loaded"] = p["trolley"] + p["loaded"]
			line["trolley"] = p["trolley"]
			line["in_transit"] = p["transit"]
			line["shelved"] = p["shelved"]
			line["riding"] = p["riding"]
			lines.append(line)
		t["orders"] = lines


@frappe.whitelist()
def get_pick_list_with_farm_pack_list():
	pick_list_id = frappe.form_dict.get("pick_list_id")

	# ── Recover OPL names truncated in transit ──────────────────────────────────
	# The mobile app sends pick_list_id un-encoded. OPL names containing '&'
	# (e.g. "OPL-UK & IE Flora Group Limited-1270607") get split by the query
	# parser, so form_dict only keeps the part before '&' ("OPL-UK "). The full
	# value still survives in the raw query string, so rebuild it from there when
	# the form_dict value does not resolve to a real Order Pick List.
	try:
		if not pick_list_id or not frappe.db.exists("Order Pick List", pick_list_id):
			raw_qs = frappe.request.query_string
			if raw_qs:
				raw_qs = raw_qs.decode("utf-8")
				if "pick_list_id=" in raw_qs:
					candidate = raw_qs.split("pick_list_id=", 1)[1]
					candidate = candidate.replace("%20", " ").replace("+", " ").strip()
					if frappe.db.exists("Order Pick List", candidate):
						pick_list_id = candidate
	except Exception:
		pass

	try:
		# Fetch Order Pick List
		order_pick_list = frappe.get_doc("Order Pick List", pick_list_id).as_dict()

		# Consolidate locations by variety, stem length, and bunch size
		consolidated_locations = {}

		# One packing line per ORDER line length: allocation can fill a 62cm line with a
		# longer bucket (its row says 72cm), but its bunches pack against the order's
		# 62cm -- grouping by the row's own length split the line in two (21 + 3) and
		# refused the last bunches as "already fully packed".
		so_lengths = {}
		so_item_refs = list(
			{
				loc.get("custom_sale_order_item") or loc.get("sales_order_item")
				for loc in order_pick_list.get("table_ytkc", [])
				if loc.get("custom_sale_order_item") or loc.get("sales_order_item")
			}
		)
		if so_item_refs:
			for soi in frappe.get_all(
				"Sales Order Item", filters={"name": ["in", so_item_refs]}, fields=["name", "custom_length"]
			):
				if soi.custom_length:
					so_lengths[soi.name] = soi.custom_length
		for location in order_pick_list.get("table_ytkc", []):
			so_len = so_lengths.get(
				location.get("custom_sale_order_item") or location.get("sales_order_item")
			)
			if so_len and so_len != location.get("stem_length"):
				location = dict(location)
				location["bucket_stem_length"] = location.get("stem_length")
				location["stem_length"] = so_len
			key = (
				location.get("item_code"),
				location.get("stem_length"),
				location.get("uom"),
				location.get("conversion_factor"),
			)

			if key in consolidated_locations:
				consolidated_locations[key]["qty"] = consolidated_locations[key]["qty"] + location.get(
					"qty", 0
				)
				consolidated_locations[key]["stock_qty"] = consolidated_locations[key][
					"stock_qty"
				] + location.get("stock_qty", 0)
				consolidated_locations[key]["picked_qty"] = consolidated_locations[key][
					"picked_qty"
				] + location.get("picked_qty", 0)
				consolidated_locations[key]["stock_reserved_qty"] = consolidated_locations[key][
					"stock_reserved_qty"
				] + location.get("stock_reserved_qty", 0)

				if "custom_buckets" not in consolidated_locations[key]:
					consolidated_locations[key]["custom_buckets"] = [
						consolidated_locations[key].get("bucket")
					]
					consolidated_locations[key]["custom_shelves"] = [consolidated_locations[key].get("shelf")]

				consolidated_locations[key]["custom_buckets"].append(location.get("bucket"))
				consolidated_locations[key]["custom_shelves"].append(location.get("shelf"))
			else:
				consolidated_locations[key] = location.copy()

		order_pick_list["table_ytkc"] = list(consolidated_locations.values())

		for idx, location in enumerate(order_pick_list["table_ytkc"], start=1):
			location["idx"] = idx
			so_item_ref = location.get("custom_sale_order_item")
			if so_item_ref:
				spec_row = frappe.db.get_value(
					"Sales Order Item", so_item_ref, ["custom_line", "custom_length"]
				)
				if spec_row:
					location["custom_spec"] = spec_row[0]
					location["custom_so_length"] = spec_row[1]

		# Item group per variety -> packing tells scan-per-bunch (spray) from manual
		# entry (standard) per line. Also expose the rows as `locations` under the
		# field names the mobile packing app reads (the child table is table_ytkc,
		# with stem_length / source_warehouse).
		variety_codes = []
		for location in order_pick_list["table_ytkc"]:
			ic = location.get("item_code")
			if ic and ic not in variety_codes:
				variety_codes.append(ic)
		item_groups = {}
		if variety_codes:
			for it in frappe.get_all(
				"Item", filters={"name": ["in", variety_codes]}, fields=["name", "item_group"]
			):
				item_groups[it.get("name")] = it.get("item_group")
		# The packing mode of each variety: "Spray Roses" are scanned, everything else is typed in
		# like standard roses (packing_groups).
		rose_category = packing_groups(item_groups.values())
		for location in order_pick_list["table_ytkc"]:
			raw_group = item_groups.get(location.get("item_code"), "")
			location["item_group"] = rose_category.get(raw_group, "Standard Roses")
			location["warehouse"] = location.get("source_warehouse")
			location["custom_stem_length"] = location.get("stem_length")
		order_pick_list["locations"] = order_pick_list["table_ytkc"]
		# Progressive Issuing: a draft is packed box by box -- the boxes not complete yet, with why
		if order_pick_list.get("docstatus") == 0:
			from upande_packhouse import progressive

			st = progressive.readiness(pick_list_id)
			order_pick_list["progressive"] = {
				"open": st["open"],
				"ready": st["ready"],
				"total": st["total"],
				"box_waiting": {str(k): why for k, why in st["boxes"].items() if why},
			}

		# ================================
		# Load ONLY the latest SUBMITTED Farm Pack List
		# ================================
		farm_pack_list_names = frappe.db.get_all(
			"Farm Pack List",
			filters={"order_pick_list": pick_list_id},
			fields=["name"],
			order_by="creation desc",
			limit=1,
		)
		farm_pack_list_with_items = []
		for fp in farm_pack_list_names:
			doc = frappe.get_doc("Farm Pack List", fp.name).as_dict()
			farm_pack_list_with_items.append(doc)

		# ================================
		# Build Packing Guide Summary
		# ================================

		opl_doc = frappe.get_doc("Order Pick List", pick_list_id)
		sales_order = opl_doc.sales_order

		packing_guide = {"error": "No Sales Order linked"}

		if sales_order:
			so = frappe.get_doc("Sales Order", sales_order)

			# Current mix group from this OPL
			current_mix_group = opl_doc.get("mix_group")

			# Real stems/bunch per variety (from the order line's own UOM,
			# e.g. "Bunch (10)") -- used only as a last resort below, when a
			# Farm Packlist Item row has no stock_qty of its own. This used
			# to be a hardcoded "* 10" regardless of the order's actual bunch
			# size, silently miscounting packed stems for any variety packed
			# in bunches of a different size.
			from upande_packhouse.sales_order_engine import _uom_factor

			stems_per_bunch_by_item = {it.item_code: _uom_factor(it.uom) for it in so.items if it.item_code}

			# Packed stems — only from current submitted FPL
			packed_stems_by_item = {}
			packed_total = 0

			for fpl in farm_pack_list_with_items:
				for row in fpl.get("pack_list_item", []):
					item_code = row.get("item_code")
					spb = stems_per_bunch_by_item.get(item_code) or 10
					stems = row.get("stock_qty") or (row.get("bunch_qty", 0) * spb)
					if item_code and stems:
						packed_stems_by_item[item_code] = packed_stems_by_item.get(item_code, 0) + stems
						packed_total += stems

			def safe_int(val):
				if val is None:
					return 0
				try:
					return int(float(val))
				except (ValueError, TypeError):
					return 0

			# =========================================================
			# PREFERRED PATH: read the plan straight from this OPL's own
			# Packing Guide (table_nade) -- one row per (box, variety),
			# written once by allocation (see packing_guide.sync_packing_guide)
			# from the Sales Order's own packrate/box-count fields. This
			# replaces the three box-count formulas below (mixed bunch /
			# straight / mixed box), which each re-derived planned_boxes and
			# packrate_per_box from so.items independently and could disagree
			# with each other and with what allocation actually built --
			# box count used round() instead of ceiling (fractional "12.3
			# boxes"), and straight boxes summed planned_boxes_from_order
			# while the mixed branches took only the first line's value.
			# Falls back to the old per-assortment derivation only for an
			# OPL that predates this table (created before this feature
			# existed, so table_nade is empty).
			guide_rows = opl_doc.get("table_nade") or []

			if guide_rows:
				is_mixed = any(r.get("box_kind") == "Mixed Box" for r in guide_rows)
				is_mixed_bunch = any(r.get("box_kind") == "Mixed Bunch" for r in guide_rows)
				box_type = guide_rows[0].get("box_type") or (
					"Mixed" if is_mixed else "Mixed Bunch" if is_mixed_bunch else "Standard"
				)
				planned_boxes = len({r.get("box_number") for r in guide_rows if r.get("box_number")})
				# A straight box has exactly one Packing Guide row per
				# box_number, so its own pack_rate IS the box's capacity. A
				# mixed box/bunch combines SEVERAL varieties into the SAME
				# box_number, each row carrying only that variety's own slot
				# (e.g. 20 stems of Aqua, 20 of Athena, ... 6 varieties in
				# one 120-stem mixed-bunch box) -- taking just the first row
				# (previously: 20) instead of summing every row sharing that
				# box_number (120) under-reported the box's real capacity by
				# a factor of however many varieties it combines, which is
				# exactly the "120 stems planned vs 1 box x 20 = 20" report.
				first_box_number = guide_rows[0].get("box_number")
				packrate_per_box = sum(
					safe_int(r.get("pack_rate"))
					for r in guide_rows
					if r.get("box_number") == first_box_number
				)

				planned_stems_by_item = {}
				planned_total = 0
				for r in guide_rows:
					variety = r.get("variety")
					stems = safe_int(r.get("stems"))
					if not variety:
						continue
					planned_stems_by_item[variety] = planned_stems_by_item.get(variety, 0) + stems
					planned_total += stems

			# =========================================================
			# DETERMINE PACKING MODE FOR THIS SPECIFIC OPL (fallback path,
			# for an OPL with no Packing Guide rows yet)
			#
			# Instead of checking the entire SO globally, we determine
			# the mode based on what items THIS OPL actually covers.
			#
			# - If current_mix_group is set, find SO items in that group
			#   that are marked as mixed → MIXED mode
			# - Otherwise, match OPL item_codes to SO items and use
			#   STRAIGHT mode for those items
			# =========================================================

			# Get the item_codes present in this OPL
			opl_item_codes = set()
			for loc in order_pick_list.get("table_ytkc", []):
				item_code = loc.get("item_code")
				if item_code:
					opl_item_codes.add(item_code)

			# Sales Order Item(s) this OPL's rows actually reference. Matching the
			# plan by these (not by item_code) is what makes the numbers reconcile
			# when the same variety sits on more than one Sales Order line.
			opl_so_item_names = set()
			for loc in opl_doc.get("table_ytkc", []):
				soi = loc.get("custom_sale_order_item")
				if soi:
					opl_so_item_names.add(soi)

			if guide_rows:
				pass  # already computed above -- skip every branch below

			# Determine if THIS OPL is handling mixed-box items
			elif current_mix_group and [
				item
				for item in so.items
				if str(item.get("custom_mix_group") or "") == str(current_mix_group)
				and item.custom_mixed_box == 1
			]:
				is_mixed = True
			else:
				is_mixed = False

			# ── Detect MIXED BUNCH for this OPL: colour lines of one bouquet that
			#    are NOT flagged custom_mixed_box; signalled by the linked
			#    Specification having box_items with bunch_type == "Mixed Bunch". ──
			if guide_rows:
				pass
			else:
				is_mixed_bunch = False
				if not is_mixed:
					for bunch_item in so.items:
						if opl_so_item_names and bunch_item.name not in opl_so_item_names:
							continue
						bunch_cl = bunch_item.get("custom_line")
						if bunch_cl and frappe.db.exists(
							"Spec Box Item", {"parent": bunch_cl, "bunch_type": "Mixed Bunch"}
						):
							is_mixed_bunch = True
							break

			# =========================================================
			# MIXED BUNCH: one bouquet from several colour lines sharing ONE box
			# set — boxes come from a single line (not summed), packrate = sum of
			# custom_packrate_mixed_box (stems per box). Mirrors the mixed-box math.
			# =========================================================
			if guide_rows:
				pass
			elif is_mixed_bunch:
				if opl_so_item_names:
					relevant_items = [item for item in so.items if item.name in opl_so_item_names]
				else:
					relevant_items = [item for item in so.items if item.item_code in opl_item_codes]

				planned_stems_by_item = {}
				planned_total = 0
				planned_boxes_from_order = 0
				box_type = "Mixed Bunch"
				packrate_mixed_box_sum = 0

				for item in relevant_items:
					ordered_stems = item.get("custom_ordered_quantity")
					if ordered_stems is not None:
						stems = ordered_stems
					else:
						qty = item.get("qty") or 0
						conv = item.get("conversion_factor") or 1
						stems = qty * conv
					planned_stems_by_item[item.item_code] = (
						planned_stems_by_item.get(item.item_code, 0) + stems
					)
					planned_total += stems
					if planned_boxes_from_order == 0:
						planned_boxes_from_order = safe_int(item.custom_number_of_boxes)
					box_type = item.custom_box_type or "Mixed Bunch"
					packrate_mixed_box_sum += safe_int(item.get("custom_packrate_mixed_box"))

				calculated_boxes = (
					round(planned_total / packrate_mixed_box_sum, 1) if packrate_mixed_box_sum > 0 else 0
				)
				planned_boxes = planned_boxes_from_order or calculated_boxes
				packrate_per_box = (
					round(planned_total / planned_boxes)
					if planned_boxes > 0
					else safe_int(packrate_mixed_box_sum)
				)

			# =========================================================
			# STRAIGHT BOXES: Filter SO items to match THIS OPL only
			# =========================================================
			elif not is_mixed:
				# Match the plan to THIS OPL by the exact Sales Order Item its rows
				# reference (custom_sale_order_item). Matching by item_code grabbed
				# the wrong line when the same variety appears on multiple SO lines,
				# so planned stems / boxes / packrate stopped reconciling. Fall back
				# to item_code matching for older OPLs that lack the reference.
				if opl_so_item_names:
					relevant_items = [item for item in so.items if item.name in opl_so_item_names]
				else:
					relevant_items = [item for item in so.items if item.item_code in opl_item_codes]

				packrate_per_box = 0
				planned_boxes_from_order = 0
				box_type = "Standard"

				planned_stems_by_item = {}
				planned_total = 0

				for item in relevant_items:
					ordered_stems = item.get("custom_ordered_quantity")
					if ordered_stems is not None:
						stems = ordered_stems
					else:
						qty = item.get("qty") or 0
						conv = item.get("conversion_factor") or 1
						stems = qty * conv

					# Sum across every matched line so the totals add up.
					item_code = item.item_code
					planned_stems_by_item[item_code] = planned_stems_by_item.get(item_code, 0) + stems
					planned_total += stems

					if packrate_per_box == 0:
						packrate_per_box = safe_int(item.custom_packrate)
					planned_boxes_from_order += safe_int(item.custom_number_of_boxes)
					if box_type == "Standard":
						box_type = item.custom_box_type or "Standard"

				calculated_boxes = (
					round(planned_total / packrate_per_box, 1)
					if packrate_per_box > 0 and planned_total > 0
					else 0
				)
				planned_boxes = planned_boxes_from_order or calculated_boxes

			# =========================================================
			# MIXED BOXES: Use items from the matching mix group
			# =========================================================
			else:
				relevant_items = [
					item
					for item in so.items
					if str(item.get("custom_mix_group") or "") == str(current_mix_group)
				]

				planned_stems_by_item = {}
				planned_total = 0
				planned_boxes_from_order = 0
				box_type = "Mixed"

				# Sum of custom_packrate_mixed_box = stems per box across all varieties
				packrate_mixed_box_sum = 0

				for item in relevant_items:
					if item.custom_mixed_box != 1:
						continue

					ordered_stems = item.get("custom_ordered_quantity")
					if ordered_stems is not None:
						stems = ordered_stems
					else:
						qty = item.get("qty") or 0
						conv = item.get("conversion_factor") or 1
						stems = qty * conv
					planned_stems_by_item[item.item_code] = (
						planned_stems_by_item.get(item.item_code, 0) + stems
					)
					planned_total += stems

					if planned_boxes_from_order == 0:
						planned_boxes_from_order = safe_int(item.custom_number_of_boxes)

					box_type = item.custom_box_type or "Mixed"

					# Accumulate per-variety packrate for fallback calculation
					packrate_mixed_box_sum += safe_int(item.get("custom_packrate_mixed_box"))

				# FIX: Use sum of custom_packrate_mixed_box as the per-box packrate for fallback
				calculated_boxes = (
					round(planned_total / packrate_mixed_box_sum, 1) if packrate_mixed_box_sum > 0 else 0
				)
				planned_boxes = planned_boxes_from_order or calculated_boxes

				# For mixed boxes, packrate = total planned stems / number of boxes
				packrate_per_box = (
					round(planned_total / planned_boxes) if planned_boxes > 0 else safe_int(planned_total)
				)

			# Build per-item guide
			items_guide = []
			for item_code, planned in planned_stems_by_item.items():
				packed = packed_stems_by_item.get(item_code, 0)
				remaining = planned - packed
				percentage = round(packed / planned * 100, 1) if planned > 0 else 100

				boxes_contrib = round(planned / packrate_per_box, 2) if packrate_per_box > 0 else 0

				items_guide.append(
					{
						"item_code": item_code,
						"item_name": frappe.db.get_value("Item", item_code, "item_name"),
						"length": "",
						"planned_stems": planned,
						"packed_stems": packed,
						"remaining_stems": remaining,
						"percentage_complete": percentage,
						"boxes_contribution": boxes_contrib,
					}
				)

			overall_percentage = round(packed_total / planned_total * 100, 1) if planned_total > 0 else 100

			# Item group drives packing UX (spray roses = scan bunch QRs,
			# standard roses = manual entry). OPL.item_group is often unset, so
			# fall back to the OPL's actual variety (Item.item_group) — the
			# source of truth — so standards never get the bunch-scan page.
			_opl_group = opl_doc.get("item_group") or ""
			if not _opl_group:
				_fv = frappe.db.get_value(
					"Pick List Item",
					{"parent": opl_doc.name, "parenttype": "Order Pick List"},
					"item_code",
				)
				if _fv:
					_opl_group = frappe.db.get_value("Item", _fv, "item_group") or ""
			# Only spray roses are scanned: every other crop packs as standard roses do.
			if _opl_group:
				_opl_group = packing_groups([_opl_group]).get(_opl_group, "Standard Roses")

			packing_guide = {
				"pick_list": opl_doc.name,
				"sales_order": sales_order,
				"item_group": _opl_group,
				"customer": so.customer_name,
				"delivery_date": so.delivery_date,
				"farm": opl_doc.get("farm") or so.get("farm") or "",
				"is_mixed": is_mixed,
				"box_type": box_type,
				"planned_boxes": planned_boxes,
				"packrate_per_box": packrate_per_box,
				"planned_total_stems": planned_total,
				"packed_total_stems": packed_total,
				"remaining_stems": planned_total - packed_total,
				"overall_percentage": overall_percentage,
				"items": items_guide,
			}
			# What goes in each box, straight from the Packing Guide: per box, each
			# variety's bunches and stems (e.g. Box 1: 3 Athena, 4 Fireworks) -- the
			# app shows it per box and holds each variety to its own box's count.
			if guide_rows:
				boxes = {}
				for r in guide_rows:
					bn = safe_int(r.get("box_number"))
					if not bn or not r.get("variety"):
						continue
					boxes.setdefault(bn, []).append(
						{
							"variety": r.get("variety"),
							"item_name": r.get("item_name") or r.get("variety"),
							"colour": r.get("colour") or "",
							"length": r.get("length") or "",
							"stems_per_bunch": safe_int(r.get("stems_per_bunch")),
							"bunches": safe_int(r.get("bunches")),
							"stems": safe_int(r.get("stems")),
						}
					)
				packing_guide["boxes"] = [{"box_number": bn, "items": boxes[bn]} for bn in sorted(boxes)]

			# =========================================================
			# MIXED BUNCH enrichment (additive — never affects the above).
			# A mixed bunch = one bouquet built from several colour/variety
			# components. Detected from the linked Specification's box_items
			# rows where bunch_type == "Mixed Bunch" (not from
			# custom_mixed_bunch, so it works regardless of allocation-side
			# fields) -- but Spec Box Item has NO colour/variety field at all
			# (see spec_box_item.json: bunch_type, hz_bud_count_range,
			# stems_per_bunch, length, box_type, bunches_per_box, pack_rate
			# only). Reading r.get("colour")/r.get("variety") here always
			# returned None, so bunch_guide came out empty and is_mixed_bunch
			# went False for every real mixed bunch order -- the packing
			# screen then fell through to its single-variety "Manual entry"
			# view showing only pickListItems[0] (e.g. "the only variety
			# available to pack is Aqua"), instead of the bouquet-recipe UI.
			# The actual per-variety recipe (item_code, length, bunch size)
			# already lives on the Sales Order's OWN lines for this OPL --
			# the same source Pick List Item/Packing Guide already use --
			# so build the recipe from there; the Specification is used only
			# to detect "is this a mixed bunch" and, if present, its image.
			# Adds: is_mixed_bunch, bouquet_guide (pick N stems of each colour),
			# spec, spec_image (File attached to the Specification).
			# =========================================================
			try:
				relevant_items = [
					item for item in so.items if not opl_so_item_names or item.name in opl_so_item_names
				]

				spec_names = []
				for item in relevant_items:
					cl = item.get("custom_line")
					if cl and cl not in spec_names:
						spec_names.append(cl)

				is_mixed_bunch_spec = any(
					frappe.db.exists("Spec Box Item", {"parent": sp_name, "bunch_type": "Mixed Bunch"})
					for sp_name in spec_names
				)

				bunch_guide = []
				bunch_spec = None
				if is_mixed_bunch_spec:
					recipe_items = [
						item for item in relevant_items if item.get("custom_mixed_bunch") == 1
					] or relevant_items
					item_codes = list({item.item_code for item in recipe_items if item.item_code})
					colours = {}
					if item_codes:
						for it in frappe.get_all(
							"Item",
							filters={"name": ["in", item_codes]},
							fields=["name", "custom_color", "item_name"],
						):
							colours[it.name] = it
					for item in recipe_items:
						if not item.item_code:
							continue
						meta = colours.get(item.item_code)
						bunch_guide.append(
							{
								"colour": (meta and meta.get("custom_color")) or "",
								"variety": item.item_code,
								"variety_name": (meta and meta.get("item_name"))
								or item.item_name
								or item.item_code,
								"stems_per_bunch": _uom_factor(item.uom) or 0,
								"length": item.get("custom_length"),
							}
						)
					bunch_spec = spec_names[0] if spec_names else None

				spec_image = None
				if bunch_spec:
					img_files = frappe.db.get_all(
						"File",
						filters={"attached_to_doctype": "Specifications", "attached_to_name": bunch_spec},
						fields=["file_url"],
						order_by="creation desc",
						limit=1,
					)
					if img_files:
						spec_image = img_files[0].get("file_url")

				packing_guide["is_mixed_bunch"] = bool(bunch_guide)
				packing_guide["bouquet_guide"] = bunch_guide
				packing_guide["spec"] = bunch_spec
				packing_guide["spec_image"] = spec_image
			except Exception as enrich_err:
				frappe.log_error(f"mixed-bunch enrich: {enrich_err}", "Pick List Packing Guide Script")

		stems = _issued_stems([pick_list_id]).get(pick_list_id) or {}
		frappe.response["data"] = {
			"order_pick_list": order_pick_list,
			"farm_pack_lists": farm_pack_list_with_items,
			"packing_guide": packing_guide,
			# Packing stops at the stems issued until the rest is (issued_pct < 100).
			"issued": {
				"issued_stems": stems.get("issued", 0),
				"total_stems": stems.get("total", 0),
				"issued_pct": stems.get("pct", 100),
			},
		}

	except Exception as e:
		frappe.log_error(f"Error in get_pick_list_with_farm_packs: {e}", "Pick List Packing Guide Script")
		frappe.response["data"] = None
		frappe.response["http_status_code"] = 500


QTY_TOLERANCE_ISSUE = 0.001


def _issue_bunch(sale_order_item):
	"""Stems in one bunch of the line being issued. A bucket's leftover smaller than that comes off the shelf
	with the issue (it goes to the packhouse with the bucket): kept for the smallest bunch any open order packs
	the variety in (a mix's 3 or 4 stems), it was left on the shelf as a few stems in many buckets nobody took."""
	return flt(frappe.db.get_value("Sales Order Item", sale_order_item, "conversion_factor")) or 1


def _bucket_held_elsewhere(bucket_id, variety, sale_order_item):
	"""Another order line still holds stems of this bucket's variety (allocated, or waiting release)."""
	if frappe.db.sql(
		"""SELECT 1 FROM `tabBucket Allocations` ba
		JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
		WHERE bas.bucket_id = %(b)s AND bas.item_code = %(v)s AND ba.cancelled = 0 AND IFNULL(ba.issued, 0) = 0
		  AND ba.quantity_allocated > 0 AND ba.sales_order_item != %(soi)s LIMIT 1""",
		{"b": bucket_id, "v": variety, "soi": sale_order_item or ""},
	):
		return True
	return bool(
		frappe.db.table_exists("Pending Allocation Row")
		and frappe.db.sql(
			"""SELECT 1 FROM `tabPending Allocation Row` r
			JOIN `tabPending Allocation` p ON p.name = r.parent
			WHERE p.status = 'Pending' AND r.bucket_id = %(b)s AND r.item_code = %(v)s
			  AND r.sales_order_item != %(soi)s LIMIT 1""",
			{"b": bucket_id, "v": variety, "soi": sale_order_item or ""},
		)
	)


#: A scan that met another scan's lock on the same rows: rolled back whole (nothing commits before the end),
#: so it is simply run again.
LOCK_ERRORS = (frappe.QueryTimeoutError, frappe.QueryDeadlockError)
ISSUE_ATTEMPTS = 3


# the apps send a JSON body: POST only
@frappe.whitelist(methods=["POST"])
def issueBucketToSaleOrderItem():
	"""Issue a scanned bucket. A scan that waits too long on another scan's lock (the same bucket or pick list
	saving at the same moment) is tried again; only if it keeps waiting does the scanner hear to scan again."""
	import time

	for attempt in range(ISSUE_ATTEMPTS):
		try:
			return _issue_bucket_once()
		except LOCK_ERRORS as e:
			frappe.db.rollback()
			if attempt + 1 < ISSUE_ATTEMPTS:
				time.sleep(0.5 * (attempt + 1))
				continue
			payload = frappe.request.json or {}
			frappe.log_error(
				title="Coldstore Issue Busy",
				message=(
					f"bucket={payload.get('bucket')} soi={payload.get('sale_order_item')} "
					f"opl={payload.get('opl_name')}: still locked after {ISSUE_ATTEMPTS} tries\n\n"
					f"{type(e).__name__}: {e!s}\n\n{frappe.get_traceback()}"
				),
			)
			frappe.response.message = _(
				"Bucket {0} was not issued: another scan was saving the same order. Scan it again."
			).format(payload.get("bucket") or "")
			frappe.response.http_status_code = 503
			frappe.response.data = {"status": "busy", "error": "busy", "error_type": type(e).__name__}


def _waiting_or_open(opl_name):
	from upande_packhouse import progressive

	if frappe.db.get_value("Order Pick List", opl_name, "docstatus") != 0:
		return False
	st = progressive.readiness(opl_name)
	return st["open"] or progressive.waiting_transfer(st)


def _progressive_ok(opl_name, bucket_id):
	"""Progressive Issuing: a draft pick list's bucket in a complete box can be issued."""
	from upande_packhouse import progressive

	return progressive.enabled() and progressive.bucket_issuable(opl_name, bucket_id)[0]


def _progressive_msg(opl_name, bucket_id):
	from upande_packhouse import progressive

	return progressive.bucket_issuable(opl_name, bucket_id)[1] if progressive.enabled() else ""


def _round_issue_to_bundles(bucket_id, sale_order_item, issued_by_variety, shelf_items):
	"""Round each (variety, length) this scan issues up to its whole bundle, as far as the bucket has stems no
	other line's unissued pick rows hold."""
	from upande_packhouse import bundles

	others = defaultdict(float)
	for item_code, length, qty in frappe.db.sql(
		"""SELECT p.item_code, IFNULL(p.stem_length, ''), SUM(p.stock_qty)
		FROM `tabPick List Item` p
		JOIN `tabOrder Pick List` o ON o.name = p.parent AND p.parenttype = 'Order Pick List' AND o.docstatus < 2
		WHERE p.bucket = %(bucket)s AND IFNULL(p.issued, 0) = 0 AND IFNULL(p.issued_offline, 0) = 0
		  AND %(soi)s NOT IN (COALESCE(p.custom_sale_order_item, ''), COALESCE(p.sales_order_item, ''))
		GROUP BY p.item_code, IFNULL(p.stem_length, '')""",
		{"bucket": bucket_id, "soi": sale_order_item},
	):
		others[(item_code, length or "")] += flt(qty)
	on_shelf = defaultdict(float)
	for it in shelf_items:
		on_shelf[(it.get("variety"), it.get("stem_length") or "")] += flt(it.get("stem_qty"))
	for key, qty in list(issued_by_variety.items()):
		bundle = bundles.bundle_stems(key[0])
		if not bundle or qty <= 0:
			continue
		room = on_shelf.get(key, 0) - others.get(key, 0)
		issued_by_variety[key] = max(qty, min(bundles.rounded(qty, bundle), room))


def _log_untaken_issue(
	bucket_id,
	sale_order_item,
	opl_name,
	pick_list_items,
	issued_by_variety,
	left_to_take,
	shelf_items,
	taken_by_row,
):
	"""An Error Log when this scan took fewer stems off the shelf than it issued. Never fails the scan."""
	try:
		issued = sum(flt(q) for q in issued_by_variety.values())
		taken = sum(flt(q) for q in taken_by_row.values())
		if issued <= QTY_TOLERANCE_ISSUE or taken + QTY_TOLERANCE_ISSUE >= issued:
			return
		# only when the shelf still lists stems of an issued variety: a bucket issued with no shelf row is not this
		varieties = {k[0] for k, q in issued_by_variety.items() if flt(q) > QTY_TOLERANCE_ISSUE}
		if not any(
			r.get("variety") in varieties
			and flt(r.get("stem_qty")) - flt(taken_by_row.get(r.get("name"))) > QTY_TOLERANCE_ISSUE
			for r in shelf_items
		):
			return
		lines = [
			f"bucket={bucket_id} soi={sale_order_item} opl={opl_name} issued={issued:g} taken={taken:g}",
			"to take: " + repr(dict(issued_by_variety)),
			"left untaken: " + repr({k: v for k, v in left_to_take.items() if v}),
			"pick rows:",
			*(
				"  {} {} {!r} {!r} {:g} issued_before={}".format(
					p.get("name"),
					p.get("parent"),
					p.get("item_code"),
					p.get("stem_length"),
					flt(p.get("stock_qty")),
					p.get("issued"),
				)
				for p in pick_list_items
			),
			"shelf rows:",
			*(
				"  {} {} {!r} {!r} {:g} taken={:g}".format(
					r.get("name"),
					r.get("parent"),
					r.get("variety"),
					r.get("stem_length"),
					flt(r.get("stem_qty")),
					flt(taken_by_row.get(r.get("name"))),
				)
				for r in shelf_items
			),
		]
		frappe.log_error(title="Issue: stems not taken off the shelf", message="\n".join(lines))
	except LOCK_ERRORS:
		raise
	except Exception:
		pass


def _bucket_farm(bucket_id):
	"""The farm a bucket is at: its allocation record's, else its latest receipt's cold store's."""
	farm = frappe.db.get_value("Bucket Allocation Status", {"bucket_id": bucket_id}, "farm")
	if not farm:
		store = frappe.db.sql(
			"""SELECT sed.t_warehouse FROM `tabStock Entry` se JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
			WHERE se.custom_bucket_id = %s AND se.docstatus = 1 AND se.stock_entry_type IN ('Receiving', 'Late Receipt')
			ORDER BY se.creation DESC LIMIT 1""",
			bucket_id,
		)
		farm = store[0][0].split(" ", 1)[0] if store and store[0][0] else ""
	return farm or "its farm"


def _issue_over_fill(bucket_id, sale_order_item, opl_name):
	"""shelving_fill.over_issue for the stems this scan would issue: the line's unissued pick rows of the bucket."""
	wanted = {}
	for item_code, qty in frappe.db.sql(
		"""SELECT item_code, SUM(stock_qty) FROM `tabPick List Item`
		WHERE bucket = %(bucket)s AND parenttype = 'Order Pick List' AND IFNULL(issued, 0) = 0
		  AND %(soi)s IN (COALESCE(custom_sale_order_item, ''), COALESCE(sales_order_item, ''))
		  AND (%(opl)s IS NULL OR parent = %(opl)s OR parent IN (
				SELECT name FROM `tabOrder Pick List` WHERE docstatus = 1
			))
		GROUP BY item_code""",
		{"bucket": bucket_id, "soi": sale_order_item, "opl": opl_name or None},
	):
		if item_code:
			wanted[item_code] = flt(qty)
	return shelving_fill.over_issue(bucket_id, wanted) if wanted else None


def _issue_bucket_once():
	try:
		# Get payload from request
		payload = frappe.request.json

		bucket_id = payload.get("bucket")
		sale_order_item = payload.get("sale_order_item")
		opl_name = payload.get("opl_name")

		# ----------------------------------------------------------------------
		# SCHEDULE ORDER -- always, unless Production Settings > "Allow Issuing Out of
		# Schedule Order" is ticked
		# ----------------------------------------------------------------------
		# Issuing follows the Packhouse Schedule, per team: an order can't be issued
		# until every earlier order on its team's schedule is FULLY issued (#2 waits
		# for all of #1). Drafts (waiting on a transfer) count too: every order is
		# scheduled. Teams never wait on each other. A line with nothing to issue (or
		# only not-found buckets) never blocks.
		schedule_blocked = False
		# a sea freight bucket is issued to its grading team on the Sea Freight Grading screen
		from upande_packhouse.api.sea_freight import issue_elsewhere

		elsewhere = issue_elsewhere(opl_name)
		if elsewhere:
			frappe.response.message = elsewhere
			frappe.response.http_status_code = 409
			frappe.response.data = {"status": "sea_freight", "message": elsewhere}
			return
		team, seq, blockers = _schedule_blockers(opl_name, "issue")
		if blockers:
			start_from = min(blockers)
			schedule_blocked = True
			frappe.response.message = (
				f"Schedule order for team {team}: issue #{start_from} first. "
				f"#{start_from} isn't fully issued yet, so #{seq} can't be issued before it."
			)
			frappe.response.http_status_code = 409
			frappe.response.data = {
				"status": "schedule_blocked",
				"team": team,
				"attempted_schedule_number": seq,
				"start_from": start_from,
				"threshold_percent": 100.0,
				"pending_lower_numbers": blockers,
			}

		# -------------------------------
		# Validation
		# -------------------------------
		if schedule_blocked:
			pass
		elif (
			opl_name
			and frappe.db.get_value("Order Pick List", opl_name, "docstatus") != 1
			and not (_progressive_ok(opl_name, bucket_id))
		):
			frappe.response.message = _progressive_msg(opl_name, bucket_id) or (
				f"Pick list {opl_name} is not submitted yet: issue it once it is submitted."
			)
			frappe.response.http_status_code = 409
		elif not bucket_id:
			frappe.response.message = "Error: Bucket ID is required"
			frappe.response.http_status_code = 400
		elif not sale_order_item:
			frappe.response.message = "Error: Sale Order Item is required"
			frappe.response.http_status_code = 400
		elif waiting := frappe.db.sql(
			"""SELECT COALESCE(NULLIF(farm, ''), SUBSTRING_INDEX(source_warehouse, ' ', 1)) FROM `tabPick List Item`
			WHERE bucket = %(bucket)s AND parenttype = 'Order Pick List'
			  AND (%(opl)s IS NULL OR parent = %(opl)s)
			  AND (sales_order_item = %(soi)s OR custom_sale_order_item = %(soi)s)
			  AND (CASE WHEN %(hub)s IS NULL
			            OR COALESCE(NULLIF(farm, ''), SUBSTRING_INDEX(source_warehouse, ' ', 1), '') = ''
			       THEN awaiting_transfer = 1
			       ELSE COALESCE(NULLIF(farm, ''), SUBSTRING_INDEX(source_warehouse, ' ', 1)) != %(hub)s END)
			  AND IFNULL(shelved, 0) = 0
			  AND IFNULL(custom_ready_for_packing, 0) = 0 AND IFNULL(issued, 0) = 0
			LIMIT 1""",
			{
				"bucket": bucket_id,
				"soi": sale_order_item,
				"opl": opl_name or None,
				"hub": _issue_hub(opl_name),
			},
		):
			# Replaced at issuing from a remote farm and not here yet: it is issued once
			# the truck brings it and it is shelved (that makes the row ready again).
			from upande_packhouse.quality_b import is_quality_b_opl

			frappe.response.message = (
				f"Bucket {bucket_id} is waiting for transfer from {waiting[0][0] or _bucket_farm(bucket_id)}. "
				+ (
					"Mark it arrived, then scan it."
					if is_quality_b_opl(opl_name)
					else "Issue it once it arrives and is shelved."
				)
			)
			frappe.response.http_status_code = 409
			frappe.response.data = {
				"status": "waiting_transfer",
				"bucket_id": bucket_id,
				"farm": waiting[0][0] or _bucket_farm(bucket_id),
			}
		else:
			# -------------------------------
			# Get the Stock Entry this scan is acting on
			# -------------------------------
			# Prefer the entry posted for THIS sale order item. A bucket is
			# routinely allocated to several lines -- 20 stems to one, 30 to
			# another -- and each allocation posts its own entry stamped with its
			# own `custom_issued_to`. Taking "latest wins" made the second
			# allocation's stamp hide the first line's entry, so that line's
			# issue scan was rejected as already issued elsewhere and its stems
			# could never be drawn. Fall back to the latest entry when this line
			# has none of its own.
			stock_entries = frappe.db.get_list(
				"Stock Entry",
				filters={
					"custom_bucket_id": bucket_id,
					"docstatus": 1,
					"custom_issued_to": sale_order_item,
				},
				fields=["name", "creation", "custom_issued_to"],
				order_by="creation desc",
				limit=1,
			)
			if not stock_entries:
				stock_entries = frappe.db.get_list(
					"Stock Entry",
					filters={"custom_bucket_id": bucket_id, "docstatus": 1},
					fields=["name", "creation", "custom_issued_to"],
					order_by="creation desc",
					limit=1,
				)

			if not stock_entries:
				frappe.response.message = f"No stock entry found with bucket ID: {bucket_id}"
				frappe.response.http_status_code = 404
			else:
				latest_stock_entry = stock_entries[0]
				stock_entry_name = latest_stock_entry["name"]
				current_issued_to = latest_stock_entry.get("custom_issued_to")

				# -------------------------------
				# Already issued check
				# -------------------------------
				# Only a DIFFERENT sale order item than the one already on
				# record is a real conflict worth blocking. Re-issuing to the
				# SAME item is not just "a retried request" -- since
				# move_allocation_to_sold started stamping custom_issued_to
				# at ALLOCATION time (before any physical issue scan ever
				# happens), current_issued_to == sale_order_item is now the
				# NORMAL state for a bucket's very FIRST real issue scan too.
				# Short-circuiting here used to skip the entire physical-issue
				# bookkeeping below (Pick List Item marked issued, Shelf Item
				# removed, the packhouse hop) for every single bucket -- it
				# never ran. Every step below is independently idempotent
				# (re-setting issued=1, re-deleting an already-gone Shelf
				# Item, and post_single_hop's own ledger-balance check all
				# no-op harmlessly), so it's safe to always run them here,
				# both on a genuinely fresh issue and on a repeat.
				# A different stamp is only a real conflict when this line has no
				# claim on the bucket of its own. With a pick row for it, the
				# bucket is legitimately shared and this is a partial issue --
				# each line draws its own stems until the bucket is empty.
				allocated_to_this_item = frappe.db.sql(
					"""
					SELECT 1 FROM `tabPick List Item`
					WHERE bucket = %(bucket)s
					  AND parenttype = 'Order Pick List'
					  AND (sales_order_item = %(soi)s OR custom_sale_order_item = %(soi)s)
					LIMIT 1
					""",
					{"bucket": bucket_id, "soi": sale_order_item},
				)

				if current_issued_to and current_issued_to != sale_order_item and not allocated_to_this_item:
					frappe.response.message = (
						f"Stock Entry {stock_entry_name} is already issued "
						f"to a DIFFERENT sale order item ({current_issued_to})"
					)
					frappe.response.http_status_code = 409
					frappe.response.data = {
						"stock_entry": stock_entry_name,
						"bucket_id": bucket_id,
						"current_issued_to": current_issued_to,
						"requested_issued_to": sale_order_item,
						"status": "already_issued",
					}
				elif over := _issue_over_fill(bucket_id, sale_order_item, opl_name):
					# stems already issued or discarded: shelved again from an old receipt, they are not in the bucket
					frappe.response.message = over
					frappe.response.http_status_code = 409
					frappe.response.data = {"bucket_id": bucket_id, "status": "nothing_left"}
				else:
					# -------------------------------
					# Issue bucket (update Stock Entry)
					# -------------------------------
					# a shared bucket's entry stays stamped with the line it was issued to first
					if not current_issued_to:
						frappe.db.set_value(
							"Stock Entry", stock_entry_name, "custom_issued_to", sale_order_item
						)

					# -------------------------------
					# UPDATE ONLY THE TARGET OPL'S CHILD ROW (Pick List Item)
					# -------------------------------
					# Scope to THIS LINE, not just this bucket. A bucket can be
					# allocated to more than one OPL and to more than one line within
					# one OPL (pick rows are unique per
					# (parent, sales_order_item, bucket)), and issuing is now a
					# per-line draw: the rows selected here are the ones marked issued,
					# the ones whose stems come off the shelf, and the ones whose
					# Bucket Allocation Status is settled. Selecting by bucket alone
					# subtracted a sibling line's stems too and then settled only the
					# scanned line, driving available_quantity negative and leaving the
					# sibling's stems gone but unscannable. `opl_name` narrows further
					# when the caller sends it; rows carry the line on either
					# custom_sale_order_item or sales_order_item. The line's rows of this bucket on its
					# other submitted pick lists come too: the bucket leaves the shelf for the order whole,
					# and a share left on a second pick list of the same line was never scanned, stayed on
					# the shelf under a used bucket and was cleared off it.
					# One scan of a bucket at a time: a resent or second scan waits for this one, then reads
					# its rows as issued (locking read, never an older snapshot) and takes nothing again.
					stock_movement.lock_bucket(bucket_id)
					pick_list_items = frappe.db.sql(
						"""
						SELECT name, parent, source_warehouse, item_code, stock_qty, issued, farm,
						       COALESCE(stem_length, '') AS stem_length
						FROM `tabPick List Item`
						WHERE bucket = %(bucket)s
						  AND parenttype = 'Order Pick List'
						  AND %(soi)s IN (
								COALESCE(custom_sale_order_item, ''), COALESCE(sales_order_item, '')
							)
						  AND (%(opl)s IS NULL OR parent = %(opl)s OR parent IN (
								SELECT name FROM `tabOrder Pick List` WHERE docstatus = 1
							))
						FOR UPDATE
						""",
						{"bucket": bucket_id, "soi": sale_order_item, "opl": opl_name or None},
						as_dict=True,
					)

					# Never shelved at the hub (issued straight off the truck): bring the whole
					# bucket over from its farm and post this line's sale now, while its rows
					# are still unissued (both skip issued rows), as shelving would have.
					frappe.db.savepoint("issue_arrival")
					try:
						stock_movement.ensure_arrival(
							bucket_id, "Roses", names=[i.name for i in pick_list_items if not i.issued]
						)
						stock_movement.post_sale_on_arrival(bucket_id, "Roses")
					except LOCK_ERRORS:
						raise
					except Exception:
						_undo_to("issue_arrival")
						frappe.log_error(
							title="Issue: arrival of an unshelved remote bucket failed",
							message=f"bucket={bucket_id}\n{frappe.get_traceback()}",
						)

					updated_opls = set()
					for item in pick_list_items:
						# Mark this child location as issued
						frappe.db.set_value("Pick List Item", item.name, "issued", 1)
						updated_opls.add(item.parent)

					# -------------------------------
					# DO NOT UPDATE PARENT OPL FIELDS
					# (issued and custom_issuing_percentage remain untouched)
					# -------------------------------

					# -------------------------------
					# REMOVE BUCKET FROM SHELF
					# -------------------------------
					# A bucket is a container the picker takes stems OUT of -- it does
					# not leave the shelf just because one order drew on it. Deduct
					# what this issue actually took, per variety, and only release the
					# row once the bucket is empty. Deleting it outright stranded the
					# balance: allocation only moves the picked stems to Graded Sold,
					# so the rest stayed in the coldstore ledger while vanishing from
					# the shelf the allocation page reads, leaving it unallocatable.
					# (upande_harvest._refresh_bucket_shelf does the same decrement-or-
					# release for the grading side.)
					# Only rows THIS scan flips from unissued count towards the
					# decrement. The whole block re-runs on a repeated scan by design
					# (see the note above) and every other step no-ops on a repeat --
					# subtracting again would quietly destroy real shelf stock.
					# Keyed per (variety, length): one bucket can hold the same variety
					# at two lengths, and only the drawn length may shrink.
					issued_by_variety = {}
					for pli in pick_list_items:
						if pli.get("item_code") and not pli.get("issued"):
							key = (pli["item_code"], pli.get("stem_length") or "")
							issued_by_variety[key] = issued_by_variety.get(key, 0) + flt(pli.get("stock_qty"))

					# the shelf as it is now (locking read): an earlier scan of the bucket may have just drawn on it
					shelf_items = frappe.db.sql(
						"""SELECT name, parent, variety, stem_qty, stem_length FROM `tabShelf Item`
						WHERE bucket_id = %s ORDER BY idx ASC FOR UPDATE""",
						bucket_id,
						as_dict=True,
					)

					# The issuer takes whole bundles (bundles.py): a line's part bundle off a sales-shelf bucket
					# is rounded up to the bundle (140 -> 150), from stems no other line holds; the line's
					# pick list keeps its own stems. A bucket that travelled whole is not rounded.
					if issued_by_variety and not cint(
						frappe.db.get_value(
							"Bucket Allocation Status", {"bucket_id": bucket_id}, "in_transit"
						)
					):
						_round_issue_to_bundles(bucket_id, sale_order_item, issued_by_variety, shelf_items)

					# Draw each key's stems across its rows in turn. Taking the full
					# issued qty off EVERY matching row emptied a bucket split over
					# duplicate rows (60 + 40, 80 issued -> both deleted) and left the
					# sibling line's allocation outstanding against nothing.
					left_to_take = dict(issued_by_variety)
					taken_by_row = {}
					for item in shelf_items:
						variety = item.get("variety")
						key = (variety, item.get("stem_length") or "")
						if key not in left_to_take:
							# One side carries no length: match on variety alone.
							key = next(
								(
									k
									for k in left_to_take
									if k[0] == variety and (not k[1] or not item.get("stem_length"))
								),
								key,
							)
						if left_to_take.get(key, 0) <= 0:
							continue
						row_take = min(flt(item.get("stem_qty")), left_to_take[key])
						left_to_take[key] -= row_take
						taken_by_row[item.name] = row_take

					# A downgraded pick names the line's length (52cm) while the bucket is shelved at its own,
					# longer one (72cm): what no row of the picked length gave comes off the same variety's
					# longer rows, shortest first -- else the issued stems stay on the shelf as if never taken.
					def _cm(length):
						digits = "".join(ch for ch in str(length or "") if ch.isdigit())
						return int(digits) if digits else 0

					quality_b = bool(
						frappe.db.exists(
							"Order Pick List",
							{
								"name": ["in", list({p.parent for p in pick_list_items}) or [""]],
								"quality_b": 1,
							},
						)
					)
					for (variety, length), left in list(left_to_take.items()):
						if left <= 0 or not length:
							continue
						longer = sorted(
							(
								it
								for it in shelf_items
								if it.get("variety") == variety
								and _cm(it.get("stem_length")) > _cm(length)
								and flt(it.get("stem_qty")) - taken_by_row.get(it.name, 0) > 0
							),
							key=lambda it: _cm(it.get("stem_length")),
						)
						# then, for a Quality B order only, the variety's shorter rows, nearest first: a pick at the
						# line's length (62cm) on a bucket shelved shorter (52cm) left its stems on the shelf
						shorter = (
							[]
							if not quality_b
							else sorted(
								(
									it
									for it in shelf_items
									if it.get("variety") == variety
									and _cm(it.get("stem_length")) < _cm(length)
									and flt(it.get("stem_qty")) - taken_by_row.get(it.name, 0) > 0
								),
								key=lambda it: -_cm(it.get("stem_length")),
							)
						)
						for it in longer + shorter:
							if left <= 0:
								break
							take = min(flt(it.get("stem_qty")) - taken_by_row.get(it.name, 0), left)
							taken_by_row[it.name] = taken_by_row.get(it.name, 0) + take
							left -= take
						left_to_take[(variety, length)] = left

					# A bucket left with less than one bunch of the line being issued comes off the shelf whole:
					# the leftover goes to the packhouse with this issue. Not while another line still holds
					# stems of it.
					leftovers = []
					if pick_list_items:
						for item in shelf_items:
							rest = flt(item.get("stem_qty")) - taken_by_row.get(item.name, 0)
							if taken_by_row.get(item.name, 0) <= 0 or rest <= QTY_TOLERANCE_ISSUE:
								continue
							if rest >= _issue_bunch(sale_order_item):
								continue
							if _bucket_held_elsewhere(bucket_id, item.get("variety"), sale_order_item):
								continue
							taken_by_row[item.name] = flt(item.get("stem_qty"))
							leftovers.append(
								{
									"variety": item.get("variety"),
									"length": item.get("stem_length"),
									"qty": rest,
								}
							)

					removed_from_shelf = []
					kept_on_shelf = []
					for item in shelf_items:
						taken = taken_by_row.get(item.name, 0)
						remaining = flt(item.get("stem_qty")) - taken
						# Keyed on `pick_list_items`, NOT on `issued_by_variety`: on a
						# repeated scan every row is already issued=1 so nothing is newly
						# taken, and keying on the latter would delete the balance the
						# first scan just preserved. No pick rows AT ALL means an older
						# caller with nothing to measure against -- only then fall back
						# to the original release-the-whole-bucket behaviour. A variety
						# this issue never touched also keeps its row; one bucket can
						# hold several and only the drawn one should shrink.
						if pick_list_items and (not taken or remaining > 0):
							frappe.db.set_value("Shelf Item", item.name, "stem_qty", remaining)
							frappe.db.set_value("Shelf", item.parent, "modified", frappe.utils.now())
							kept_on_shelf.append(
								{"shelf": item.parent, "variety": item.get("variety"), "remaining": remaining}
							)
							continue

						# Durable removal log: flip this bucket's Shelving Log from
						# 'Shelved' to 'Issued to Sales Order' (with removed_on) so the
						# removal survives the Shelf Item hard-delete below.
						try:
							existing_log = frappe.db.get_value(
								"Shelving Log", {"shelf_item": item.name}, "name"
							)
							if existing_log:
								frappe.db.set_value(
									"Shelving Log",
									existing_log,
									{
										"reason": "Issued to Sales Order",
										"removed_on": frappe.utils.now_datetime(),
									},
								)
							else:
								log = frappe.new_doc("Shelving Log")
								log.bucket_id = bucket_id
								log.shelf = item.parent
								log.shelf_item = item.name
								log.reason = "Issued to Sales Order"
								log.shelved_by = frappe.session.user
								log.removed_on = frappe.utils.now_datetime()
								log.insert(ignore_permissions=True)
						except LOCK_ERRORS:
							raise
						except Exception:
							frappe.log_error("Shelving Log on issue failed", str(bucket_id))
						# Packhouse users may have no delete on Shelf; the bucket must still
						# come off the shelf once it is fully issued.
						frappe.delete_doc("Shelf Item", item.name, force=1, ignore_permissions=True)
						removed_from_shelf.append(item.parent)
						# Touch parent shelf to refresh UI/modified time
						frappe.db.set_value("Shelf", item.parent, "modified", frappe.utils.now())

					# A scan that issues stems but takes fewer off the shelf leaves them listed there though gone:
					# record what it saw, to find out why.
					_log_untaken_issue(
						bucket_id,
						sale_order_item,
						opl_name,
						pick_list_items,
						issued_by_variety,
						left_to_take,
						shelf_items,
						taken_by_row,
					)

					# -------------------------------
					# SETTLE THE ALLOCATION
					# -------------------------------
					# These stems have left the bucket, so their allocation rows stop
					# counting as outstanding and the status' total is re-synced to what
					# is physically left on the shelf. Without both, availability --
					# computed everywhere as `stem_qty - allocated_quantity` -- would
					# subtract the issued stems a second time.
					from upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation import (
						recompute_bas_quantities,
					)

					for (variety, length), taken in issued_by_variety.items():
						if not taken:
							continue
						bas_filters = {"bucket_id": bucket_id, "item_code": variety}
						if length:
							bas_filters["stem_length"] = length
						# the picked length's status first, then every other length of the bucket that
						# holds this line: a downgraded pick (a 72cm bucket issued to a 52cm line) holds
						# its stems on the shelf length's status
						named = frappe.get_all("Bucket Allocation Status", filters=bas_filters, pluck="name")
						others = [
							n
							for n in frappe.get_all(
								"Bucket Allocation Status",
								filters={"bucket_id": bucket_id, "item_code": variety},
								pluck="name",
							)
							if n not in named
						]
						try:
							for bas_name in named + others:
								# locked: a concurrent allocation saving the same status made this save
								# fail (TimestampMismatchError) and left the issued row holding stems
								bas = frappe.get_doc("Bucket Allocation Status", bas_name, for_update=True)
								mine = [
									row
									for row in bas.bucket_allocations
									if row.sales_order_item == sale_order_item
									and not row.cancelled
									and not row.issued
								]
								if bas_name in others and not mine:
									continue
								for row in mine:
									row.issued = 1
									row.db_update()
								# Sum every row still on the shelf for this length -- a
								# single get_value read one arbitrary row.
								shelf_filters = {"bucket_id": bucket_id, "variety": variety}
								if bas.stem_length:
									shelf_filters["stem_length"] = bas.stem_length
								shelf_left = sum(
									flt(q)
									for q in frappe.get_all(
										"Shelf Item", filters=shelf_filters, pluck="stem_qty"
									)
								)
								recompute_bas_quantities(bas, shelf_qty=shelf_left)
								bas.flags.ignore_validate = True
								bas.flags.ignore_mandatory = True
								# an old allocation row can name a Sales Order since deleted: only this
								# line's rows change here, so a dead link elsewhere must not stop the issue
								bas.flags.ignore_links = True
								bas.save(ignore_permissions=True)
						except LOCK_ERRORS:
							raise
						except Exception:
							# the scan fails whole (the outer handler rolls it all back): a pick row marked issued
							# and a shelf drawn down over allocation records left as they were never stays
							frappe.log_error(
								title="Issue: settling Bucket Allocation Status failed",
								message=f"bucket={bucket_id} variety={variety}\n{frappe.get_traceback()}",
							)
							raise

					# -------------------------------
					# ISSUE -> PACKHOUSE (Graded Sold -> Packhouse)
					# -------------------------------
					# Allocation (move_allocation_to_sold) already carried this
					# bucket's stems all the way to the farm's Graded Sold
					# warehouse -- there's nothing left in the coldstore for
					# this scan to move OUT of. This scan is EVENT 3 of the
					# SO Warehouse Mapping chain: the packer physically takes
					# the bucket to the packhouse, so Graded Sold -> Packhouse
					# is what actually needs posting now (replaces the old
					# "Issue From The Cold Store" -> Ungraded Sold transfer,
					# which assumed stock was still sitting in the coldstore
					# at issue time -- it no longer is).
					issue_transfer = None
					# A remote bucket's sale waits for it to be shelved at the sales farm.
					# If that never posted (shelving skipped, or its post failed), post it
					# now so the issue moves this order's stems instead of nothing. Capped
					# by the bucket's own stems at the arrival warehouse, idempotent.
					frappe.db.savepoint("issue_deferred_sale")
					try:
						stock_movement.post_sale_on_arrival(bucket_id, "Roses")
					except LOCK_ERRORS:
						raise
					except Exception:
						_undo_to("issue_deferred_sale")
						frappe.log_error(
							title="Issue: deferred sale failed",
							message=f"bucket={bucket_id}\n{frappe.get_traceback()}",
						)
					# the stores of the farm that packs the order (Chepsito's own when its team packs it there),
					# not the bucket's farm's
					farm = (
						stock_movement.packing_farm(opl_name)
						or next((p.farm for p in pick_list_items if p.farm), None)
						or frappe.db.get_value("Stock Entry", stock_entry_name, "farm")
					)
					# Only the stems this scan issues to this pick list move to the packhouse: a shared
					# bucket keeps the other orders' stems, and a resent scan (nothing newly issued) moves nothing.
					for (variety, _length), qty in issued_by_variety.items() if farm else []:
						if qty <= 0:
							continue
						result = stock_movement.post_issue_to_packhouse(
							bucket_id=bucket_id,
							item_code=variety,
							qty=qty,
							business_unit="Roses",
							farm=farm,
							so_item=sale_order_item,
						)
						issue_transfer = result.get("entry") or issue_transfer
						if not result.get("moved") and result.get("reason"):
							frappe.log_error(
								title="Issue -> Packhouse: nothing moved",
								message=f"bucket={bucket_id} farm={farm} -- {result.get('reason')}",
							)

					for left in leftovers:
						try:
							res = stock_movement.post_leftover_to_packhouse(
								bucket_id,
								left["variety"],
								left["qty"],
								"Roses",
								farm or frappe.db.get_value("Stock Entry", stock_entry_name, "farm"),
								stem_length=left["length"],
								so_item=sale_order_item,
							)
							if not res.get("moved") and res.get("reason"):
								frappe.log_error(
									title="Issue: bucket leftover not moved",
									message=f"bucket={bucket_id} -- {res.get('reason')}",
								)
						except LOCK_ERRORS:
							raise
						except Exception:
							frappe.log_error(
								title="Issue: bucket leftover failed",
								message=f"bucket={bucket_id}\n{frappe.get_traceback()}",
							)

					# The bucket turned up: a replacement that reported it missing (on this or
					# another pick list) is closed as Found.
					try:
						from upande_packhouse.api.bucket_replacement import mark_found

						mark_found(
							bucket_id,
							resolution=_("Issued on {0}").format(
								", ".join(sorted(updated_opls)) or opl_name or "?"
							),
						)
					except LOCK_ERRORS:
						raise
					except Exception:
						frappe.log_error(
							title="Issue: closing the bucket's replacement failed",
							message=f"bucket={bucket_id}\n{frappe.get_traceback()}",
						)

					# -------------------------------
					# Commit all changes
					# -------------------------------
					frappe.db.commit()
					_submit_for_packing(updated_opls)

					frappe.response.message = (
						f"Bucket {bucket_id} successfully issued to {sale_order_item}, and removed from shelf"
					)
					frappe.response.http_status_code = 200
					frappe.response.data = {
						"stock_entry": stock_entry_name,
						"bucket_id": bucket_id,
						"previous_issued_to": current_issued_to,
						"new_issued_to": sale_order_item,
						"updated_child_rows": len(pick_list_items),
						"affected_opls": list(updated_opls),
						"removed_from_shelf_count": len(removed_from_shelf),
						"shelves_affected": list(
							set(removed_from_shelf) | {k["shelf"] for k in kept_on_shelf}
						),
						# Buckets the picker drew from but did not empty -- they stay
						# on the shelf with the reduced count.
						"kept_on_shelf": kept_on_shelf,
						"updated_at": frappe.utils.now(),
						"issue_transfer": issue_transfer,
						"status": "issued_and_child_updated",
					}

	except Exception as e:
		frappe.db.rollback()
		if isinstance(e, LOCK_ERRORS):
			# another scan's lock: tried again by issueBucketToSaleOrderItem
			raise
		# Log the TRACEBACK, not the exception object. frappe.log_error treats a
		# truthy `message` as the text to store, so passing `e` stored str(e) --
		# and an exception raised with no message (a bare `raise SomeError`, an
		# AssertionError, a StopIteration) left an Error Log whose error field
		# was completely empty, with the real stack lost. Confirmed real data:
		# Coldstore Issue Error for bucket 398ba7 / OPL-2026-00172, error "".
		frappe.log_error(
			title="Coldstore Issue Error",
			message=(
				f"bucket={bucket_id if 'bucket_id' in locals() else '?'} "
				f"soi={sale_order_item if 'sale_order_item' in locals() else '?'} "
				f"opl={opl_name if 'opl_name' in locals() else '?'}\n"
				f"{type(e).__name__}: {e!s}\n\n{frappe.get_traceback(with_context=True)}"
			),
		)
		detail = str(e) or type(e).__name__
		frappe.response.message = f"Error issuing bucket: {detail}"
		frappe.response.http_status_code = 500
		frappe.response.data = {"error": detail, "error_type": type(e).__name__}


@frappe.whitelist()
def receiveBucketTrip():
	# Shared with the Transfer Scheduling page (see dispatchBucketTrip above).
	from upande_packhouse.api import transfer_control

	transfer_control.receiveBucketTrip()


@frappe.whitelist()
def reportAppVersion():
	# reportAppVersion
	# Record one Mobile App Version Log row per authenticated user per day.
	# Sandbox rules:
	#   - no imports
	#   - no return statements (set frappe.response instead)
	#   - no augmented assignment, no in-place slicing
	#   - no hasattr/isinstance, no os/file/exec
	#   - use str() for date conversions

	user = frappe.session.user

	if user == "Guest":
		frappe.throw(_("Authentication required."))

	data = frappe.form_dict or {}
	app_version = data.get("app_version")
	platform = data.get("platform")
	device_model = data.get("device_model")

	if not app_version:
		frappe.throw(_("app_version is required."))

	today_str = str(frappe.utils.today())
	now_str = str(frappe.utils.now())

	existing = frappe.db.get_all(
		"Mobile App Version Log",
		filters={
			"user": user,
			"reported_on": [">=", today_str + " 00:00:00"],
		},
		fields=["name"],
		limit_page_length=1,
		order_by="reported_on desc",
	)

	if existing:
		log_name = existing[0]["name"]
		frappe.db.set_value(
			"Mobile App Version Log",
			log_name,
			{
				"app_version": app_version,
				"platform": platform,
				"device_model": device_model,
				"reported_on": now_str,
			},
		)
		action = "updated"
	else:
		doc = frappe.get_doc(
			{
				"doctype": "Mobile App Version Log",
				"user": user,
				"app_version": app_version,
				"platform": platform,
				"device_model": device_model,
				"reported_on": now_str,
			}
		)
		doc.insert(ignore_permissions=True)
		log_name = doc.name
		action = "created"

	frappe.response["message"] = {
		"ok": True,
		"name": log_name,
		"action": action,
		"user": user,
		"app_version": app_version,
	}


@frappe.whitelist(methods=["POST"])
def setSchedulerOrder():
	# Frappe Server Script (Type: API), api_method = setSchedulerOrder
	# Persists the drag order of the Ready Lines column.
	# Payload: { "order": ["OPL-xxx", "OPL-yyy", ...] }  (top -> bottom)
	# Writes schedule_number = 1..N onto each OPL in that order.
	# Constraints: no return/def/import/+=/.append — use list = list + [x], dict[k]=v

	frappe.response["message"] = {"success": False, "error": "Script failed"}

	try:
		# order arrives as a "|~|"-joined string (safe_exec blocks json/imports)
		order_raw = frappe.form_dict.get("order") or ""
		order = []
		parts = order_raw.split("|~|")
		p = 0
		while p < len(parts):
			v = parts[p].strip()
			if v != "":
				order = order + [v]
			p = p + 1

		if not order:
			frappe.response["message"] = {"success": False, "error": "No order provided"}
		else:
			updated = 0
			i = 0
			while i < len(order):
				oid = order[i]
				if frappe.db.exists("Order Pick List", oid):
					frappe.db.set_value("Order Pick List", oid, "schedule_number", i + 1)
					updated = updated + 1
				i = i + 1
			frappe.db.commit()
			frappe.response["message"] = {"success": True, "updated": updated}

	except Exception as e:
		frappe.response["message"] = {"success": False, "error": str(e)}


def _write_shelved_log(shelf_item_row, shelf_id, farm):
	"""Write a Shelving Log "Shelved" row for one just-created Shelf Item row.
	Called once per Shelf Item row a bucket produces (a bucket can carry
	several varieties/lengths). shelf_item_row must already have its `name`
	populated (i.e. called after the parent Shelf has been saved)."""
	frappe.get_doc(
		{
			"doctype": "Shelving Log",
			"bucket_id": shelf_item_row.bucket_id,
			"shelf": shelf_id,
			"farm": farm,
			"variety": shelf_item_row.variety,
			"stem_length": shelf_item_row.stem_length,
			"stem_qty": shelf_item_row.stem_qty,
			"greenhouse": shelf_item_row.greenhouse,
			"warehouse": shelf_item_row.warehouse,
			"cut_stage": shelf_item_row.get("cut_stage"),
			"harvest_date": shelf_item_row.harvest_date,
			"receiving_date": shelf_item_row.receiving_date,
			"harvester": shelf_item_row.get("harvester"),
			"graded_by": shelf_item_row.get("graded_by"),
			"grading_date": shelf_item_row.get("grading_date"),
			"reason": "Shelved",
			"shelved_on": frappe.utils.now(),
			"shelved_by": frappe.session.user,
			"shelf_item": shelf_item_row.name,
		}
	).insert(ignore_permissions=True)


def _grade_b_warehouse(bucket_id, item_code):
	"""The Grade B warehouse holding the bucket's current stems of `item_code` (upande_quality), else None."""
	try:
		from upande_quality import grade_b
	except ImportError:
		return None
	return grade_b.current_warehouse(bucket_id, item_code)


# the apps send a JSON body: POST only
@frappe.whitelist(methods=["POST"])
def shelveBucket():
	"""Shelve a received bucket onto a Shelf (adapted from the v15 shelving server
	script to the v16 schema). A bucket may now carry SEVERAL varieties (multi-item
	receiving), so one Shelf Item is created per received variety. Shelf capacity is
	enforced by counting DISTINCT buckets on the shelf (max 2), not rows.

	Schema notes vs v15: receiving/harvest entries key on `bucket_id`
	(not custom_bucket_id); stem length falls back to the receiving entry's
	`custom_stem_length`; Shelf Item has no `custom_stem_length`; Bucket Reuse
	Anomaly does not exist here (guarded)."""

	data = frappe.request.get_json() or {}
	result = {}

	# ── VALIDATION ───────────────────────────────────────────────────────────
	result["passed"] = True
	result["stale_transfer_shelves"] = []
	shelf_id = data.get("shelf_id")
	bucket_id = data.get("bucket_id")
	farm = data.get("farm")

	def _fail(reason, message):
		result["passed"] = False
		frappe.response["data"] = {
			"status": "failed",
			"reason": reason,
			"message": message,
			"payload": {"shelf_id": shelf_id, "bucket_id": bucket_id},
		}

	if not shelf_id:
		_fail("shelf_id_not_null", "Shelf ID is missing.")
		return
	if not bucket_id:
		_fail("bucket_id_not_null", "Bucket ID is missing.")
		return
	if not farm:
		_fail("farm_not_null", "Farm is missing.")
		return
	from upande_packhouse.api.sea_freight import shelving_block

	sea_freight = shelving_block(bucket_id)
	if sea_freight:
		_fail("sea_freight", sea_freight)
		return

	# One shelving of a bucket at a time: a second scanner (or a resend to another shelf) waits for this one,
	# then finds the bucket already shelved below instead of posting its arrival and sale again.
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- nothing of this request written yet
	stock_movement.lock_bucket(bucket_id)

	# load / create the shelf
	if frappe.db.exists("Shelf", shelf_id):
		shelf_doc = frappe.get_doc("Shelf", shelf_id)
	else:
		shelf_doc = frappe.new_doc("Shelf")
		shelf_doc.name = shelf_id
		shelf_doc.shelf_id = shelf_id
		shelf_doc.insert(ignore_permissions=True)
	result["shelf_doc"] = shelf_doc

	# already on THIS shelf: refused, saying so (a bucket on ANOTHER shelf moves, below)
	for item in shelf_doc.items or []:
		if (item.bucket_id or "").lower() == bucket_id.lower():
			_fail("duplicate_entry", "The bucket is already shelved on this shelf ({0}).".format(shelf_id))
			return

	# on ANOTHER shelf: at this farm it is already shelved here, refused; at another farm it has physically come
	# here from there (its trolley / truck scan was skipped), so it moves -- taken off the old shelf once shelved
	other_shelves = frappe.db.sql(
		"""SELECT name, parent FROM `tabShelf Item` WHERE bucket_id = %s AND parent != %s FOR UPDATE""",
		(bucket_id, shelf_id),
		as_dict=True,
	)
	if other_shelves:
		here = shelf_doc.get("farm") or farm
		farm_of = dict(
			frappe.get_all(
				"Shelf",
				filters={"name": ("in", list({r.parent for r in other_shelves}))},
				fields=["name", "farm"],
				as_list=True,
			)
		)
		same_farm = [r.parent for r in other_shelves if here and farm_of.get(r.parent) == here]
		if same_farm:
			_fail("duplicate_entry", "The bucket is already shelved on {0}.".format(same_farm[0]))
			return
		result["stale_transfer_shelves"] = other_shelves

	# capacity — count DISTINCT buckets on the shelf, not rows (a bucket spans
	# several Shelf Item rows when it carries several varieties).
	existing_buckets = {(it.bucket_id or "").lower() for it in (shelf_doc.items or [])}
	existing_buckets.discard(bucket_id.lower())
	if len(existing_buckets) >= 2:
		_fail("two_buckets_per_shelf", "The shelf is full.")
		return

	# ── FETCH LATEST RECEIVING ───────────────────────────────────────────────
	entries = frappe.get_all(
		"Stock Entry",
		filters={
			"stock_entry_type": ["in", ["Receiving", "Late Receipt"]],
			"custom_bucket_id": bucket_id,
			"docstatus": 1,
		},
		fields=["name"],
		order_by="creation desc",
		limit=1,
	)
	if not entries:
		frappe.response["data"] = {
			"status": "failed",
			"reason": "not_received",
			"message": "This bucket has no Receiving or Late Receipt entry.",
			"payload": {"bucket_id": bucket_id},
		}
		return
	receiving_doc = frappe.get_doc("Stock Entry", entries[0].name)

	# ── FRESHNESS GATES (harvest->receiving <=1 day; receiving not stale) ─────
	today_date = frappe.utils.getdate(frappe.utils.today())
	recv_date = frappe.utils.getdate(receiving_doc.posting_date)
	harvest_entry = frappe.get_all(
		"Stock Entry",
		filters={
			"stock_entry_type": "Harvesting",
			"custom_bucket_id": bucket_id,
			"posting_date": recv_date,
			"docstatus": 1,
		},
		fields=["name", "posting_date"],
		order_by="creation desc",
		limit=1,
	) or frappe.get_all(
		"Stock Entry",
		filters={
			"stock_entry_type": "Harvesting",
			"custom_bucket_id": bucket_id,
			"posting_date": frappe.utils.add_days(recv_date, -1),
			"docstatus": 1,
		},
		fields=["name", "posting_date"],
		order_by="creation desc",
		limit=1,
	)
	if not harvest_entry:
		frappe.response["data"] = {
			"status": "failed",
			"reason": "no_matching_harvest",
			"message": "No harvesting entry found for bucket {0} within 1 day of receiving date ({1}).".format(
				bucket_id, recv_date
			),
			"payload": {"bucket_id": bucket_id, "received_on": str(recv_date)},
		}
		return
	harvest_date = frappe.utils.getdate(harvest_entry[0].posting_date)
	gap = (recv_date - harvest_date).days
	if gap > 1:
		frappe.response["data"] = {
			"status": "failed",
			"reason": "harvest_receiving_gap_too_large",
			"message": "Bucket harvested on {0} but received on {1} ({2} days apart). Maximum allowed gap is 1 day.".format(
				harvest_date, recv_date, gap
			),
			"payload": {
				"bucket_id": bucket_id,
				"harvested_on": str(harvest_date),
				"received_on": str(recv_date),
				"gap_days": gap,
			},
		}
		return
	origin_farm = receiving_doc.get("farm") or farm
	max_allowed_days = 50 if origin_farm and origin_farm.lower() == "kapkolia" else 40
	days_since = (today_date - recv_date).days
	if days_since > max_allowed_days:
		frappe.response["data"] = {
			"status": "failed",
			"reason": "stale_receiving_date",
			"message": "Cannot shelf bucket — received on {0} ({1} days ago). Maximum allowed for {2} is {3} day(s).".format(
				recv_date, days_since, origin_farm, max_allowed_days
			),
			"payload": {
				"bucket_id": bucket_id,
				"origin_farm": origin_farm,
				"received_on": str(recv_date),
				"days_since_receiving": days_since,
				"max_allowed_days": max_allowed_days,
			},
		}
		return

	# What is still in the bucket: each variety at each length it was received at, less what left it since
	fill = [
		r for r in shelving_fill.fill_rows(bucket_id, receiving_doc) if r["qty"] > shelving_fill.TOLERANCE
	]
	if not fill:
		_fail("nothing_left", shelving_fill.nothing_left_message(bucket_id, receiving_doc))
		return

	# A shelf belongs to its farm: shelving onto it counts at THAT farm, whatever the
	# app is set to; the correction is recorded. Except a bucket already on its way
	# from the app's own (remote) farm: the person is still there, so a sales-farm
	# shelf is a mis-scan, not the arrival — checked against the app's farm below.
	from upande_packhouse.api.transfer_control import remote_shelving_block

	app_farm = farm
	if (
		shelf_doc.farm
		and farm
		and shelf_doc.farm.lower() != str(farm).lower()
		and not remote_shelving_block(bucket_id, farm)
	):
		from upande_packhouse.api import transfer_control as tc

		tc.log_transfer_event(
			bucket_id,
			"Shelving farm corrected",
			farm=farm,
			shelf=shelf_id,
			details="App set to {0}; shelf {1} belongs to {2} — shelved at {2}".format(
				farm, shelf_id, shelf_doc.farm
			),
		)
		farm = shelf_doc.farm

	# Already transferred: only the sales farm can shelve it (a remote shelf is refused).
	blocked = remote_shelving_block(bucket_id, farm) or remote_shelving_block(bucket_id, app_farm)
	reason = "already_transferred"
	if not blocked:
		# At the sales farm: a bucket still waiting at a remote farm that never went on a
		# trolley / truck there never arrived.
		from upande_packhouse.api.transfer_control import hub_shelving_block

		blocked = hub_shelving_block(bucket_id, farm)
		reason = "not_transferred" if blocked else reason
	if not blocked:
		# On its way to a sales farm: only that sales farm or the farm it is leaving may shelve it.
		from upande_packhouse.api.remote_transfer.third_farm import third_farm_shelving_block

		blocked = third_farm_shelving_block(bucket_id, farm)
		reason = "wrong_farm" if blocked else reason
	# a Quality B bucket coming to its sales farm is shelved there like export (its stems come from its farm's
	# Grade B warehouse, see _grade_b_warehouse); Issuing's Arrived stays for one never shelved
	if blocked:
		from upande_packhouse.api import transfer_control as tc

		tc.log_transfer_event(
			bucket_id, "Shelving refused", outcome="Refused", farm=farm, shelf=shelf_id, details=blocked
		)
		frappe.response["data"] = {
			"status": "failed",
			"reason": reason,
			"message": blocked
			if reason in ("not_transferred", "wrong_farm")
			else blocked + " Shelve it at the sales farm.",
			"payload": {"shelf_id": shelf_id, "bucket_id": bucket_id},
		}
		return

	# ── TRANSIT / OPL updates for transfer buckets (local buckets untouched) ──
	# Shelved back at its remote farm while flagged on a trolley / truck (allowed by
	# Production Settings): it never left, so it is waiting there again.
	from upande_packhouse.api import transfer_control as _tc

	_tc.return_to_farm(bucket_id, farm)
	# Shelved at a third farm on its way to the sales farm (the truck dropped it there): it waits there now.
	from upande_packhouse.api.remote_transfer.third_farm import wait_at_third_farm

	wait_at_third_farm(bucket_id, farm, shelf_id)
	# At the hub: a bucket whose truck load never reached the server goes on the trip
	# that planned it first, so that trip records it and ends as it is shelved.
	frappe.db.savepoint("shelve_planned_load")
	try:
		result["load_recorded_on_arrival"] = _tc.record_planned_load_on_arrival(bucket_id, farm)
	except Exception:
		_undo_to("shelve_planned_load")
		frappe.log_error("Record planned load on arrival failed", frappe.get_traceback())
	_shelve_update_transit_status(bucket_id, shelf_id, farm, result)

	# ── SHELVE: one Shelf Item per variety and stem length still in the bucket ──
	stem_length = receiving_doc.get("custom_stem_length")
	variety = receiving_doc.items[0].item_code if receiving_doc.items else None
	origin_greenhouse = receiving_doc.items[0].s_warehouse if receiving_doc.items else None
	if not shelf_doc.farm:
		shelf_doc.farm = farm
	total_qty = 0
	new_items = []
	# A Receiving entry carries a row per Harvesting scan: one Shelf Item per variety
	# and length (fill_rows merges them), as every availability read joins Bucket
	# Allocation Status per row.
	merged = {(r["item_code"], r["stem_length"]): r for r in fill}
	# Same stock rule as createShelvingEntry: shelving at the farm the route lands on
	# (Kapkolia) posts the Remote Transfers leg and the shelf row gets that warehouse;
	# shelving at the bucket's own remote farm moves nothing.
	at_arrival = False
	for ri in merged.values():
		arrival = stock_movement.post_arrival(
			bucket_id=bucket_id,
			item_code=ri["item_code"],
			qty=ri["qty"],
			# a Grade B bucket's stems are in its farm's Grade B warehouse
			source_warehouse=_grade_b_warehouse(bucket_id, ri["item_code"]) or ri["t_warehouse"],
			business_unit="Roses",
			farm=farm,
			stem_length=ri["stem_length"] or stem_length,
		)
		ri["t_warehouse"] = arrival["warehouse"]
		at_arrival = at_arrival or arrival.get("at_arrival", False)
	for ri in merged.values():
		new_item = shelf_doc.append("items", {})
		new_item.bucket_id = bucket_id
		new_item.variety = ri["item_code"]
		new_item.date_added = frappe.utils.now_datetime()
		new_item.stem_length = ri["stem_length"] or stem_length
		new_item.stem_qty = ri["qty"]
		new_item.greenhouse = ri["s_warehouse"]
		new_item.warehouse = ri["t_warehouse"]
		new_item.farm = farm
		new_item.harvest_date = harvest_date
		new_item.receiving_date = recv_date
		total_qty += ri["qty"] or 0
		new_items.append(new_item)
	shelf_doc.save(ignore_permissions=True)
	# Arrived: the sale allocation deferred for this remote bucket posts now.
	if at_arrival:
		# Shelving at the hub has started: its truck has arrived (no "arrived" button).
		from upande_packhouse.api.remote_transfer.transfer_scheduling import auto_arrive_for_bucket

		auto_arrive_for_bucket(bucket_id)
		result["sale_on_arrival"] = stock_movement.post_sale_on_arrival(bucket_id, "Roses")

	# Shelving Log: one "Shelved" row per Shelf Item row just created.
	for new_item in new_items:
		_write_shelved_log(new_item, shelf_id, farm)

	# skipped-transfer self-heal (remove stale remote Shelf Items; anomaly guarded)
	for shi in result.get("stale_transfer_shelves") or []:
		try:
			frappe.delete_doc("Shelf Item", shi.get("name"), force=1, ignore_permissions=True)
			frappe.db.set_value("Shelf", shi.get("parent"), "modified", frappe.utils.now())
		except Exception:
			pass
	_follow_moved_bucket(
		bucket_id, {shi.get("parent") for shi in result.get("stale_transfer_shelves") or []}, shelf_id, farm
	)

	# clear BAS transit flags so the balance becomes allocatable
	_shelve_update_bas(bucket_id, variety, farm, shelf_id, result)
	_shelve_check_submit_opl(bucket_id, result)

	# The truck that brought this bucket is back at its final destination once nothing
	# it carried is still in transit: receive its trip so it can be routed/planned again.
	# A bucket that was replaced as missing has turned up: close its replacement record.
	try:
		from upande_packhouse.api.bucket_replacement import mark_found

		result["replacements_found"] = mark_found(bucket_id, shelf_id, farm)
	except Exception:
		frappe.log_error("Mark replaced bucket found failed", frappe.get_traceback())

	result["trips_received"] = []
	frappe.db.savepoint("shelve_receive_trips")
	try:
		from upande_packhouse.api.transfer_control import auto_receive_trucks_for_bucket

		result["trips_received"] = auto_receive_trucks_for_bucket(bucket_id)
	except Exception:
		_undo_to("shelve_receive_trips")
		frappe.log_error("Auto-receive trip on shelving failed", frappe.get_traceback())

	# Committed explicitly: this endpoint is whitelisted without `methods`, so it
	# is reachable over GET, and frappe rolls back writes made during a GET
	# request -- without this the caller gets a success response and no change.
	frappe.db.commit()  # nosemgrep: frappe-manual-commit, whitelisted-side-effect-on-get -- GET kept for existing scanner clients
	frappe.response["data"] = {
		"status": "success",
		"message": "Bucket {0} shelved successfully with {1} stems.".format(bucket_id, total_qty),
		"payload": {
			"shelf_id": shelf_id,
			"bucket_id": bucket_id,
			"stems": total_qty,
			"stem_length": stem_length,
			"transit_updated": result.get("transit_updated", False),
			"bas_updated": result.get("bas_updated", False),
			"opl_submitted": result.get("opl_submitted", []),
			"trips_received": result.get("trips_received", []),
			# Transfer bucket shelved away from its sales farm: still awaiting its truck.
			"transfer_pending": result.get("transfer_pending", []),
		},
	}


def _shelve_update_transit_status(bucket_id, shelf_id, farm, result):
	"""Mark a transfer bucket ARRIVED: shelving it at its order's sales farm (the
	OPL's farm, else the transfer hub) clears awaiting/loaded/in-transit and sets
	shelved. Shelved anywhere else (e.g. re-shelved at the remote farm) it is still
	waiting for its truck, so its flags are left alone.

	Dispatch flags "the first N open buckets" of an (order, farm), not the buckets
	actually loaded. If this bucket arrives unflagged while another bucket of the
	same order and farm is still flagged on a truck, that truck carried THIS one: it
	takes over the truck and the other goes back to waiting. Otherwise the truck
	would show a bucket in transit forever and its trip would never auto-receive."""
	from upande_packhouse.api.transfer_control import opl_hub, transfer_hub

	result["transit_updated"] = False
	opl_names = frappe.get_all(
		"Pick List Item",
		filters={"bucket": bucket_id, "parenttype": "Order Pick List"},
		pluck="parent",
		distinct=True,
	)
	updated, skipped = [], []
	# One physical bucket can fill several orders: it arrives for all of them. When any
	# order's rows of it were on a truck, that truck carried it -- the other orders'
	# rows never take over another bucket's truck.
	carried = bool(
		opl_names
		and frappe.db.sql(
			"""SELECT 1 FROM `tabPick List Item` WHERE parenttype = 'Order Pick List'
			AND bucket = %(b)s AND parent IN %(o)s AND IFNULL(in_transit, 0) = 1
			AND IFNULL(shelved, 0) = 0 LIMIT 1""",
			{"b": bucket_id, "o": tuple(opl_names)},
		)
	)
	for opl_name in opl_names:
		opl = frappe.get_doc("Order Pick List", opl_name)
		# A submitted OPL only has transfer rows when a bucket was replaced at issuing
		# from a remote farm (offline_issue.replace_for_issuing): it arrives the same way.
		if opl.docstatus not in (0, 1):
			continue
		# opl_rows, not opl.locations: the table fieldname is `table_ytkc`, so
		# `locations` never matched and a transferred bucket shelved at the sales
		# farm was never marked shelved on its pick row (the OPL couldn't submit).
		rows = stock_movement.opl_rows(opl)
		mine = [
			row
			for row in rows
			if (row.bucket or "").lower() == bucket_id.lower()
			and (row.in_transit or row.awaiting_transfer or row.loaded_in_trolley)
		]
		if not mine:
			continue
		# No sales farm resolvable (OPL farm blank, hub unset and ambiguous): arrive
		# wherever it is shelved, as before, rather than block shelving.
		sales_farm = opl_hub(opl.name) or opl.get("farm") or transfer_hub(required=False)
		if sales_farm and (farm or "").lower() != sales_farm.lower():
			skipped.append({"opl": opl.name, "sales_farm": sales_farm})
			continue
		if not carried and not any(row.in_transit for row in mine):
			_take_over_truck(rows, mine)
		for row in mine:
			row.in_transit = 0
			row.awaiting_transfer = 0
			row.loaded_in_trolley = 0
			row.shelved = 1
			row.shelf = shelf_id
		if opl.docstatus == 1:
			# Here now: ready to be scanned and issued like the rest of the order.
			for row in mine:
				row.custom_ready_for_packing = 1
			for row in rows:
				row.db_update()
		else:
			opl.save(ignore_permissions=True)
		updated.append(opl.name)
	if updated:
		result["transit_updated"] = True
		result["transit_opl"] = updated[0]
	if skipped:
		# Not an error — the bucket is shelved, just not arrived yet.
		result["transfer_pending"] = skipped


def _take_over_truck(rows, mine):
	"""`mine` (the arriving bucket's rows) was never flagged in transit. Find another
	bucket of the same order and origin farm still flagged on the road and swap their
	truck flags: the arriving bucket gets the transfer truck, the other bucket goes
	back to awaiting with whatever transit_truck value this one had."""
	farm_of = lambda r: (r.source_warehouse or r.warehouse or "").split(" ")[0]  # noqa: E731
	origin = farm_of(mine[0])
	own = {r.name for r in mine}
	stand_in = next(
		(
			r
			for r in rows
			if r.name not in own and r.in_transit and not r.shelved and r.bucket and farm_of(r) == origin
		),
		None,
	)
	if not stand_in:
		return
	truck, previous = stand_in.transit_truck, mine[0].transit_truck
	# A bucket spans several rows (one per variety) — move all of the stand-in's. It
	# never left the farm: back to awaiting, off the trolley and off the trip, so it
	# can't count as loaded on one truck and then be loaded onto another.
	for r in rows:
		if (r.bucket or "").lower() == stand_in.bucket.lower():
			r.in_transit = 0
			r.loaded_in_trolley = 0
			r.trolley_id = None
			r.awaiting_transfer = 1
			r.transit_truck = previous
	try:
		from upande_packhouse.api.transfer_control import _bucket_trip_rows, _drop_bucket_from_trips

		key = stand_in.bucket.upper()
		_drop_bucket_from_trips(
			key,
			_bucket_trip_rows({key}).get(key, []),
			"its truck flag went to {0}, which arrived".format(mine[0].bucket),
		)
	except Exception:
		frappe.log_error("Take over truck: removing stand-in from its trip failed", frappe.get_traceback())
	for r in mine:
		r.transit_truck = truck


def _follow_moved_bucket(bucket_id, old_shelves, shelf_id, farm):
	"""A bucket moved off `old_shelves` onto `shelf_id`: the pick rows still to pick it and its allocation
	records point at the new shelf, so packers are sent where it is."""
	old = tuple(s for s in old_shelves or () if s and s != shelf_id)
	if not old:
		return
	try:
		frappe.db.sql(
			"""UPDATE `tabPick List Item` SET shelf = %(new)s
			WHERE parenttype = 'Order Pick List' AND bucket = %(b)s AND shelf IN %(old)s
			  AND IFNULL(issued, 0) = 0""",
			{"new": shelf_id, "b": bucket_id, "old": old},
		)
		frappe.db.sql(
			"""UPDATE `tabBucket Allocation Status` SET shelf_location = %(new)s, shelf_farm = %(farm)s
			WHERE bucket_id = %(b)s AND shelf_location IN %(old)s""",
			{"new": shelf_id, "farm": farm, "b": bucket_id, "old": old},
		)
		frappe.db.sql(
			"""UPDATE `tabShelving Log` SET removed_on = %(now)s, reason = 'Transferred (Trolley/Truck)'
			WHERE bucket_id = %(b)s AND shelf IN %(old)s AND removed_on IS NULL""",
			{"now": frappe.utils.now_datetime(), "b": bucket_id, "old": old},
		)
	except Exception:
		frappe.log_error("Moved bucket: pick rows / allocation not updated", frappe.get_traceback())


def _shelve_update_bas(bucket_id, variety, farm, shelf_id, result):
	result["bas_updated"] = False
	try:
		# Shelved again after a new harvest: what orders held in the last life of this bucket is released first,
		# so it is not subtracted from the new flowers (see bucket_reuse).
		from upande_packhouse.bucket_reuse import release_reused_bucket

		reuse = release_reused_bucket(bucket_id)
		result["reuse_released"] = len(reuse["released"]) + reuse["cancelled"] + reuse["pending"]
	except Exception:
		frappe.log_error("Release of old allocation at shelving failed", frappe.get_traceback())
	try:
		bas_name = frappe.db.get_value(
			"Bucket Allocation Status", {"bucket_id": bucket_id, "item_code": variety}, "name"
		)
		if bas_name:
			bas = frappe.get_doc("Bucket Allocation Status", bas_name)
			if bas.in_transit == 1:
				bas.in_transit = 0
				bas.shelf_farm = farm
				bas.shelf_location = shelf_id
				bas.available_quantity = (bas.total_quantity or 0) - (bas.allocated_quantity or 0)
				bas.save(ignore_permissions=True)
				result["bas_updated"] = True
				result["bas_available_qty"] = bas.available_quantity
	except Exception:
		frappe.log_error("BAS Transit Update Failed", frappe.get_traceback())


def _shelve_check_submit_opl(bucket_id, result):
	# Delegates entirely to the single central readiness check
	# (sales_allocation._try_submit_opl_if_complete / opl_submit_blockers)
	# instead of a separate, weaker "are the transfer rows shelved" loop.
	# That loop used to start `all_ready = True` and only ever flip it to
	# False for rows already flagged as a transfer -- an OPL with NO transfer
	# rows at all (or one whose transfer rows just got shelved) would submit
	# the instant this ran, regardless of whether its required stems were
	# actually fully allocated yet, or whether a mixed-box/bunch OPL's sibling
	# colour-lines were still unallocated. See order_pick_list.py's
	# before_submit for the doctype-level backstop this is now also covered
	# by even if this call site were ever bypassed.
	# the v2 check: it is the original's plus Allow Partial Packing, so a pick list of complete boxes
	# submits as its remote buckets are shelved
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2 import (
		_try_submit_opl_if_complete,
	)

	result["opl_submitted"] = []
	try:
		for row in frappe.db.sql(
			"SELECT DISTINCT parent FROM `tabPick List Item` WHERE bucket = %s", bucket_id, as_dict=True
		):
			# Skip (don't re-report) an OPL that was already submitted before
			# this bucket-shelve event -- _try_submit_opl_if_complete is
			# idempotent and would still return True for it, but only a
			# freshly-submitted-just-now OPL belongs in this response.
			if frappe.db.get_value("Order Pick List", row.parent, "docstatus") == 1:
				continue
			if _try_submit_opl_if_complete(row.parent):
				result["opl_submitted"].append(row.parent)
	except Exception:
		frappe.log_error("OPL Auto-Submit Check Failed", frappe.get_traceback())


# ============================================================
# BUCKET DISPATCH — empty buckets sent from the packhouse/coldroom to a farm
# ahead of harvest, scanned onto a truck, then scanned again as "received" at
# the farm on arrival. The desktop reconciliation dashboard compares, per farm
# per day: how many were dispatched, how many were actually used in that
# farm's Harvesting Stock Entries, and how many were confirmed received at the
# farm — the gaps are the operational signal (buckets lost/short in transit,
# or sent but not used).
# ============================================================
@frappe.whitelist()
def getInternalLogisticsTrucks():
	# Vehicles used for internal farm/packhouse logistics — same fleet the
	# existing Bucket Requests "Load to truck" picker uses (Vehicle whose
	# "Dispatch Truck?" flag is UNCHECKED; that flag marks the CUSTOMER
	# delivery fleet, so unchecked == internal logistics).
	try:
		rows = frappe.get_all(
			"Vehicle",
			filters={"custom_dispatch_truck": 0},
			fields=["name", "license_plate"],
			order_by="name asc",
			limit_page_length=0,
		)
		frappe.response["message"] = {
			"status": "success",
			"trucks": [{"name": r.name, "license_plate": r.license_plate or ""} for r in rows],
		}
	except Exception as e:
		frappe.log_error("getInternalLogisticsTrucks failed", frappe.get_traceback())
		frappe.response["message"] = {"status": "error", "message": str(e), "trucks": []}


@frappe.whitelist(methods=["POST"])
def createBucketDispatch():
	# Scan a batch of empty buckets onto a truck bound for a farm. One call at
	# the end of the scan (mirrors createHarvestStockEntry/submitBatchQuality)
	# rather than one round-trip per scan.
	try:
		payload = frappe.request.get_json() or frappe.form_dict
		target_farm = payload.get("target_farm")
		vehicle = payload.get("vehicle")
		bucket_ids = payload.get("bucket_ids") or []
		remarks = payload.get("remarks") or ""

		if isinstance(bucket_ids, str):
			bucket_ids = json.loads(bucket_ids) if bucket_ids else []

		if not target_farm:
			frappe.response["status"] = "error"
			frappe.response["http_status_code"] = 400
			frappe.response["message"] = {"status": "error", "message": _("Target farm is required")}
			return
		if not vehicle:
			frappe.response["status"] = "error"
			frappe.response["http_status_code"] = 400
			frappe.response["message"] = {"status": "error", "message": _("Vehicle is required")}
			return
		if not bucket_ids:
			frappe.response["status"] = "error"
			frappe.response["http_status_code"] = 400
			frappe.response["message"] = {"status": "error", "message": _("Scan at least one bucket")}
			return
		if not frappe.db.exists("Farm", target_farm):
			frappe.response["status"] = "error"
			frappe.response["http_status_code"] = 400
			frappe.response["message"] = {
				"status": "error",
				"message": _("Unknown farm: {0}").format(target_farm),
			}
			return
		if not frappe.db.exists("Vehicle", vehicle):
			frappe.response["status"] = "error"
			frappe.response["http_status_code"] = 400
			frappe.response["message"] = {
				"status": "error",
				"message": _("Unknown vehicle: {0}").format(vehicle),
			}
			return

		# Soft check only — some fleets may not have the flag maintained, so this
		# warns via the response rather than blocking the dispatch outright.
		is_internal = frappe.db.get_value("Vehicle", vehicle, "custom_dispatch_truck")
		warning = ""
		if is_internal:
			warning = _("{0} is flagged as a customer-delivery truck, not internal logistics.").format(
				vehicle
			)

		now = frappe.utils.now()
		seen = set()
		rows = []
		for b in bucket_ids:
			bid = str(b).strip()
			if not bid or bid in seen:
				continue
			seen.add(bid)
			rows.append({"bucket_id": bid, "scanned_time": now})

		doc = frappe.get_doc(
			{
				"doctype": "Bucket Dispatch",
				"target_farm": target_farm,
				"vehicle": vehicle,
				"dispatched_by": frappe.session.user,
				"dispatch_datetime": now,
				"remarks": remarks,
				"buckets": rows,
			}
		)
		doc.insert(ignore_permissions=True)
		frappe.db.commit()

		frappe.response["message"] = {
			"status": "success",
			"message": _("{0} buckets dispatched to {1}").format(len(rows), target_farm),
			"name": doc.name,
			"total_dispatched": doc.total_dispatched,
			"warning": warning,
		}
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error("createBucketDispatch failed", frappe.get_traceback())
		frappe.response["status"] = "error"
		frappe.response["http_status_code"] = 500
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def getPendingBucketDispatchesForFarm():
	# For the farm-side receiving screen: dispatches targeting this farm that
	# aren't fully received yet, each with its still-outstanding buckets.
	try:
		farm = frappe.form_dict.get("farm")
		if not farm:
			frappe.response["message"] = {
				"status": "error",
				"message": _("Farm is required"),
				"dispatches": [],
			}
			return

		names = frappe.get_all(
			"Bucket Dispatch",
			filters={"target_farm": farm, "status": ["!=", "Fully Received"]},
			fields=["name"],
			order_by="dispatch_datetime desc",
			limit_page_length=0,
		)

		dispatches = []
		for row in names:
			doc = frappe.get_doc("Bucket Dispatch", row.name)
			dispatches.append(
				{
					"name": doc.name,
					"target_farm": doc.target_farm,
					"vehicle": doc.vehicle,
					"dispatch_datetime": str(doc.dispatch_datetime or ""),
					"status": doc.status,
					"total_dispatched": doc.total_dispatched,
					"total_received": doc.total_received,
					"buckets": [
						{"bucket_id": b.bucket_id, "received": int(b.received or 0)} for b in doc.buckets
					],
				}
			)

		frappe.response["message"] = {"status": "success", "dispatches": dispatches}
	except Exception as e:
		frappe.log_error("getPendingBucketDispatchesForFarm failed", frappe.get_traceback())
		frappe.response["message"] = {"status": "error", "message": str(e), "dispatches": []}


@frappe.whitelist(methods=["POST"])
def receiveBucketDispatch():
	# A farm operator scans buckets in as they come off the truck. bucket_ids
	# not resolvable to any pending dispatch for this farm are reported back
	# as "unmatched" rather than silently ignored — that mismatch is exactly
	# the kind of thing the reconciliation dashboard needs surfaced early.
	try:
		payload = frappe.request.get_json() or frappe.form_dict
		farm = payload.get("farm")
		bucket_ids = payload.get("bucket_ids") or []
		dispatch_name = payload.get("dispatch_name")

		if isinstance(bucket_ids, str):
			bucket_ids = json.loads(bucket_ids) if bucket_ids else []

		if not farm:
			frappe.response["status"] = "error"
			frappe.response["http_status_code"] = 400
			frappe.response["message"] = {"status": "error", "message": _("Farm is required")}
			return
		if not bucket_ids:
			frappe.response["status"] = "error"
			frappe.response["http_status_code"] = 400
			frappe.response["message"] = {"status": "error", "message": _("Scan at least one bucket")}
			return

		filters = {"target_farm": farm, "status": ["!=", "Fully Received"]}
		if dispatch_name:
			filters = {"name": dispatch_name}

		open_names = frappe.get_all(
			"Bucket Dispatch", filters=filters, fields=["name"], order_by="dispatch_datetime asc"
		)

		remaining = set(str(b).strip() for b in bucket_ids if str(b).strip())
		received_now = []
		now = frappe.utils.now()

		for row in open_names:
			if not remaining:
				break
			doc = frappe.get_doc("Bucket Dispatch", row.name)
			changed = False
			for b in doc.buckets:
				if b.bucket_id in remaining and not b.received:
					b.received = 1
					b.received_time = now
					b.received_by = frappe.session.user
					remaining.discard(b.bucket_id)
					received_now.append({"bucket_id": b.bucket_id, "dispatch": doc.name})
					changed = True
			if changed:
				doc.save(ignore_permissions=True)

		frappe.db.commit()

		frappe.response["message"] = {
			"status": "success",
			"message": _("{0} bucket(s) received").format(len(received_now)),
			"received": received_now,
			"unmatched": sorted(remaining),
		}
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error("receiveBucketDispatch failed", frappe.get_traceback())
		frappe.response["status"] = "error"
		frappe.response["http_status_code"] = 500
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def getBucketReconciliation():
	# Dashboard feed: per farm, for one day — dispatched (empty buckets sent
	# out), harvested (distinct buckets used on that farm's submitted
	# Harvesting Stock Entries), received (buckets scanned back in at the
	# farm). All three are independent counts; the gaps between them are the
	# point of the report, not an error condition.
	try:
		date = frappe.form_dict.get("date") or frappe.utils.today()
		farm = frappe.form_dict.get("farm")

		farms = [farm] if farm else [f.name for f in frappe.get_all("Farm", fields=["name"])]
		if not farms:
			frappe.response["message"] = {"status": "success", "date": str(date), "farms": []}
			return

		farm_ph = ", ".join(["%s"] * len(farms))

		# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
		dispatched_rows = frappe.db.sql(
			f"""
            SELECT bd.target_farm AS farm, COUNT(bdi.name) AS cnt
            FROM `tabBucket Dispatch` bd
            INNER JOIN `tabBucket Dispatch Item` bdi ON bdi.parent = bd.name
            WHERE bd.target_farm IN ({farm_ph}) AND DATE(bd.dispatch_datetime) = %s
            GROUP BY bd.target_farm
        """,
			farms + [date],
			as_dict=True,
		)
		dispatched_map = {r.farm: r.cnt for r in dispatched_rows}

		# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
		received_rows = frappe.db.sql(
			f"""
            SELECT bd.target_farm AS farm, COUNT(bdi.name) AS cnt
            FROM `tabBucket Dispatch` bd
            INNER JOIN `tabBucket Dispatch Item` bdi ON bdi.parent = bd.name
            WHERE bd.target_farm IN ({farm_ph}) AND bdi.received = 1
              AND DATE(bdi.received_time) = %s
            GROUP BY bd.target_farm
        """,
			farms + [date],
			as_dict=True,
		)
		received_map = {r.farm: r.cnt for r in received_rows}

		# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
		harvested_rows = frappe.db.sql(
			f"""
            SELECT farm, COUNT(DISTINCT custom_bucket_id) AS cnt
            FROM `tabStock Entry`
            WHERE stock_entry_type = 'Harvesting' AND docstatus = 1
              AND farm IN ({farm_ph}) AND posting_date = %s
              AND COALESCE(custom_bucket_id, '') != ''
            GROUP BY farm
        """,
			farms + [date],
			as_dict=True,
		)
		harvested_map = {r.farm: r.cnt for r in harvested_rows}

		out = []
		for f in sorted(farms):
			dispatched = dispatched_map.get(f, 0)
			harvested = harvested_map.get(f, 0)
			received = received_map.get(f, 0)
			if not (dispatched or harvested or received):
				continue
			out.append(
				{
					"farm": f,
					"dispatched": dispatched,
					"harvested": harvested,
					"received": received,
					"balance_dispatched_vs_received": dispatched - received,
					"balance_dispatched_vs_harvested": dispatched - harvested,
				}
			)

		frappe.response["message"] = {"status": "success", "date": str(date), "farms": out}
	except Exception as e:
		frappe.log_error("getBucketReconciliation failed", frappe.get_traceback())
		frappe.response["message"] = {"status": "error", "message": str(e), "farms": []}


def _dashboard_sales_farms():
	"""The sales farms (Sales Shelf farms of Production Settings > Shelf Locations), in the table's order."""
	ps = frappe.get_cached_doc("Production Settings")
	return [r.farm for r in ps.get("shelf_locations") or [] if r.enabled and cint(r.sales_shelf) and r.farm]


def _full_boxes_packed(opl_name, fpl_names):
	"""Boxes of a pick list packed to 100%: every (variety, stems) its Packing Guide puts in the box is packed.
	A box started, or closed short, does not count."""
	need = defaultdict(float)
	for r in frappe.db.sql(
		"""SELECT box_number, variety, SUM(stems) AS stems FROM `tabPacking Guide`
		WHERE parenttype = 'Order Pick List' AND parent = %s GROUP BY box_number, variety""",
		opl_name,
		as_dict=True,
	):
		need[(cint(r.box_number) or 1, r.variety)] += flt(r.stems)
	if not need:
		return 0
	have = defaultdict(float)
	for r in frappe.db.sql(
		"""SELECT box_id, item_code, SUM(stock_qty) AS stems FROM `tabFarm Packlist Item`
		WHERE parent IN %(f)s GROUP BY box_id, item_code""",
		{"f": tuple(fpl_names)},
		as_dict=True,
	):
		have[(cint(r.box_id) or 1, r.item_code)] += flt(r.stems)
	boxes = {b for b, _v in need}
	return sum(
		1 for b in boxes if all(have.get(k, 0) >= stems - 0.001 for k, stems in need.items() if k[0] == b)
	)


#: An order line at one of these stages is packed: an order is done when all its lines are.
_PACKED_STAGES = {
	"packed",
	"staging",
	"staged",
	"precooling",
	"precooled",
	"loading",
	"loaded",
	"dispatching",
	"dispatched",
	"invoiced",
}


def _workflow_totals(delivery_date, site):
	"""The home tab's totals as Orders & Workflow counts them for the delivery date and site ("": every
	site): ordered boxes and stems, complete boxes of those planned, stems packed, orders and orders packed.
	{} when that cannot be read (the tab then keeps its own figures)."""
	from upande_packhouse.api.v2 import orders_workflow

	try:
		m = orders_workflow.get_orders_workflow(
			from_date=delivery_date, to_date=delivery_date, region=site or None, view="team"
		)
	except Exception:
		frappe.log_error("getPackhouseDashboardData: Orders & Workflow totals", frappe.get_traceback())
		return {}
	if not m or m.get("success") is False:
		return {}
	k = m.get("kpis") or {}
	stages = {}
	for sec in m.get("sections") or []:
		for row in sec.get("rows") or []:
			if row.get("sales_order"):
				stages.setdefault(row["sales_order"], set()).add(row.get("stage") or "")
	return {
		"boxes_required": int(k.get("boxes") or 0),
		"boxes_planned": int(k.get("planned_boxes") or 0),
		"boxes_packed": int(k.get("complete_boxes") or 0),
		"stems_expected": int(k.get("ordered_stems") or 0),
		"stems_packed": int(k.get("packed_stems") or 0),
		"orders_total": int(k.get("orders") or 0),
		"orders_done": sum(1 for st in stages.values() if st and st <= _PACKED_STAGES),
	}


@frappe.whitelist()
def getPackhouseDashboardData():
	"""Packhouse home-tab dashboard: boxes REQUIRED vs boxes PACKED for one
	delivery date (defaults to tomorrow -- the same day packing.tsx defaults
	to, since packing always works a day ahead of dispatch), the same
	"expected vs actual" reconciliation shape upande-production's own
	dashboard uses for harvested-vs-received. Reuses real_box_count_for_opl
	(the fixed, group-aware box count) for "required", and the same
	COUNT(DISTINCT box_id) Farm Packlist Item query get_opl_stats uses (see
	fetchLoadingData) for "packed".

	Team and packer performance ride on fields nothing else in the app reads:
	Order Pick List.team is a plain free-text field (Team A / Team B, not a
	Link) already set at pick time, and Farm Packlist Item has no explicit
	packer column at all -- but every row still carries the framework's own
	"owner" (who actually saved it), which live data confirms is the real
	packer's session user for every row (each FPL's rows were all created by
	the one account that scanned them). Both are aggregated here rather than
	added as new fields, since the data already exists.
	"""
	try:
		delivery_date = frappe.form_dict.get("date") or frappe.utils.add_days(frappe.utils.today(), 1)
		today = frappe.utils.today()

		sales_orders = frappe.get_all(
			"Sales Order",
			filters={"delivery_date": delivery_date, "docstatus": 1},
			fields=["name", "customer", "custom_order_name", "custom_delivery_point", "farm"],
		)
		# The farm picked on the home screen: a sales farm's own orders, or every farm (""). Without one, the
		# station's: its sales farm's orders, else its location's.
		sales_farm_list = _dashboard_sales_farms()
		picked = frappe.form_dict.get("farm")
		if picked is not None:
			picked = str(picked).strip()
			if picked and picked not in sales_farm_list:
				picked = None
		if picked is None:
			location = _list_location()
			if location:
				farms = location_farms(location)
				sales_orders = [so for so in sales_orders if (so.farm or "") in farms]
			picked = _station_sales_farm() or ""
		if picked:
			from upande_packhouse.api.transfer_control import order_hubs

			hubs = order_hubs([so.name for so in sales_orders])
			sales_orders = [so for so in sales_orders if hubs.get(so.name) == picked]

		orders_out = []
		total_required = 0
		total_packed = 0
		total_stems_packed = 0
		total_stems_expected = 0
		variety_stems = {}
		farms_seen = set()
		teams = {}
		packers = {}

		def _team_bucket(label):
			return teams.setdefault(
				label,
				{
					"boxes_required": 0,
					"boxes_packed": 0,
					"stems_expected": 0,
					"stems_packed": 0,
					"orders_total": 0,
					"orders_done": 0,
				},
			)

		for so in sales_orders:
			opl_rows = frappe.get_all(
				"Order Pick List",
				filters={"sales_order": so.name, "docstatus": 1},
				fields=["name", "team", "custom_total_stems"],
			)

			# Each OPL carries its OWN team, so team stats are accumulated per
			# OPL below -- crediting a whole Sales Order's totals to every
			# team touching any of its OPLs would double-count boxes/stems
			# whenever a single order is split across two teams.
			required = 0
			stems_expected = 0
			packed_boxes = 0
			stems_packed = 0
			team_labels = set()

			for o in opl_rows:
				opl_required = real_box_count_for_opl(o.name)
				try:
					opl_stems_expected = int(float(o.custom_total_stems or 0))
				except (TypeError, ValueError):
					opl_stems_expected = 0

				opl_packed_boxes = 0
				opl_stems_packed = 0
				fpl_names = frappe.get_all(
					"Farm Pack List", filters={"order_pick_list": o.name}, pluck="name"
				)
				if fpl_names:
					# fully packed boxes only: every variety its Packing Guide puts in the box is in
					opl_packed_boxes = _full_boxes_packed(o.name, fpl_names)

					item_rows = frappe.get_all(
						"Farm Packlist Item",
						filters={"parent": ["in", fpl_names]},
						fields=["item_code", "stock_qty", "owner"],
					)
					for r in item_rows:
						qty = r.stock_qty or 0
						opl_stems_packed += qty
						if r.item_code:
							variety_stems[r.item_code] = variety_stems.get(r.item_code, 0) + qty
						if r.owner and qty:
							p = packers.setdefault(r.owner, {"stems": 0, "bunches": 0})
							p["stems"] += qty
							p["bunches"] += 1

				required += opl_required
				stems_expected += opl_stems_expected
				packed_boxes += opl_packed_boxes
				stems_packed += opl_stems_packed

				label = (o.team or "").strip() or "Unassigned"
				team_labels.add(label)
				bucket = _team_bucket(label)
				bucket["boxes_required"] += opl_required
				bucket["boxes_packed"] += opl_packed_boxes
				bucket["stems_expected"] += opl_stems_expected
				bucket["stems_packed"] += opl_stems_packed

			total_required += required
			total_packed += packed_boxes
			total_stems_packed += stems_packed
			total_stems_expected += stems_expected
			if so.farm:
				farms_seen.add(so.farm)

			order_done = required > 0 and packed_boxes >= required

			# orders_total/orders_done are a distinct, order-level metric --
			# an order counts toward every team whose OPL it included, unlike
			# the per-OPL box/stem sums above which always foot to the total.
			for label in sorted(team_labels):
				bucket = _team_bucket(label)
				bucket["orders_total"] += 1
				if order_done:
					bucket["orders_done"] += 1

			orders_out.append(
				{
					"sales_order": so.name,
					"order_name": so.custom_order_name or so.name,
					"customer": so.customer or "",
					"delivery_point": so.custom_delivery_point or "",
					"farm": so.farm or "",
					"team": ", ".join(sorted(team_labels)),
					"boxes_required": required,
					"boxes_packed": packed_boxes,
				}
			)

		orders_out.sort(key=lambda o: (o["delivery_point"], o["order_name"]))
		orders_done = sum(
			1 for o in orders_out if o["boxes_required"] > 0 and o["boxes_packed"] >= o["boxes_required"]
		)

		# Packing issues logged TODAY -- the reject-tile analogue on the
		# production dashboard. Bypass logs are their own doctype (one per
		# report); under-pack reasons are stamped onto Farm Packlist Item
		# rows, so count distinct (OPL, box) pairs closed today instead of
		# raw rows (one box can carry several item rows).
		bypass_count = frappe.db.count("Packing Bypass Log", filters={"creation": [">=", today]})
		underpack_row = frappe.db.sql(
			"""
			SELECT COUNT(DISTINCT fpl.order_pick_list, fpi.box_id) AS n
			FROM `tabFarm Packlist Item` fpi
			JOIN `tabFarm Pack List` fpl ON fpl.name = fpi.parent
			WHERE fpi.under_pack_reason IS NOT NULL AND fpi.under_pack_reason != ''
			  AND fpl.creation >= %(today)s
			""",
			{"today": today},
			as_dict=True,
		)
		underpack_count = int(underpack_row[0].n or 0) if underpack_row else 0
		# Share of REQUIRED boxes that ended up under-packed, not a share of
		# orders -- matches the box-level granularity underpack_count itself
		# already counts at.
		underpack_percentage = round((underpack_count / total_required) * 100, 1) if total_required else 0.0

		top_varieties = sorted(variety_stems.items(), key=lambda kv: kv[1], reverse=True)[:8]

		# Resolve packer identities via User.full_name (falls back to the
		# raw account name for service/API users with none set).
		packer_names = {}
		if packers:
			user_rows = frappe.get_all(
				"User", filters={"name": ["in", list(packers.keys())]}, fields=["name", "full_name"]
			)
			for u in user_rows:
				packer_names[u.name] = u.full_name or u.name

		packer_list = [
			{"user": user, "name": packer_names.get(user, user), "stems": v["stems"], "bunches": v["bunches"]}
			for user, v in packers.items()
		]
		packer_list.sort(key=lambda p: p["stems"], reverse=True)
		top_packers = packer_list[:5]
		bottom_packers = sorted(packer_list, key=lambda p: p["stems"])[:5] if len(packer_list) > 5 else []

		team_list = [
			{
				"team": label,
				"boxes_required": t["boxes_required"],
				"boxes_packed": t["boxes_packed"],
				"stems_expected": t["stems_expected"],
				"stems_packed": t["stems_packed"],
				"orders_total": t["orders_total"],
				"orders_done": t["orders_done"],
			}
			for label, t in teams.items()
		]
		team_list.sort(key=lambda t: t["stems_packed"], reverse=True)

		kpi = {
			"boxes_required": total_required,
			"boxes_planned": total_required,
			"boxes_packed": total_packed,
			"stems_expected": total_stems_expected,
			"stems_packed": total_stems_packed,
			"orders_total": len(orders_out),
			"orders_done": orders_done,
		}
		# the totals are Orders & Workflow's for the same day and site, so the app and the page show the same
		kpi.update(_workflow_totals(delivery_date, picked))
		frappe.response["message"] = {
			"delivery_date": str(delivery_date),
			# the home screen's farm picker: every sales farm, and All farms ("")
			"farm": picked,
			"sales_farms": sales_farm_list,
			"all_farms": True,
			"kpi": {
				**kpi,
				"bypass_issues": bypass_count,
				"underpack_issues": underpack_count,
				"underpack_percentage": underpack_percentage,
				"farms": len(farms_seen),
			},
			"orders": orders_out,
			"top_varieties": [{"item_code": k, "stems": v} for k, v in top_varieties],
			"teams": team_list,
			"top_packers": top_packers,
			"bottom_packers": bottom_packers,
		}
	except Exception as e:
		frappe.log_error("getPackhouseDashboardData error: " + str(e))
		frappe.response["message"] = {"error": str(e)}


def _box_label_print_formats():
	"""(enabled Print Format names for Box Label, the default one to preselect).

	The default is the doctype's own `default_print_format` (what the desk
	prints with) when it is still an enabled format; otherwise the format
	literally named "Box Label" (the one this endpoint always used), otherwise
	the first enabled one. None when no format exists at all."""
	formats = frappe.get_all(
		"Print Format",
		filters={"doc_type": "Box Label", "disabled": 0},
		pluck="name",
		order_by="name asc",
	)
	default = frappe.get_meta("Box Label").default_print_format
	if default not in formats:
		default = "Box Label" if "Box Label" in formats else (formats[0] if formats else None)
	return formats, default


@frappe.whitelist()
def listBoxLabelOrders():
	"""Orders that have at least one Box Label, for a Sales Order DELIVERY date
	(?date=YYYY-MM-DD, default today) -- the box-labels screen's order list.

	Deliberately not narrowed to a station: labels are printed for the whole
	delivery, not just the stock at the packer's own farm. `printed` is the
	Box Label's own flag (set when its label has been printed), so
	printed < boxes means labels still to print."""
	requested_date = frappe.form_dict.get("date")
	delivery_date = requested_date if requested_date else frappe.utils.today()
	rows = frappe.db.sql(
		"""
		SELECT bl.order_pick_list AS opl_name, opl.order_name AS order_name,
		       opl.customer AS customer, opl.sales_order AS sales_order,
		       COUNT(*) AS boxes, SUM(IFNULL(bl.printed, 0)) AS printed
		FROM `tabBox Label` bl
		INNER JOIN `tabOrder Pick List` opl ON opl.name = bl.order_pick_list
		INNER JOIN `tabSales Order` so ON so.name = opl.sales_order
		WHERE so.delivery_date = %s AND opl.docstatus < 2
		GROUP BY bl.order_pick_list, opl.order_name, opl.customer, opl.sales_order
		ORDER BY opl.customer, bl.order_pick_list
		LIMIT 500
		""",
		(delivery_date,),
		as_dict=True,
	)
	frappe.response["message"] = {
		"date": str(delivery_date),
		"orders": [
			{
				"opl_name": r.opl_name,
				"order_name": r.order_name or r.sales_order or r.opl_name,
				"customer": r.customer or "",
				"boxes": int(r.boxes or 0),
				"printed": int(r.printed or 0),
			}
			for r in rows
		],
	}


@frappe.whitelist()
def getBoxLabelPrintFormats():
	"""Print formats the packing screen offers for box labels, plus the
	default to preselect."""
	formats, default = _box_label_print_formats()
	frappe.response["message"] = {"formats": formats, "default": default}


@frappe.whitelist()
def generateBoxLabelsPdf():
	"""Consolidates every Box Label on one Order Pick List into a single PDF,
	via the real "Box Label" Print Format (Jinja + wkhtmltopdf) -- not a
	custom-drawn layout, so it always matches whatever that print format
	currently renders on the desk. One box label = one page, in box_number
	order; frappe.get_print's own `output` param appends each box's pages
	into the same PdfWriter instead of building N separate PDFs.

	Page size comes from the Print Format itself, not the caller.

	print_format is optional -- one of getBoxLabelPrintFormats' names; omitted
	(or no longer enabled) falls back to that endpoint's default. preview=1
	renders only the first box's label, so the operator can check the format
	and size before printing the whole order.
	"""
	from frappe.utils.pdf import get_file_data_from_writer
	from pypdf import PdfWriter

	data = frappe.request.get_json() or {}
	opl_name = data.get("order_pick_list") or data.get("opl")
	requested_format = data.get("print_format")
	preview = frappe.utils.cint(data.get("preview"))

	if not opl_name:
		frappe.throw(_("Order Pick List is required"))
	if not frappe.db.exists("Order Pick List", opl_name):
		frappe.throw(_("Order Pick List {0} not found").format(opl_name))

	box_names = frappe.get_all(
		"Box Label",
		filters={"order_pick_list": opl_name},
		pluck="name",
		order_by="box_number asc",
	)
	if not box_names:
		frappe.throw(_("No box labels found for {0}. Pack at least one box first.").format(opl_name))

	formats, default_format = _box_label_print_formats()
	if requested_format:
		if requested_format not in formats:
			frappe.throw(_("Print Format {0} is not available for Box Label").format(requested_format))
		print_format = requested_format
	else:
		print_format = default_format
	if not print_format:
		frappe.throw(_("No print format is set up for Box Label"))
	if preview:
		box_names = box_names[:1]

	writer = PdfWriter()
	try:
		for box_name in box_names:
			frappe.get_print(
				"Box Label",
				box_name,
				print_format,
				as_pdf=True,
				output=writer,
			)
		pdf_bytes = get_file_data_from_writer(writer)
	finally:
		writer.close()

	frappe.response["message"] = {
		"pdf_base64": base64.b64encode(pdf_bytes).decode(),
		"filename": f"{opl_name}-box-label-preview.pdf" if preview else f"{opl_name}-box-labels.pdf",
		"count": len(box_names),
		"print_format": print_format,
	}
