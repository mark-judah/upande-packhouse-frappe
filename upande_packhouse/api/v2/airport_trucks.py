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


#: the recommendations: one truck for everything, then two or more trucks each at least this full, then trucks
#: all completely full (the rest left over)
SHARES = (0.5, 0.7, 0.8)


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


def _option(key, trucks, volume, total_boxes, carried=None):
	"""One recommendation: the trucks with the volume shared so each is as full as the others."""
	cap = sum(t["capacity"] for t in trucks)
	carried = flt(volume) if carried is None else carried
	share = carried / cap if cap else 0.0
	rows, given = [], 0
	for i, t in enumerate(sorted(trucks, key=lambda t: (-t["capacity"], t["truck"]))):
		load = t["capacity"] * share
		boxes = (
			round(total_boxes * carried / volume) - given
			if i == len(trucks) - 1 and volume
			else round(total_boxes * load / volume)
			if volume
			else 0
		)
		given += boxes
		rows.append({**t, "load": round(load, 3), "pct": round(100 * share), "boxes": boxes})
	return {
		"key": key,
		"possible": True,
		"trucks": rows,
		"capacity": round(cap, 3),
		"cost": sum(t["cost"] for t in trucks),
		"pct": round(100 * share),
		"left_m3": round(max(0.0, volume - carried), 3),
	}


def recommend(volume, trucks, total_boxes):
	"""[{key, possible, trucks, capacity, cost, pct, left_m3}]: "one" one truck that takes everything; "share50",
	"share70", "share80" two or more trucks that take everything, each at least that full; "full" trucks all
	completely full, what does not fill a truck left over. The cheapest of each, then fewer trucks, then fuller."""
	volume = flt(volume)
	if volume <= 1e-9 or not trucks:
		return []
	combos = _combos(trucks)
	best = lambda cs: min(cs, key=lambda c: (c[2], len(c[0]), c[1]))  # noqa: E731
	out = []
	one = [c for c in combos if len(c[0]) == 1 and c[1] >= volume - 1e-9]
	out.append(
		_option("one", best(one)[0], volume, total_boxes) if one else {"key": "one", "possible": False}
	)
	for share in SHARES:
		key = "share%d" % round(share * 100)
		fits = [c for c in combos if len(c[0]) >= 2 and volume - 1e-9 <= c[1] <= volume / share + 1e-9]
		out.append(
			_option(key, best(fits)[0], volume, total_boxes) if fits else {"key": key, "possible": False}
		)
	full = [c for c in combos if c[1] <= volume + 1e-9]
	if full:
		most = max(c[1] for c in full)
		pick = best([c for c in full if c[1] >= most - 1e-9])
		out.append(_option("full", pick[0], volume, total_boxes, carried=pick[1]))
	else:
		out.append({"key": "full", "possible": False})
	return out


def load_trucks(volume, trucks):
	"""`volume` m3 on the trucks picked, the biggest filled first: ([{**truck, load, pct}], m3 none of them takes)."""
	left, out = flt(volume), []
	for t in sorted(trucks, key=lambda t: (-t["capacity"], t["truck"])):
		load = min(max(0.0, left), t["capacity"])
		out.append(
			{**t, "load": round(load, 3), "pct": round(100.0 * load / t["capacity"]) if t["capacity"] else 0}
		)
		left -= load
	return out, round(max(0.0, left), 3)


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
			"delivery_point": p["ln"].custom_delivery_point or "",
			"box_type": p["ln"].custom_box_type or "",
			"boxes": p["boxes"],
			"ordered_boxes": p["ordered_boxes"],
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
			p["delivery_point"], {"types": defaultdict(lambda: [0, 0]), "orders": {}, "no_size": False}
		)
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


def picked(day, location=None):
	"""{truck: {plan, location, orders}} of the day's Loading Plans (every location's, or `location`'s)."""
	filters = {"delivery_date": day}
	if location:
		filters["location"] = location
	plans = frappe.get_all("Loading Plan", filters=filters, fields=["name", "vehicle", "location"])
	rows = defaultdict(int)
	for r in frappe.get_all(
		"Loading Plan Item",
		filters={"parent": ("in", [p.name for p in plans] or [""]), "parenttype": "Loading Plan"},
		fields=["parent"],
	):
		rows[r.parent] += 1
	return {
		p.vehicle: {"plan": p.name, "location": p.location, "orders": rows[p.name]}
		for p in plans
		if p.vehicle
	}


