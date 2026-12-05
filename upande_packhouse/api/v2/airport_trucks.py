"""Airport trucks: the trucks a delivery day's planned boxes need to get to the airport, by dispatch location.

A dispatch location (Loading Plan > Location: Ravine, Karen) dispatches the export orders of its sales farms. Its
planned boxes are those orders' lines as far as they are allocated or confirmed on the plan: a straight line's
planned stems over its stems per box (whole boxes), a mix as many of its boxes as its most planned variety fills.
Each box takes the volume of its box type (Box Type length x width x height).

The trucks are the dispatch trucks (Vehicle "Dispatch Truck?") with a capacity in m3. The trucks a planner picks
for a day are that day's Loading Plans of the location, one per truck: the loading app reads them and fills their
orders at loading. Until any is picked the cheapest set is suggested: the cheapest per m3 first, and the last load
on the cheapest truck that takes all of it."""

import math
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cint, flt

from upande_packhouse.api.v2 import allocation_playground as pg
from upande_packhouse.api.v2.allocation_checks import mix_key, per_box

CLOSED = ("Closed", "Completed", "On Hold")


def box_volumes():
	"""{box type: m3 of one box} for the box types with all three sizes set."""
	return {
		r.name: r.length_cm * r.width_cm * r.height_cm / 1e6
		for r in frappe.get_all("Box Type", fields=["name", "length_cm", "width_cm", "height_cm"])
		if flt(r.length_cm) > 0 and flt(r.width_cm) > 0 and flt(r.height_cm) > 0
	}


def airport_trucks():
	"""The dispatch trucks with a capacity: [{truck, supplier, provider, capacity, cost}] -- `supplier` the Supplier
	that runs it (none for our own truck), `provider` its name."""
	if not frappe.db.has_column("Vehicle", "custom_capacity_m3"):
		return []
	rows = frappe.get_all(
		"Vehicle",
		filters={"custom_dispatch_truck": 1, "custom_capacity_m3": (">", 0)},
		fields=["name", "custom_capacity_m3", "custom_service_provider", "custom_trip_cost"],
		order_by="name asc",
	)
	names = dict(
		frappe.get_all(
			"Supplier",
			filters={
				"name": (
					"in",
					list({r.custom_service_provider for r in rows if r.custom_service_provider}) or [""],
				)
			},
			fields=["name", "supplier_name"],
			as_list=True,
		)
	)
	return [
		{
			"truck": r.name,
			"supplier": r.custom_service_provider or "",
			"provider": names.get(r.custom_service_provider) or r.custom_service_provider or "",
			"capacity": flt(r.custom_capacity_m3),
			"cost": flt(r.custom_trip_cost),
		}
		for r in rows
	]


def plan_trucks(volume, trucks):
	"""The trucks that carry `volume` m3: ([{**truck, load, pct}], m3 no truck takes). While no single truck takes
	what is left, the cheapest per m3 (then the biggest) is filled; then the cheapest truck that takes all the rest."""
	pool = sorted(trucks, key=lambda t: (t["cost"] / t["capacity"], -t["capacity"], t["truck"]))
	left, chosen = flt(volume), []
	while left > 1e-9 and pool:
		fits = [t for t in pool if t["capacity"] >= left - 1e-9]
		truck = min(fits, key=lambda t: (t["cost"], t["capacity"], t["truck"])) if fits else pool[0]
		load = min(left, truck["capacity"])
		chosen.append({**truck, "load": round(load, 3), "pct": round(100.0 * load / truck["capacity"])})
		pool.remove(truck)
		left -= load
	return chosen, round(max(0.0, left), 3)


#: the recommendations: the fullest sets of trucks that carry every planned box, a delivery point never split
#: between trucks; this many of them
TOP = 3
#: how many sets of trucks (smallest first) a recommendation tries, and how many steps one packing may take
MAX_SETS = 250
MAX_STEPS = 4000


