# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt

"""Order Analysis v2 (www/order-analysis-v2.html): per variety and stem length, for the delivery dates picked --
what is ordered, what is on the shelves, what Allocation Planning planned and what was allocated to pick lists, and
the supply it is sold from: what is harvested the day before delivery is sold on the delivery day.

Sources (the same numbers the other pages show, merged by variety and length)
    Demand, planned, allocated   Orders & Workflow's order lines (orders_workflow.get_orders_workflow): ordered
                                 stems, plan stems (Allocation Planning) and picked stems (on pick lists).
    On shelf (now)               The live stock rows (core/stock.bucket_rows), usable only: not past the variety's
                                 discard age (Production Settings), the farm's max allocation age, nor on a discard request.
    Today's production           Harvesting entries of the harvest day (delivery less the harvest lead, 1 day).
    Yesterday's production       Harvesting entries of the day before that.
    Opening / in / out / closing The harvest day in Stem Movement's shelf ledger, so opening + in - out = closing; stems
                                 past the discard age at 00:00 (opening) or the day's end / now (closing) are kept apart
                                 as aged.
    Forecast                     The Production forecast for the harvest day (the week's, shared over its days and split by
                                 each length's share, as allocation_playground.expected_detail).
A range of delivery days adds each day's figures up; opening stock is the first harvest day's.
"""

from collections import defaultdict
from datetime import timedelta
from typing import Any

import frappe

from upande_packhouse import allocation_plan as plans
from upande_packhouse.api.v2 import avails as avails_mod
from upande_packhouse.api.v2 import orders_workflow
from upande_packhouse.api.v2.core import received
from upande_packhouse.api.v2.core import region as region_core
from upande_packhouse.api.v2.core import rose as rose_mod

#: at most this many delivery days get production and forecast figures (a longer range still gets demand and stock)
SUPPLY_DAYS = 7


KINDS = ("export", "seafreight", "qualityb")


def _kinds(order_kind):
	"""The kinds of order asked for, comma-separated: export (every order that is neither of the others),
	seafreight, qualityb (webstore, Shopping Cart); "all" is the three. None asked is export."""
	if str(order_kind or "").strip() == "all":
		return list(KINDS)
	asked = {k.strip() for k in str(order_kind or "").split(",")}
	return [k for k in KINDS if k in asked] or ["export"]


def _kind_cond(kinds, alias=""):
	"""SQL matching a Sales Order of any of `kinds` (a fixed fragment, nothing from the request)."""
	a = alias + "." if alias else ""
	sea = (
		f"IFNULL({a}custom_mode_of_transport, '') = 'Sea Freight'"
		if frappe.db.has_column("Sales Order", "custom_mode_of_transport")
		else "0"
	)
	one = {
		"qualityb": f"IFNULL({a}order_type, '') = 'Shopping Cart'",
		"seafreight": f"IFNULL({a}order_type, '') != 'Shopping Cart' AND {sea}",
		"export": f"IFNULL({a}order_type, '') != 'Shopping Cart' AND NOT ({sea})",
	}
	return "(" + " OR ".join(f"({one[k]})" for k in kinds) + ")"


def _orders_of_kind(kinds, from_date, to_date):
	"""The submitted Sales Orders delivering in the range that are of any of `kinds`."""
	cond = _kind_cond(kinds)
	# the f-string hole is a fixed SQL fragment; values are bound
	return set(
		frappe.db.sql_list(  # nosemgrep
			f"""SELECT name FROM `tabSales Order`
			    WHERE docstatus = 1 AND delivery_date BETWEEN %s AND %s AND {cond}""",
			(from_date, to_date),
		)
	)