@frappe.whitelist()
def get_airport_trucks(delivery_date: str | None = None, farm: str | None = None):
	"""The day's planned boxes of the farm's dispatch location -- by box type and by delivery point -- their volume,
	the trucks picked for it (its Loading Plans), the suggested trucks, and every truck there is."""
	day = pg._day(delivery_date)
	farm = farm or pg._default_farm()
	location = location_of(farm)
	lines, farms = location_lines(day, location, farm)
	vol = box_volumes()
	parts = box_parts(lines, pg._planned_by_line(day, farm, every_plan=True))
	boxes = [_with_volume(b, vol) for b in by_box_type(parts)]
	volume = round(sum(b["m3"] or 0 for b in boxes), 3)
	ordered_volume = round(sum(b["ordered_m3"] or 0 for b in boxes), 3)
	trucks = airport_trucks()
	everyday = picked(day)
	mine = {t: p for t, p in everyday.items() if p["location"] == location}
	for t in trucks:
		p = everyday.get(t["truck"])
		t["picked"] = bool(p and p["location"] == location)
		t["elsewhere"] = p["location"] if p and p["location"] != location else ""
		t["orders"] = p["orders"] if p else 0
	chosen = [t for t in trucks if t["truck"] in mine]
	# a Loading Plan for a truck with no capacity set still counts as picked
	for name, p in mine.items():
		if not any(t["truck"] == name for t in chosen):
			chosen.append(
				{
					"truck": name,
					"supplier": "",
					"provider": "",
					"capacity": 0.0,
					"cost": 0.0,
					"picked": True,
					"elsewhere": "",
					"orders": p["orders"],
				}
			)
	if chosen:
		plan, short = load_trucks(volume, chosen)
	else:
		plan, short = plan_trucks(volume, [t for t in trucks if not t["elsewhere"]])
	return {
		"success": True,
		"delivery_date": day,
		"farm": farm,
		"location": location or "",
		"farms": farms,
		"boxes": boxes,
		"points": by_delivery_point(parts, vol),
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
		"recommended": recommend(
			volume,
			[t for t in trucks if not t["elsewhere"] and t["capacity"] > 0],
			sum(b["boxes"] for b in boxes),
		),
	}


@frappe.whitelist(methods=["POST"])
def set_airport_trucks(delivery_date: str, farm: str, trucks: str | list | None = None):
	"""The trucks picked for the day's dispatch location: a truck added gets its Loading Plan for the day (its orders
	are filled at loading); a truck taken off loses its plan only while that plan has no orders on it."""
	frappe.only_for(pg.PLANNERS)
	day = pg._day(delivery_date)
	location = location_of(farm)
	if not location:
		frappe.throw(_("{0} has no dispatch location.").format(farm))
	want = set(frappe.parse_json(trucks) if isinstance(trucks, str) else (trucks or []))
	known = {t["truck"] for t in airport_trucks()}
	for t in want - known:
		frappe.throw(_("{0} is not a dispatch truck with a capacity.").format(t))
	everyday = picked(day)
	for t in want:
		p = everyday.get(t)
		if p and p["location"] != location:
			frappe.throw(_("{0} is already on {1}'s plan for {2}.").format(t, p["location"], day))
	mine = {t: p for t, p in everyday.items() if p["location"] == location}
	for t, p in mine.items():
		if t not in want and p["orders"]:
			frappe.throw(
				_("{0} already has {1} order(s) on its loading plan {2}: it stays.").format(
					t, p["orders"], p["plan"]
				)
			)
	for t in sorted(want - set(mine)):
		doc = frappe.new_doc("Loading Plan")
		doc.update({"delivery_date": day, "location": location, "vehicle": t})
		doc.insert()
	for t, p in mine.items():
		if t not in want:
			# a plan picked on this tab that never got an order: picking the truck off undoes it
			frappe.delete_doc("Loading Plan", p["plan"])
	return get_airport_trucks(day, farm)