def _combos(trucks, max_trucks=12):
	"""Every set of trucks, as (count per kind) over trucks of the same capacity and cost: [(trucks, capacity, cost)]."""
	kinds = defaultdict(list)
	for t in trucks:
		kinds[(t["capacity"], t["cost"])].append(t)
	keys = sorted(kinds, key=lambda k: (-k[0], k[1]))
	out = []

	def walk(i, chosen, cap, cost):
		if i == len(keys):
			if chosen:
				out.append((list(chosen), cap, cost))
			return
		k = keys[i]
		for n in range(0, len(kinds[k]) + 1):
			if len(chosen) + n > max_trucks:
				break
			walk(i + 1, chosen + kinds[k][:n], cap + k[0] * n, cost + k[1] * n)

	walk(0, [], 0.0, 0.0)
	return out


def pack(points, trucks, floor=0.0, max_steps=MAX_STEPS):
	"""Whole delivery points (`points` [{delivery_point, m3, boxes}]) onto `trucks`, every point on one truck, every
	truck carrying something and filled at least `floor` of its capacity: [[point, ...] per truck], else None."""
	pts = sorted(points, key=lambda p: (-flt(p["m3"]), p["delivery_point"]))
	caps = [flt(t["capacity"]) for t in trucks]
	loads, bins = [0.0] * len(trucks), [[] for _ in trucks]
	left = [sum(flt(p["m3"]) for p in pts[i:]) for i in range(len(pts) + 1)]
	steps = [0]

	def go(i):
		steps[0] += 1
		if steps[0] > max_steps:
			return False
		# what is still to load must be able to bring every truck up to its floor
		if sum(max(0.0, floor * c - ld) for c, ld in zip(caps, loads, strict=True)) > left[i] + 1e-6:
			return False
		if i == len(pts):
			return all(bins)
		v, tried = flt(pts[i]["m3"]), set()
		for j in sorted(range(len(trucks)), key=lambda j: -(caps[j] - loads[j])):
			if loads[j] + v > caps[j] + 1e-6:
				continue
			same = (caps[j], round(loads[j], 6), not bins[j])
			if same in tried:
				continue
			tried.add(same)
			loads[j] += v
			bins[j].append(pts[i])
			if go(i + 1):
				return True
			loads[j] -= v
			bins[j].pop()
		return False

	return [list(b) for b in bins] if go(0) else None


def _stops(points):
	"""Where a truck picks its delivery points up: [{pickup, m3, boxes}], the sales farm it takes most from first."""
	at = defaultdict(lambda: [0.0, 0])
	for p in points:
		for pickup, v in (p.get("pickups") or {}).items():
			at[pickup][0] += flt(v["m3"])
			at[pickup][1] += cint(v["boxes"])
	return [
		{"pickup": k, "m3": round(v[0], 3), "boxes": v[1]}
		for k, v in sorted(at.items(), key=lambda kv: (-kv[1][0], kv[0]))
	]


def _loaded(key, trucks, bins, short=None):
	"""A set of trucks with the delivery points each carries: {key, possible, trucks, capacity, cost, pct, left_m3}."""
	rows = []
	for t, b in sorted(zip(trucks, bins, strict=True), key=lambda x: (-x[0]["capacity"], x[0]["truck"])):
		load = sum(flt(p["m3"]) for p in b)
		rows.append(
			{
				**t,
				"load": round(load, 3),
				"pct": round(100.0 * load / t["capacity"]) if t["capacity"] else 0,
				"boxes": sum(cint(p["boxes"]) for p in b),
				"points": [p["delivery_point"] or "No delivery point" for p in b],
				"stops": _stops(b),
				"point_rows": [
					{
						"delivery_point": p["delivery_point"] or "No delivery point",
						"m3": round(flt(p["m3"]), 3),
						"boxes": cint(p["boxes"]),
						"pickups": p.get("pickups") or {},
					}
					for p in sorted(b, key=lambda p: (-flt(p["m3"]), p["delivery_point"]))
				],
			}
		)
	cap = sum(t["capacity"] for t in trucks)
	load = sum(r["load"] for r in rows)
	return {
		"key": key,
		"possible": True,
		"trucks": rows,
		"capacity": round(cap, 3),
		"cost": sum(t["cost"] for t in trucks),
		"pct": round(100.0 * load / cap) if cap else 0,
		"left_m3": round(flt(short), 3) if short else 0.0,
	}