@frappe.whitelist()
def get_order_analysis(
	from_date: Any = None,
	to_date: Any = None,
	region: Any = None,
	farm: Any = None,
	crop: Any = None,
	order_kind: Any = None,
):
	"""Rows per (variety, length) with demand, planned, allocated and on-shelf stems, plus totals, for the kinds of
	order in `order_kind` (comma-separated): export (default), sea freight, Quality B, or "all"."""
	from_date = from_date or frappe.utils.today()
	to_date = to_date or from_date
	if from_date > to_date:
		from_date, to_date = to_date, from_date
	kinds = _kinds(order_kind)
	in_kind = _orders_of_kind(kinds, from_date, to_date)

	cells = {}

	def cell(variety, length):
		key = (variety or "", length or "")
		if key not in cells:
			cells[key] = {
				"variety": key[0],
				"length": key[1],
				"demand": 0.0,
				"confirmed": 0.0,
				"planned": 0.0,
				"allocated": 0.0,
				"on_shelf": 0.0,
				"on_shelf_aged": 0.0,
				"free": 0.0,
				"buckets": 0,
				"oldest_days": 0,
				"prod_yesterday": 0.0,
				"prod_today": 0.0,
				"opening": 0.0,
				"forecast": 0.0,
				"orders": set(),
				"lines": 0,
			}
		return cells[key]

	order_lines = []
	per_line = {}  # soi -> its cell and its confirmed / planned / ordered / allocated stems, summed over its rows
	opls = {}  # pick list -> its figures (the By OPL view); "" = order lines on no pick list yet
	ow = orders_workflow.get_orders_workflow(from_date=from_date, to_date=to_date, region=region, farm=farm)
	for section in ow.get("sections") or []:
		for r in section.get("rows") or []:
			if not r.get("soi") or r.get("sales_order") not in in_kind:
				continue
			c = cell(r.get("variety"), r.get("length"))
			# an order line split over several pick lists repeats its ordered stems: counted on its primary row
			if r.get("primary") is not False:
				c["demand"] += frappe.utils.flt(r.get("ordered_stems"))
				# confirmed in Allocation Planning: a line's own figure, counted once like its demand
				c["confirmed"] += frappe.utils.flt(r.get("confirmed_stems"))
				c["lines"] += 1
				if r.get("sales_order"):
					c["orders"].add(r["sales_order"])
				order_lines.append(
					{
						"variety": r.get("variety") or "",
						"length": r.get("length") or "",
						"sales_order": r.get("sales_order"),
						"order": r.get("order_name") or r.get("sales_order"),
						"customer": r.get("customer_name") or r.get("customer"),
						"delivery_date": str(r.get("delivery_date") or ""),
						"stems": frappe.utils.flt(r.get("ordered_stems")),
						"confirmed": frappe.utils.flt(r.get("confirmed_stems")),
						"team": r.get("team") or "",
						"mix": r.get("mix_name") or "",
					}
				)
			# allocated: the line's Bucket Allocations not cancelled (core/pipeline's allocated, as Orders & Workflow
			# shows it; a bucket marked not found has its allocation cancelled), on its first pick list row only
			picked = frappe.utils.flt(r.get("allocated_stems"))
			c["planned"] += frappe.utils.flt(r.get("plan_stems"))
			c["allocated"] += picked
			ln = per_line.setdefault(
				r["soi"], {"cell": c, "confirmed": 0.0, "planned": 0.0, "ordered": 0.0, "allocated": 0.0}
			)
			if r.get("primary") is not False:
				ln["confirmed"] += frappe.utils.flt(r.get("confirmed_stems"))
				ln["ordered"] += frappe.utils.flt(r.get("ordered_stems"))
			ln["planned"] += frappe.utils.flt(r.get("plan_stems"))
			ln["allocated"] += picked
			o = opls.setdefault(
				r.get("opl") or "",
				{
					"opl": r.get("opl") or "",
					"team": r.get("team") or "",
					"order": r.get("order_name") or r.get("sales_order") or "",
					"customer": r.get("customer_name") or r.get("customer") or "",
					"delivery_date": str(r.get("delivery_date") or ""),
					"stage": r.get("stage_label") or "",
					"varieties": set(),
					"orders": set(),
					"demand": 0.0,
					"planned": 0.0,
					"allocated": 0.0,
					"issued": 0.0,
					"packed": 0.0,
				},
			)
			o["varieties"].add(r.get("variety") or "")
			if r.get("sales_order"):
				o["orders"].add(r["sales_order"])
			# ordered stems once per order line, on its primary row, as the demand above
			if r.get("primary") is not False:
				o["demand"] += frappe.utils.flt(r.get("ordered_stems"))
			o["planned"] += frappe.utils.flt(r.get("plan_stems"))
			o["allocated"] += picked
			o["issued"] += frappe.utils.flt(r.get("issued_stems"))
			o["packed"] += frappe.utils.flt(r.get("packed_stems"))

	# on the shelves now, usable: not past its discard age (the variety's, its item group's or Production Settings'),
	# nor the farm's max allocation age, nor held on a discard request -- the stock rows' own rule (core/stock.py)
	from upande_packhouse.api.v2.core import stock

	scope = region_core.farms_for(region=region, farm=farm)
	ordered = sorted({k[0] for k, c in cells.items() if c["demand"] or c["planned"] or c["allocated"]})
	# non-moving: usable stock of the varieties nobody ordered for these dates, per variety and length
	non_moving = {}
	# the same per shelf farm and age, for the Non-moving drill-down's own filters; an ordered variety's free
	# buckets wait there until its surplus is known
	non_moving_farms = {}
	cell_free = defaultdict(list)

	def non_moving_at(variety, length, farm, age, stems):
		key = (variety, length, farm or "", int(age or 0))
		n = non_moving_farms.setdefault(
			key,
			{
				"variety": variety,
				"length": length,
				"farm": farm or "",
				"age": int(age or 0),
				"stems": 0.0,
				"buckets": 0,
				"oldest_days": 0,
			},
		)
		n["stems"] += stems
		n["buckets"] += 1
		n["oldest_days"] = max(n["oldest_days"], int(age or 0))

	# on the shelves: every stem in scope, ordered or not, per variety and length, by what it can be: sellable
	# (non-moving is part of it), past its discard age, held on a discard request, or past the farm's allocation age
	shelf = {}
	shelf_farms = {}

	def on_shelf(variety, length, stems, state="sellable", free=0.0, age_days=0, farm=""):
		# the same, per shelf farm (the cold store) and age in days, for the On shelf drill-down's own filters
		for key, extra in (
			((variety, length), {}),
			(
				(variety, length, farm or "", int(age_days or 0)),
				{"farm": farm or "", "age": int(age_days or 0)},
			),
		):
			_shelf_add(
				shelf if not extra else shelf_farms, key, extra, variety, length, stems, state, free, age_days
			)

	def _shelf_add(into, key, extra, variety, length, stems, state, free, age_days):
		s = into.setdefault(
			key,
			{
				**extra,
				"variety": variety,
				"length": length,
				"stems": 0.0,
				"sellable": 0.0,
				"free": 0.0,
				"past_discard": 0.0,
				"discard_request": 0.0,
				"past_allocation_age": 0.0,
				"buckets": 0,
				"oldest_days": 0,
				# the buckets of each state, for its own drill-down
				"sellable_buckets": 0,
				"past_discard_buckets": 0,
				"discard_request_buckets": 0,
				"past_allocation_age_buckets": 0,
			},
		)
		s["stems"] += stems
		s[state] += stems
		s[state + "_buckets"] += 1
		if state == "sellable":
			s["free"] += free
		s["buckets"] += 1
		s["oldest_days"] = max(s["oldest_days"], int(age_days or 0))

	ordered_set = set(ordered)
	only_qb = kinds == ["qualityb"]
	if "qualityb" in kinds:
		# Quality B is sold from the Quality B shelf stock (Grade B and aged buckets), by variety: what the
		# webstore offers; its lines carry no stem length
		from upande_packhouse import quality_b

		qb_farms = set(quality_b.quality_b_stock_farms())
		if scope is None or qb_farms & set(scope):
			stock_now = quality_b.shelf_stock()
			# with other kinds the shelves below hold these stems already
			for variety, stems in stock_now.items() if only_qb else ():
				if frappe.utils.flt(stems) > 0:
					on_shelf(variety, "", frappe.utils.flt(stems), free=frappe.utils.flt(stems))
			for (variety, length), c in cells.items():
				if length == "":
					c["on_shelf"] += frappe.utils.flt(stock_now.get(variety))
					c["free"] += frappe.utils.flt(stock_now.get(variety))
	if not only_qb and scope != []:
		from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

		rows_now = stock.bucket_rows(farms=scope)
		# each variety's own discard age (its item group's, else Production Settings')
		discard_age = sa.variety_discard_ages(
			{r.variety for r in rows_now}, sa._get_production_config()["discard_age"]
		)
		for r in rows_now:
			stems = frappe.utils.flt(r.stems)
			length = avails_mod._len(r.stem_length)
			usable = not (r.too_old or r.in_discard_request)
			if stems > 0:
				d = discard_age.get(r.variety) or 0
				state = (
					"past_discard"
					if d and int(r.age_days or 0) >= d
					else "discard_request"
					if r.in_discard_request
					else "past_allocation_age"
					if r.too_old
					else "sellable"
				)
				on_shelf(r.variety, length, stems, state, frappe.utils.flt(r.free), r.age_days, r.shelf_farm)
			if r.variety in ordered_set:
				c = cell(r.variety, length)
				c["on_shelf" if usable else "on_shelf_aged"] += stems
				if usable:
					c["free"] += frappe.utils.flt(r.free)
					if frappe.utils.flt(r.free) > 0:
						c["buckets"] += 1
						c["oldest_days"] = max(c["oldest_days"], int(r.age_days or 0))
						cell_free[(r.variety, length)].append(
							(int(r.age_days or 0), r.shelf_farm, frappe.utils.flt(r.free))
						)
			elif usable and frappe.utils.flt(r.free) > 0:
				# its free stems only: stems allocated to another day's orders are moving
				n = non_moving.setdefault(
					(r.variety, length),
					{"variety": r.variety, "length": length, "stems": 0.0, "buckets": 0, "oldest_days": 0},
				)
				n["stems"] += frappe.utils.flt(r.free)
				n["buckets"] += 1
				n["oldest_days"] = max(n["oldest_days"], int(r.age_days or 0))
				non_moving_at(r.variety, length, r.shelf_farm, r.age_days, frappe.utils.flt(r.free))

	# what each order line still has to get, line by line: one order's allocation never covers another's
	for c in cells.values():
		c["to_allocate"] = c["still_needed"] = c["off_plan"] = 0.0
	for ln in per_line.values():
		ln["cell"]["to_allocate"] += max(0.0, ln["planned"] - ln["allocated"])
		ln["cell"]["off_plan"] += max(0.0, ln["allocated"] - ln["planned"])
		ln["cell"]["still_needed"] += max(0.0, ln["ordered"] - ln["allocated"])

	# non-moving also: an ordered variety's free usable stems past what its orders still need (ordered less
	# allocated), at each length -- a length nobody ordered is all past it
	if not only_qb:
		for c in cells.values():
			over = c["free"] - c["still_needed"]
			if over > 0.5:
				n = non_moving.setdefault(
					(c["variety"], c["length"]),
					{
						"variety": c["variety"],
						"length": c["length"],
						"stems": 0.0,
						"buckets": 0,
						"oldest_days": 0,
					},
				)
				n["stems"] += over
				n["buckets"] += c["buckets"]
				n["oldest_days"] = max(n["oldest_days"], c["oldest_days"])
				# where the surplus sits: the orders take the oldest stems first (FIFO), so it is the freshest
				left = over
				for age, farm, free in sorted(cell_free[(c["variety"], c["length"])], key=lambda x: x[0]):
					if left <= 0.5:
						break
					take = min(free, left)
					non_moving_at(c["variety"], c["length"], farm, age, take)
					left -= take

	# crop (comma-separated standard, spray, fillers; none is every crop): each variety keeps to its Item Group
	crops = _crops(crop)
	if crops:
		crop_of = rose_mod.item_crops(
			{k[0] for k in cells} | {k[0] for k in non_moving} | {k[0] for k in shelf}
		)
		in_crop = lambda v: crop_of.get(v, "fillers") in crops  # noqa: E731
		cells = {k: c for k, c in cells.items() if in_crop(k[0])}
		non_moving = {k: c for k, c in non_moving.items() if in_crop(k[0])}
		shelf = {k: c for k, c in shelf.items() if in_crop(k[0])}
		shelf_farms = {k: c for k, c in shelf_farms.items() if in_crop(c["variety"])}
		non_moving_farms = {k: c for k, c in non_moving_farms.items() if in_crop(c["variety"])}
		order_lines = [line for line in order_lines if in_crop(line.get("variety"))]
		ordered_set = {v for v in ordered_set if in_crop(v)}

	rows = []
	for c in cells.values():
		if not (c["demand"] or c["planned"] or c["allocated"]):
			continue  # stock nobody ordered: Avails shows it
		c["order_ids"] = sorted(c["orders"])  # the Variety view counts an order on several lengths once
		c["orders"] = len(c["orders"])
		# to allocate: what Allocation Planning planned for each line and is not on a pick list yet
		c["to_allocate_base"] = c["planned"]
		c["short"] = c["to_allocate"]
		# short: what the orders still need (ordered less what is already allocated to them) past the free usable
		# stems on the shelves -- stems allocated or issued are the orders' already, never short
		c["shelf_short"] = max(0.0, c["still_needed"] - c["free"])
		rows.append(c)
	rows.sort(key=lambda c: (c["variety"].lower(), _length_key(c["length"])))

	totals = {
		k: sum(c[k] for c in rows)
		for k in (
			"demand",
			"confirmed",
			"planned",
			"allocated",
			"on_shelf",
			"short",
			"shelf_short",
			"off_plan",
			"prod_yesterday",
			"prod_today",
			"opening",
			"forecast",
		)
	}
	totals["varieties"] = len({c["variety"] for c in rows})
	totals["lines"] = sum(c["lines"] for c in rows)
	return {
		"success": True,
		"from_date": str(from_date),
		"to_date": str(to_date),
		"rows": rows,
		"totals": totals,
		"order_lines": order_lines,
		"non_moving": sorted(
			non_moving.values(), key=lambda n: (-n["stems"], n["variety"], _length_key(n["length"]))
		),
		"shelf": sorted(shelf.values(), key=lambda n: (-n["stems"], n["variety"], _length_key(n["length"]))),
		"shelf_farms": list(shelf_farms.values()),
		"non_moving_farms": list(non_moving_farms.values()),
		**_age_bands({c["variety"] for c in (*shelf_farms.values(), *non_moving_farms.values())}),
		"discarded": _discarded_today(scope),
		"opls": [
			{**o, "varieties": len(o["varieties"]), "orders": len(o["orders"])}
			for o in sorted(
				opls.values(), key=lambda o: (not o["opl"], o["delivery_date"], o["team"], o["opl"])
			)
		],
		"harvest_days": _harvest_days(from_date, to_date),
		# the orders counted: the stage tiles keep to them
		"orders": sorted(in_kind),
		"delivered": _delivered(
			{
				r.get("sales_order")
				for sec in ow.get("sections") or []
				for r in sec.get("rows") or []
				if r.get("sales_order") in in_kind
			}
		),
		"farms": sorted({f for fs in region_core.sites().values() for f in fs}),
		"colours": avails_mod._colours(sorted(ordered_set | {k[0] for k in non_moving}))
		if (ordered_set or non_moving)
		else {},
	}


def _age_bands(varieties):
	"""Each variety's discard age and Production Settings' Grade B discard age: the drill-downs' age filter
	splits the shelves into under the discard age, its Quality B days, and past both."""
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

	default = frappe.utils.flt(sa._get_production_config()["discard_age"]) or 6
	grade_b = frappe.db.sql(
		"SELECT value FROM tabSingles WHERE doctype = 'Production Settings' AND field = 'grade_b_discard_age'"
	)
	return {
		"discard_age": default,
		"grade_b_discard_age": frappe.utils.cint(grade_b[0][0]) if grade_b and grade_b[0][0] else 0,
		"discard_ages": sa.variety_discard_ages(varieties, default) if varieties else {},
	}


def _crops(crop):
	"""{'standard', 'spray', 'fillers'} picked, or None for every crop."""
	picked = {rose_mod.normalize_crop(v) for v in str(crop or "").split(",") if v.strip()} - {"all"}
	return picked or None


def _length_key(length):
	digits = "".join(ch for ch in str(length or "") if ch.isdigit())
	return int(digits) if digits else 0


def _harvest_days(from_date, to_date):
	"""[{delivery day, its harvest day ("today"), the day before ("yesterday")}] for the first SUPPLY_DAYS days."""
	first, last = frappe.utils.getdate(from_date), frappe.utils.getdate(to_date)
	out = []
	d = first
	while d <= last and len(out) < SUPPLY_DAYS:
		h = d - timedelta(days=plans.HARVEST_LEAD_DAYS)
		out.append({"delivery": str(d), "today": str(h), "yesterday": str(h - timedelta(days=1))})
		d += timedelta(days=1)
	return out