def recommend(points, trucks, top=TOP):
	"""The `top` fullest sets of trucks that carry every planned box -- each delivery point whole on one truck, every
	truck carrying something: [{key, trucks, capacity, cost, pct}], the fullest first (the least spare
	capacity), then the cheapest, then the fewest trucks."""
	points = [p for p in points if cint(p["boxes"]) or flt(p["m3"])]
	volume = sum(flt(p["m3"]) for p in points)
	if volume <= 1e-9 or not trucks:
		return []
	out, tried = [], 0
	for c in sorted(_combos(trucks), key=lambda c: (c[1], c[2], len(c[0]))):
		if c[1] < volume - 1e-9 or len(c[0]) > len(points):
			continue
		tried += 1
		if tried > MAX_SETS or len(out) >= top:
			break
		bins = [points] if len(c[0]) == 1 else pack(points, c[0])
		if bins:
			out.append(_loaded("set%d" % (len(out) + 1), c[0], bins))
	return out


#: a truck under this share full is flagged on the trucks picked
FULL_ENOUGH = 0.9


def load_trucks(points, trucks):
	"""The delivery points on the trucks picked, each whole on one truck, one truck filled before the next: the
	biggest truck first takes the biggest points that still fit, until none does; then the next truck. ({key,
	trucks, ...}, m3 none of them takes)."""
	order = sorted(range(len(trucks)), key=lambda j: (-flt(trucks[j]["capacity"]), trucks[j]["truck"]))
	left = sorted(points, key=lambda p: (-flt(p["m3"]), p["delivery_point"]))
	bins = [[] for _ in trucks]
	for j in order:
		room = flt(trucks[j]["capacity"])
		rest = []
		for p in left:
			if flt(p["m3"]) <= room + 1e-6:
				bins[j].append(p)
				room -= flt(p["m3"])
			else:
				rest.append(p)
		left = rest
	short = round(sum(flt(p["m3"]) for p in left), 3)
	return _loaded("picked", trucks, bins, short), short


def cost_split(plan, points):
	"""Each truck's trip cost shared among the orders on it by the space their boxes take (their m3 of the truck's
	load): [{customer, boxes, m3, cost, share, orders: [{sales_order, truck, boxes, m3, cost}]}], the dearest first."""
	by_point = {(p["delivery_point"] or "No delivery point"): p for p in points}
	customers = {}
	for t in plan:
		on = [
			(name, o)
			for name in t.get("points") or []
			for o in (by_point.get(name) or {}).get("orders") or []
			if o["boxes"]
		]
		# the truck's cost over the orders' own m3, so every truck's cost is shared out in full
		load = sum(flt(o["m3"]) for _n, o in on)
		if load <= 1e-9:
			continue
		for name, o in on:
			cost = flt(t["cost"]) * flt(o["m3"]) / load
			c = customers.setdefault(
				o["customer"], {"customer": o["customer"], "boxes": 0, "m3": 0.0, "cost": 0.0, "orders": []}
			)
			c["boxes"] += o["boxes"]
			c["m3"] += flt(o["m3"])
			c["cost"] += cost
			c["orders"].append(
				{
					"sales_order": o["sales_order"],
					"truck": t["truck"],
					"delivery_point": name,
					"boxes": o["boxes"],
					"m3": round(flt(o["m3"]), 3),
					"cost": round(cost, 2),
				}
			)
	total = sum(c["cost"] for c in customers.values())
	out = []
	for c in customers.values():
		c["m3"], c["cost"] = round(c["m3"], 3), round(c["cost"], 2)
		c["share"] = round(100.0 * c["cost"] / total, 1) if total else 0.0
		c["orders"].sort(key=lambda o: (-o["cost"], o["sales_order"]))
		out.append(c)
	return sorted(out, key=lambda c: (-c["cost"], c["customer"]))


def _planned_stems(ln, planned):
	got = planned.get(ln.name) or {}
	return min(
		flt(ln.ordered_stems), flt(ln.allocated_stems) + flt(got.get("real")) + flt(got.get("expected"))
	)