def _supply(cell, cells, from_date, to_date, region, farm):
	"""Production, opening stock and forecast of the varieties ordered, into their (variety, length) cells."""
	varieties = {k[0] for k, c in cells.items() if c["demand"] or c["planned"] or c["allocated"]}
	if not varieties:
		return
	farms = region_core.farms_for(region=region, farm=farm)
	if farms is None:
		farms = sorted({f for fs in region_core.sites().values() for f in fs})
	days = _harvest_days(from_date, to_date)

	for day in days:
		for key, when in (("prod_today", day["today"]), ("prod_yesterday", day["yesterday"])):
			for (variety, length), v in (received.harvested_day(when, farms, varieties) or {}).items():
				cell(variety, length)[key] += frappe.utils.flt(v.get("harvested"))

	if days and farms:
		day = frappe.utils.getdate(days[0]["today"])
		_opening_closing(cell, varieties, farms, day)
		if day >= frappe.utils.getdate(frappe.utils.today()):
			_live_closing(cell, cells, varieties, farms)

	# the Production forecast for each harvest day: the week's forecast for the farms in scope, shared over its seven
	# days and split by each length's share of the variety's lengths (allocation_playground.expected_detail's rule)

	from upande_packhouse.api.v2.allocation_playground import (
		_forecast_rows_for,
		_split_forecast,
		day_forecast_by_farm,
	)

	for day in days:
		year, week, _wd = frappe.utils.getdate(day["today"]).isocalendar()
		by_variety = _forecast_rows_for(varieties, year, week, tuple(farms))
		for variety, length in [k for k in list(cells) if k[0] in varieties]:
			rows = by_variety.get(variety) or []
			if not rows:
				continue
			total_by_farm = defaultdict(float)
			share_by_farm = defaultdict(lambda: [0.0, 0.0])
			_split_forecast(rows, length, total_by_farm, share_by_farm)
			day_fc = day_forecast_by_farm(varieties, day["today"], tuple(farms)).get(variety, {})
			cell(variety, length)["forecast"] += sum(
				day_fc.get(f, total / 7.0) * share_by_farm[f][0] / share_by_farm[f][1]
				for f, total in total_by_farm.items()
				if total > 0 and share_by_farm[f][1] > 0 and share_by_farm[f][0] > 0
			)