def box_parts(lines, planned):
	"""[{sales_order, customer, delivery_point, box_type, boxes, ordered_boxes}]: each straight line and each mix of
	`lines`, its boxes planned (allocated or confirmed, `planned` from _planned_by_line) and ordered."""
	parts, mixes = [], defaultdict(list)
	for ln in lines:
		key = mix_key(ln)
		if key:
			mixes[key].append(ln)
			continue
		ordered = flt(ln.ordered_stems)
		size = per_box(ln)
		stems = _planned_stems(ln, planned)
		parts.append(
			{
				"ln": ln,
				"boxes": math.ceil(stems / size - 1e-9) if size and stems > 0 else 0,
				"ordered_boxes": cint(ln.custom_number_of_boxes)
				or (math.ceil(ordered / size - 1e-9) if size else 0),
			}
		)
	for members in mixes.values():
		boxes = max(cint(m.custom_number_of_boxes) for m in members) or 1
		share = max(
			(_planned_stems(m, planned) / flt(m.ordered_stems) for m in members if flt(m.ordered_stems) > 0),
			default=0.0,
		)
		parts.append({"ln": members[0], "boxes": math.ceil(boxes * share - 1e-9), "ordered_boxes": boxes})
	return [
		{
			"sales_order": p["ln"].parent,
			"customer": p["ln"].customer_name or p["ln"].customer or "",
			"customer_id": p["ln"].customer or "",
			"delivery_point": p["ln"].custom_delivery_point or "",
			"box_type": p["ln"].custom_box_type or "",
			"boxes": p["boxes"],
			"ordered_boxes": p["ordered_boxes"],
			"pickup": p["ln"].get("airport_pickup") or "",
		}
		for p in parts
	]


def by_box_type(parts):
	"""[{box_type, boxes, ordered_boxes}] of box_parts."""
	by_type = defaultdict(lambda: {"boxes": 0, "ordered_boxes": 0})
	for p in parts:
		by_type[p["box_type"]]["boxes"] += p["boxes"]
		by_type[p["box_type"]]["ordered_boxes"] += p["ordered_boxes"]
	return [{"box_type": k, **v} for k, v in sorted(by_type.items())]


def planned_boxes(lines, planned):
	"""[{box_type, boxes, ordered_boxes}] of `lines`, by box type."""
	return by_box_type(box_parts(lines, planned))


def _with_volume(row, vol):
	each = vol.get(row["box_type"])
	row["m3_each"] = round(each, 5) if each else None
	row["m3"] = round(each * row["boxes"], 3) if each else None
	row["ordered_m3"] = round(each * row["ordered_boxes"], 3) if each else None
	return row


def by_delivery_point(parts, vol):
	"""[{delivery_point, boxes, ordered_boxes, m3, ordered_m3, box_types: [...], orders: [...]}], most boxes first."""
	points = {}
	for p in parts:
		d = points.setdefault(
			p["delivery_point"],
			{"types": defaultdict(lambda: [0, 0]), "orders": {}, "no_size": False, "pickups": {}},
		)
		if p.get("pickup"):
			at = d["pickups"].setdefault(p["pickup"], {"m3": 0.0, "boxes": 0})
			at["m3"] = round(at["m3"] + (vol.get(p["box_type"]) or 0) * p["boxes"], 3)
			at["boxes"] += p["boxes"]
		d["types"][p["box_type"]][0] += p["boxes"]
		d["types"][p["box_type"]][1] += p["ordered_boxes"]
		o = d["orders"].setdefault(
			p["sales_order"],
			{
				"sales_order": p["sales_order"],
				"customer": p["customer"],
				"boxes": 0,
				"ordered_boxes": 0,
				"m3": 0.0,
			},
		)
		o["boxes"] += p["boxes"]
		o["ordered_boxes"] += p["ordered_boxes"]
		o["m3"] = round(o["m3"] + (vol.get(p["box_type"]) or 0) * p["boxes"], 3)
	out = []
	for name, d in points.items():
		types = [
			_with_volume({"box_type": t, "boxes": b, "ordered_boxes": ob}, vol)
			for t, (b, ob) in sorted(d["types"].items())
		]
		out.append(
			{
				"delivery_point": name,
				"boxes": sum(t["boxes"] for t in types),
				"ordered_boxes": sum(t["ordered_boxes"] for t in types),
				"m3": round(sum(t["m3"] or 0 for t in types), 3),
				"ordered_m3": round(sum(t["ordered_m3"] or 0 for t in types), 3),
				"no_size": any(t["boxes"] and t["m3"] is None for t in types),
				"box_types": types,
				"pickups": d["pickups"],
				"orders": sorted(d["orders"].values(), key=lambda o: (-o["boxes"], o["customer"])),
			}
		)
	return sorted(out, key=lambda x: (-x["boxes"], x["delivery_point"]))


def location_of(farm):
	"""The Loading Plan location (Ravine, Karen) that dispatches `farm`'s orders, else None."""
	from upande_packhouse.mobile.api import _plan_location

	return _plan_location(farm) if farm else None


def location_lines(day, location, farm):
	"""The day's open export lines the location dispatches: those of every sales farm it covers (each line once)."""
	farms = [r.farm for r in pg._farms() if location_of(r.farm) == location] if location else [farm]
	seen, out = set(), []
	for f in farms or [farm]:
		for ln in pg._lines_for(day, f):
			if ln.name in seen or ln.so_docstatus != 1 or (ln.so_status or "") in CLOSED:
				continue
			seen.add(ln.name)
			out.append(ln)
	return out, farms


#: where each dispatch location's boxes are picked up for the airport
PICKUP = {"Ravine": "Kapkolia", "Karen": "Karen"}
ALL = "all"


def _locations(dispatch, farm):
	"""The dispatch locations planned together: every one for "all", else the one named or the farm's."""
	from upande_packhouse.mobile.api import dispatch_locations

	if (dispatch or "").lower() == ALL:
		return list(dispatch_locations())
	if dispatch:
		return [dispatch]
	loc = location_of(farm)
	return [loc] if loc else []


def loaded_boxes(day):
	"""{truck: boxes scanned onto it} on the day's Loading Sheet: loading has started on those trucks."""
	ls = "LS-" + str(day)
	if not frappe.db.exists("Loading Sheet", ls):
		return {}
	out = defaultdict(int)
	for r in frappe.get_all(
		"Loading Sheet Item", filters={"parent": ls, "parenttype": "Loading Sheet"}, fields=["vehicle"]
	):
		if r.vehicle:
			out[r.vehicle] += 1
	return out


def picked(day):
	"""{truck: [{plan, location, loaded}]} of the day's Loading Plans (a truck can pick up at more than one location),
	`loaded` the boxes already scanned onto the truck."""
	plans = frappe.get_all(
		"Loading Plan", filters={"delivery_date": day}, fields=["name", "vehicle", "location"]
	)
	loaded = loaded_boxes(day)
	out = defaultdict(list)
	for p in plans:
		if p.vehicle:
			out[p.vehicle].append(
				{"plan": p.name, "location": p.location, "loaded": loaded.get(p.vehicle, 0)}
			)
	return out


def _day_lines(day, locs, farm):
	"""The open export lines the locations dispatch, each tagged with where it is picked up (airport_pickup)."""
	seen, out, farms = set(), [], []
	for loc in locs or [None]:
		lines, fs = location_lines(day, loc, farm)
		farms += [f for f in fs if f not in farms]
		for ln in lines:
			if ln.name in seen:
				continue
			seen.add(ln.name)
			ln.airport_pickup = PICKUP.get(loc, loc or "")
			out.append(ln)
	return out, farms