def _delivered(orders):
	"""The boxes of `orders` confirmed delivered (Box Label ticked Delivered) -- their stems as packed (the box's
	Farm Pack List rows, else its own items) -- by delivery point -- the box's own,
	else its order's -- and customer: {boxes, stems, points: [{delivery_point, boxes, stems, orders, customers:
	[{customer, boxes, stems, orders}]}]}."""
	out = {"boxes": 0, "stems": 0.0, "points": [], "first_date": "", "last_date": ""}
	if not orders:
		return out
	rows = frappe.db.sql(
		"""SELECT COALESCE(NULLIF(bl.delivery_point, ''), NULLIF(so.custom_delivery_point, ''), '') AS point,
		          COALESCE(NULLIF(bl.customer_name, ''), NULLIF(so.customer_name, ''), bl.customer, '') AS customer,
		          bl.customer_purchase_order AS sales_order, COUNT(*) AS boxes,
		          MIN(COALESCE(bl.delivery_date, so.delivery_date)) AS first_date,
		          MAX(COALESCE(bl.delivery_date, so.delivery_date)) AS last_date,
		          SUM(COALESCE(
		              (SELECT SUM(fpi.stock_qty) FROM `tabFarm Packlist Item` fpi
		               WHERE fpi.parent = bl.farm_pack_lis
		                 AND CAST(NULLIF(REGEXP_REPLACE(IFNULL(fpi.box_id, ''), '[^0-9]', ''), '') AS UNSIGNED)
		                     = bl.box_number),
		              (SELECT SUM(bi.qty) FROM `tabBox Label Item` bi
		               WHERE bi.parent = bl.name AND bi.parenttype = 'Box Label'), 0)) AS stems
		   FROM `tabBox Label` bl
		   LEFT JOIN `tabSales Order` so ON so.name = bl.customer_purchase_order
		   WHERE bl.delivered = 1 AND bl.customer_purchase_order IN %(o)s
		   GROUP BY point, customer, bl.customer_purchase_order""",
		{"o": tuple(orders)},
		as_dict=True,
	)
	points = {}
	for r in rows:
		p = points.setdefault(
			r.point,
			{
				"delivery_point": r.point,
				"boxes": 0,
				"stems": 0.0,
				"orders": set(),
				"customers": {},
				"first_date": "",
				"last_date": "",
			},
		)
		# the delivery dates of what was delivered, at the point and over all of it
		for x in (p, out):
			f, t = str(r.first_date or ""), str(r.last_date or "")
			if f and (not x["first_date"] or f < x["first_date"]):
				x["first_date"] = f
			if t > x["last_date"]:
				x["last_date"] = t
		c = p["customers"].setdefault(
			r.customer, {"customer": r.customer, "boxes": 0, "stems": 0.0, "orders": set()}
		)
		for x in (p, c):
			x["boxes"] += int(r.boxes or 0)
			x["stems"] += frappe.utils.flt(r.stems)
			x["orders"].add(r.sales_order)
	for p in sorted(points.values(), key=lambda p: (-p["boxes"], p["delivery_point"])):
		out["boxes"] += p["boxes"]
		out["stems"] += p["stems"]
		out["points"].append(
			{
				**p,
				"orders": len(p["orders"]),
				"customers": [
					{**c, "orders": len(c["orders"])}
					for c in sorted(p["customers"].values(), key=lambda c: (-c["boxes"], c["customer"]))
				],
			}
		)
	return out


@frappe.whitelist()
def get_order_supply(
	from_date: Any = None,
	to_date: Any = None,
	region: Any = None,
	farm: Any = None,
	pairs: Any = None,
	order_kind: Any = None,
):
	"""The supply columns, loaded after the page: for each ordered (variety, length) in `pairs` (JSON [[variety,
	length], ...]), yesterday's and today's production, opening stock and forecast."""
	from_date = from_date or frappe.utils.today()
	to_date = to_date or from_date
	if from_date > to_date:
		from_date, to_date = to_date, from_date
	if isinstance(pairs, str):
		pairs = frappe.parse_json(pairs)
	cells = {}

	def cell(variety, length):
		key = (variety or "", length or "")
		if key not in cells:
			cells[key] = {
				"variety": key[0],
				"length": key[1],
				"demand": 0.0,
				"planned": 0.0,
				"allocated": 0.0,
				"prod_yesterday": 0.0,
				"prod_today": 0.0,
				"opening": 0.0,
				"opening_aged": 0.0,
				"day_in": 0.0,
				"day_out": 0.0,
				"closing": 0.0,
				"closing_aged": 0.0,
				"forecast": 0.0,
			}
		return cells[key]

	for variety, length in pairs or []:
		cell(variety, length)["demand"] = 1  # ordered: its variety's supply is read
	_supply(cell, cells, from_date, to_date, region, farm)
	keys = (
		"prod_yesterday",
		"prod_today",
		"opening",
		"opening_aged",
		"day_in",
		"day_out",
		"closing",
		"closing_aged",
		"forecast",
	)
	return {
		"success": True,
		"rows": [
			{"variety": c["variety"], "length": c["length"], **{k: c[k] for k in keys}}
			for c in cells.values()
		],
		"harvest_days": _harvest_days(from_date, to_date),
	}