@frappe.whitelist()
def get_airport_trucks(
	delivery_date: str | None = None, farm: str | None = None, dispatch: str | None = None
):
	"""The day's planned boxes to the airport -- of one dispatch location (Kapkolia = Ravine, Karen), or "all" of them
	together, a truck then picking up at both -- by box type and by delivery point, their volume, the trucks picked
	(the Loading Plans), the recommended sets of trucks, and every truck there is."""
	day = pg._day(delivery_date)
	farm = farm or pg._default_farm()
	locs = _locations(dispatch, farm)
	lines, farms = _day_lines(day, locs, farm)
	vol = box_volumes()
	parts = box_parts(lines, pg._planned_by_line(day, farm, every_plan=True))
	boxes = [_with_volume(b, vol) for b in by_box_type(parts)]
	volume = round(sum(b["m3"] or 0 for b in boxes), 3)
	ordered_volume = round(sum(b["ordered_m3"] or 0 for b in boxes), 3)
	trucks = airport_trucks()
	everyday = picked(day)
	for t in trucks:
		plans = everyday.get(t["truck"], [])
		here = [p for p in plans if p["location"] in locs]
		t["picked"] = bool(here)
		t["elsewhere"] = (
			", ".join(sorted({PICKUP.get(p["location"], p["location"]) for p in plans}))
			if plans and not here
			else ""
		)
		t["loaded"] = max((p["loaded"] for p in here), default=0)
	chosen = [t for t in trucks if t["picked"]]
	known = {t["truck"] for t in trucks}
	# a Loading Plan for a truck with no capacity set still counts as picked
	for name, plans in everyday.items():
		here = [p for p in plans if p["location"] in locs]
		if here and name not in known:
			chosen.append(
				{
					"truck": name,
					"supplier": "",
					"provider": "",
					"capacity": 0.0,
					"cost": 0.0,
					"picked": True,
					"elsewhere": "",
					"loaded": max((p["loaded"] for p in here), default=0),
				}
			)
	points = by_delivery_point(parts, vol)
	recommended = recommend(points, [t for t in trucks if not t["elsewhere"] and t["capacity"] > 0])
	if chosen:
		picked_load, short = load_trucks(points, chosen)
		plan = picked_load["trucks"]
	else:
		first = recommended[0] if recommended else None
		plan, short = (first["trucks"], 0.0) if first else ([], round(volume, 3))
	all_ = len(locs) > 1
	return {
		"success": True,
		"delivery_date": day,
		"farm": farm,
		"dispatch": ALL if all_ else (locs[0] if locs else ""),
		"location": "All" if all_ else PICKUP.get(locs[0], locs[0]) if locs else "",
		"locations": locs,
		"farms": farms,
		"boxes": boxes,
		"points": points,
		"total_boxes": sum(b["boxes"] for b in boxes),
		"ordered_boxes": sum(b["ordered_boxes"] for b in boxes),
		"volume": volume,
		"ordered_volume": ordered_volume,
		"no_size": [b for b in boxes if b["boxes"] and b["m3"] is None],
		"picked": bool(chosen),
		"plan": plan,
		"cost": sum(t["cost"] for t in plan),
		"capacity": round(sum(t["capacity"] for t in plan), 3),
		"short_m3": short,
		"trucks": trucks,
		"recommended": recommended,
		"customers": cost_split(plan, points),
	}


def plan_rows(trucks, parts, locs):
	"""{(truck, location): [Loading Plan Item rows]}: the orders each truck carries -- its delivery points, as loaded --
	one row per order and box type with the planned boxes, at the location the boxes are picked up at; loading
	position = the delivery point's place on the truck."""
	back = {v: k for k, v in PICKUP.items()}
	opls = defaultdict(list)
	sos = list({p["sales_order"] for p in parts})
	for o in frappe.get_all(
		"Order Pick List",
		filters={"sales_order": ("in", sos or [""]), "docstatus": ("<", 2)},
		fields=["name", "sales_order"],
		order_by="creation asc",
	):
		opls[o.sales_order].append(o.name)
	out = defaultdict(list)
	for t in trucks:
		order = {name: i for i, name in enumerate(t.get("points") or [], start=1)}
		rows = defaultdict(int)
		for p in parts:
			dp = p["delivery_point"] or "No delivery point"
			if dp not in order or not p["boxes"] or not p["delivery_point"] or not p.get("customer_id"):
				continue
			loc = back.get(p.get("pickup"), p.get("pickup")) if len(locs) > 1 else locs[0]
			rows[
				(loc, order[dp], p["customer_id"], p["delivery_point"], p["sales_order"], p["box_type"])
			] += p["boxes"]
		for (loc, pos, cust, dp, so, box_type), boxes in sorted(rows.items(), key=lambda kv: kv[0][:2]):
			out[(t["truck"], loc)].append(
				{
					"customer": cust,
					"delivery_point": dp,
					"loading_position": pos,
					"box_type": box_type,
					"number_of_boxes": boxes,
					"sales_order": so,
					# the order's pick list when it has just one; with several the app pairs them at loading
					"order_pick_list": opls[so][0] if len(opls[so]) == 1 else None,
				}
			)
	return out


@frappe.whitelist(methods=["POST"])
def set_airport_trucks(
	delivery_date: str,
	farm: str | None = None,
	trucks: str | list | None = None,
	dispatch: str | None = None,
):
	"""The trucks picked for the day, as Loading Plans the loading app reads: each truck gets a plan at every dispatch
	location it picks up at, with the orders it carries as rows (customer, delivery point, order, pick list, box type,
	boxes, loading position). Saving again rewrites the rows of a truck nothing is loaded on yet; a truck with boxes
	scanned onto it keeps its plan as it is. A truck taken off loses its plan only while nothing is loaded on it."""
	frappe.only_for(pg.PLANNERS)
	day = pg._day(delivery_date)
	farm = farm or pg._default_farm()
	locs = _locations(dispatch, farm)
	if not locs:
		frappe.throw(_("{0} has no dispatch location.").format(farm))
	want = list(dict.fromkeys(frappe.parse_json(trucks) if isinstance(trucks, str) else (trucks or [])))
	fleet = {t["truck"]: t for t in airport_trucks()}
	for t in want:
		if t not in fleet:
			frappe.throw(_("{0} is not a dispatch truck with a capacity.").format(t))
	everyday = picked(day)
	for t in want:
		away = [p for p in everyday.get(t, []) if p["location"] not in locs]
		if away:
			frappe.throw(
				_("{0} is already on {1}'s plan for {2}.").format(
					t, PICKUP.get(away[0]["location"], away[0]["location"]), day
				)
			)
	# what each truck carries, as the tab loads it: whole delivery points, one truck filled before the next
	lines, _farms = _day_lines(day, locs, farm)
	parts = box_parts(lines, pg._planned_by_line(day, farm, every_plan=True))
	points = by_delivery_point(parts, box_volumes())
	loaded, _short = load_trucks(points, [fleet[t] for t in want])
	rows = plan_rows(loaded["trucks"], parts, locs)
	wanted = {key for key in rows} | {(t, locs[0]) for t in want if not any(k[0] == t for k in rows)}
	scanned = loaded_boxes(day)
	have = {(t, p["location"]): p for t, plans in everyday.items() for p in plans if p["location"] in locs}
	for key, p in have.items():
		if key not in wanted and scanned.get(key[0]):
			frappe.throw(
				_("{0} already has {1} box(es) loaded: its loading plan {2} stays.").format(
					key[0], scanned[key[0]], p["plan"]
				)
			)
	# a truck swapped for another at the same location keeps its plan: the plan takes the new truck
	freed = defaultdict(list)
	for key, p in sorted(have.items(), key=lambda kv: (kv[0][0] in want, kv[0])):
		if key not in wanted:
			freed[key[1]].append(p["plan"])
	before = {t for t, _loc in have}
	for t, loc in sorted(wanted, key=lambda k: (k[0] in before, k)):
		name = (have.get((t, loc)) or {}).get("plan")
		if name and scanned.get(t):
			continue
		if not name and freed[loc]:
			name = swap_truck(freed[loc].pop(0), t, day, loc)
		doc = frappe.get_doc("Loading Plan", name) if name else frappe.new_doc("Loading Plan")
		if not name:
			doc.update({"delivery_date": day, "location": loc, "vehicle": t})
		doc.set("loading_plan_items", rows.get((t, loc)) or [])
		doc.save() if name else doc.insert()
	for plans in freed.values():
		for plan in plans:
			# a truck taken off, with no truck put on in its place, before anything was loaded on it: its plan goes
			frappe.delete_doc("Loading Plan", plan)
	return get_airport_trucks(day, farm, dispatch)


def swap_truck(plan, truck, day, loc):
	"""Put `truck` on Loading Plan `plan` in place of its truck, renamed to match (LP-{date}-{location}-{vehicle})."""
	frappe.db.set_value("Loading Plan", plan, "vehicle", truck)
	new = f"LP-{day}-{loc}-{truck}"
	if new != plan and not frappe.db.exists("Loading Plan", new):
		plan = frappe.rename_doc("Loading Plan", plan, new, force=True, show_alert=False)
	return plan