def _live_closing(cell, cells, varieties, farms):
	"""Today's closing is what is on the shelves now, the stock rows' own count (core/stock.py, the On shelf tile):
	the Shelving Log the ledger rebuilds from can hold less than the shelves (stints closed or issued down while the
	bucket is still there). Opening is then the closing taken back over the day's in and out, so they still add up."""
	from upande_packhouse.api.v2.core import stock

	for c in cells.values():
		c["closing"] = c["closing_aged"] = 0.0
	for r in stock.bucket_rows(farms=farms, varieties=sorted(varieties)):
		c = cell(r.variety, avails_mod._len(r.stem_length))
		c["closing_aged" if (r.too_old or r.in_discard_request) else "closing"] += frappe.utils.flt(r.stems)
	for c in cells.values():
		c["opening"] = max(0.0, c["closing"] - c["day_in"] + c["day_out"])


def _opening_closing(cell, varieties, farms, day):
	"""Opening and closing stock of `day`, from Stem Movement's shelf ledger so they reconcile: opening (on a shelf at
	00:00) + in (shelved that day) - out (issued, discarded, moved off...) = closing (end of the day, or now for today;
	the ledger sets today's closing against the live shelf). Each bucket's stems count as usable unless they were past
	the variety's discard age (Production Settings) or the farm's max allocation age at that moment; past it they are
	"aged", kept apart."""
	from datetime import datetime, time

	from frappe.utils import getdate, now_datetime

	from upande_packhouse.api.v2 import shelf_ledger
	from upande_packhouse.api.v2.core import stock
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2 import (
		variety_discard_ages,
	)

	cfg = stock._config()
	farm_cfg = cfg["farm_config"]
	default_age = float(cfg.get("discard_age") or 6)
	now = now_datetime()
	start = datetime.combine(day, time.min)
	end = min(datetime.combine(day, time.max), now)

	per = {}  # (farm, bucket, variety, length) -> [opening, in, out]
	for f in [f for f in farms if f in farm_cfg]:
		led = shelf_ledger.build(f, day, now, default_age)
		for o in led["open"]:
			if o["v"] in varieties:
				per.setdefault((f, o["b"], o["v"], o["l"]), [0.0, 0.0, 0.0])[0] += frappe.utils.flt(o["q"])
		for m in led["moves"]:
			if m["v"] in varieties:
				per.setdefault((f, m["b"], m["v"], m["l"]), [0.0, 0.0, 0.0])[1 if m["k"] == "i" else 2] += (
					frappe.utils.flt(m["q"])
				)
	if not per:
		return

	# each bucket's harvest date: its latest Shelving Log stint by then (else the day it was shelved)
	harvested = {}
	buckets = sorted({k[1] for k in per if k[1]})
	for i in range(0, len(buckets), 500):
		for b, v, hd in frappe.db.sql(
			"""SELECT bucket_id, variety, MAX(COALESCE(harvest_date, DATE(shelved_on))) FROM `tabShelving Log`
			WHERE bucket_id IN %(b)s AND shelved_on <= %(end)s GROUP BY bucket_id, variety""",
			{"b": tuple(buckets[i : i + 500]), "end": end},
		):
			harvested[(str(b).upper(), v)] = getdate(hd) if hd else None
	ages = variety_discard_ages({k[2] for k in per}, default_age)

	def aged(f, b, v, at):
		hd = harvested.get((str(b or "").upper(), v))
		if not hd:
			return False
		days_old = (at.date() - hd).days
		discard = ages.get(v, default_age)
		return days_old >= discard or days_old > farm_cfg.get(f, {}).get("max_allocation_age", discard)

	for (f, b, v, l), (opening, day_in, day_out) in per.items():
		c = cell(v, l)
		closing = max(0.0, opening + day_in - day_out)
		c["day_in"] += day_in
		c["day_out"] += day_out
		c["opening_aged" if aged(f, b, v, start) else "opening"] += opening
		c["closing_aged" if aged(f, b, v, end) else "closing"] += closing


@frappe.whitelist()
def get_variety_customers(order_kind: Any = None):
	"""Every customer that has bought each variety, over all submitted orders of `order_kind` (export, sea freight
	or Quality B): their stems and orders. Services are left out."""
	cond = _kind_cond(_kinds(order_kind), "so")
	# the f-string hole is a fixed SQL fragment; nothing is user input
	rows = frappe.db.sql(  # nosemgrep
		f"""SELECT soi.item_code AS variety, so.customer,
		           MAX(COALESCE(NULLIF(so.customer_name, ''), so.customer)) AS customer_name,
		           SUM(soi.stock_qty) AS stems, COUNT(DISTINCT so.name) AS orders
		    FROM `tabSales Order Item` soi
		    INNER JOIN `tabSales Order` so ON so.name = soi.parent
		    LEFT JOIN `tabItem` i ON i.name = soi.item_code
		    WHERE so.docstatus = 1 AND IFNULL(i.item_group, '') != 'Services' AND {cond}
		    GROUP BY soi.item_code, so.customer""",
		as_dict=True,
	)
	by = {}
	for r in rows:
		v = by.setdefault(r.variety, {"variety": r.variety, "stems": 0.0, "orders": 0, "customers": []})
		stems = frappe.utils.flt(r.stems)
		v["stems"] += stems
		v["orders"] += int(r.orders or 0)
		v["customers"].append(
			{
				"customer": r.customer_name or r.customer,
				"customer_id": r.customer,
				"stems": stems,
				"orders": int(r.orders or 0),
			}
		)
	out = sorted(by.values(), key=lambda v: -v["stems"])
	for v in out:
		v["customers"].sort(key=lambda c: -c["stems"])
	return {"success": True, "varieties": out}


@frappe.whitelist()
def get_customer_variety_history(customer: str, variety: str, order_kind: Any = None):
	"""One customer's submitted orders of one variety (of `order_kind`), the latest delivery first: delivery date,
	order, their reference and stems."""
	cond = _kind_cond(_kinds(order_kind), "so")
	# the f-string hole is a fixed SQL fragment; values are bound
	rows = frappe.db.sql(  # nosemgrep
		f"""SELECT so.delivery_date, so.name AS sales_order, so.po_no, so.status,
		           GROUP_CONCAT(DISTINCT NULLIF(soi.custom_length, '') ORDER BY soi.custom_length SEPARATOR ', ') AS lengths,
		           SUM(soi.stock_qty) AS stems
		    FROM `tabSales Order Item` soi
		    INNER JOIN `tabSales Order` so ON so.name = soi.parent
		    WHERE so.docstatus = 1 AND so.customer = %(c)s AND soi.item_code = %(v)s AND {cond}
		    GROUP BY so.name
		    ORDER BY so.delivery_date DESC, so.name DESC""",
		{"c": customer, "v": variety},
		as_dict=True,
	)
	return {
		"success": True,
		"orders": [
			{
				"delivery_date": str(r.delivery_date or ""),
				"sales_order": r.sales_order,
				"po_no": r.po_no or "",
				"status": r.status or "",
				"lengths": r.lengths or "",
				"stems": frappe.utils.flt(r.stems),
			}
			for r in rows
		],
	}


#: Stock entries that take stems off the shelves and cold stores to be thrown away.
DISCARD_TYPES = ("Discard", "Coldroom Rejects")


def _discarded_today(scope):
	"""Stems discarded so far today on these farms (None: every farm), per variety and length."""
	if scope == [] or not frappe.db.has_column("Stock Entry Detail", "custom_stem_length"):
		return []
	params = {"types": DISCARD_TYPES, "today": frappe.utils.today()}
	farm_cond = ""
	if scope is not None:
		farm_cond = "AND se.farm IN %(farms)s"
		params["farms"] = tuple(scope)
	# nosemgrep: frappe-sql-format-injection -- farm_cond is a fixed SQL fragment; every value is bound
	rows = frappe.db.sql(
		f"""SELECT sed.item_code AS variety, IFNULL(NULLIF(sed.custom_stem_length, ''), se.custom_stem_length) AS stem_length,
		       SUM(sed.qty) AS stems, COUNT(DISTINCT IFNULL(NULLIF(sed.custom_bucket_id, ''), se.custom_bucket_id)) AS buckets
		FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.docstatus = 1 AND se.stock_entry_type IN %(types)s AND se.posting_date = %(today)s {farm_cond}
		GROUP BY sed.item_code, stem_length""",
		params,
		as_dict=True,
	)
	out = {}
	for r in rows:
		length = avails_mod._len(r.stem_length)
		n = out.setdefault(
			(r.variety, length),
			{"variety": r.variety, "length": length, "stems": 0.0, "buckets": 0, "oldest_days": 0},
		)
		n["stems"] += frappe.utils.flt(r.stems)
		n["buckets"] += int(r.buckets or 0)
	return sorted(out.values(), key=lambda n: (-n["stems"], n["variety"], _length_key(n["length"])))
