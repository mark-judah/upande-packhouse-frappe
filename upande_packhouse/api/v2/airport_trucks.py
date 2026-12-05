"""Airport trucks: the trucks a delivery day's planned boxes need to get to the airport.

The day's planned boxes are the export lines of the sales farm, as far as they are allocated or confirmed on the
plan: a straight line's planned stems over its stems per box (whole boxes), a mix as many of its boxes as its most
planned variety fills. Each box takes the volume of its box type (Box Type length x width x height). The trucks are
the dispatch trucks (Vehicle "Dispatch Truck?") with a capacity in m3: the cheapest per m3 first, and the last load
on the cheapest truck that takes all of it."""

import math
from collections import defaultdict

import frappe
from frappe.utils import cint, flt

from upande_packhouse.api.v2 import allocation_playground as pg
from upande_packhouse.api.v2.allocation_checks import mix_key, per_box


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


def planned_boxes(lines, planned):
	"""[{box_type, boxes, ordered_boxes}] of `lines`: what is allocated or confirmed (`planned`, _planned_by_line)
	in whole boxes, and the boxes ordered."""
	by_type = defaultdict(lambda: {"boxes": 0, "ordered_boxes": 0})
	mixes = defaultdict(list)
	for ln in lines:
		key = mix_key(ln)
		if key:
			mixes[key].append(ln)
			continue
		ordered = flt(ln.ordered_stems)
		got = planned.get(ln.name) or {}
		stems = min(ordered, flt(ln.allocated_stems) + flt(got.get("real")) + flt(got.get("expected")))
		size = per_box(ln)
		row = by_type[ln.custom_box_type or ""]
		row["ordered_boxes"] += cint(ln.custom_number_of_boxes) or (
			math.ceil(ordered / size - 1e-9) if size else 0
		)
		if size and stems > 0:
			row["boxes"] += math.ceil(stems / size - 1e-9)
	for members in mixes.values():
		boxes = max(cint(m.custom_number_of_boxes) for m in members) or 1
		share = 0.0
		for m in members:
			ordered = flt(m.ordered_stems)
			got = planned.get(m.name) or {}
			stems = min(ordered, flt(m.allocated_stems) + flt(got.get("real")) + flt(got.get("expected")))
			if ordered > 0:
				share = max(share, stems / ordered)
		row = by_type[members[0].custom_box_type or ""]
		row["ordered_boxes"] += boxes
		row["boxes"] += math.ceil(boxes * share - 1e-9)
	return [{"box_type": k, **v} for k, v in sorted(by_type.items())]


@frappe.whitelist()
def get_airport_trucks(delivery_date: str | None = None, farm: str | None = None):
	"""The day's planned boxes by box type, their volume, and the trucks to the airport they need."""
	day = pg._day(delivery_date)
	farm = farm or pg._default_farm()
	lines = [
		ln
		for ln in pg._lines_for(day, farm)
		if ln.so_docstatus == 1 and (ln.so_status or "") not in ("Closed", "Completed", "On Hold")
	]
	vol = box_volumes()
	boxes = planned_boxes(lines, pg._planned_by_line(day, farm, every_plan=True))
	for b in boxes:
		each = vol.get(b["box_type"])
		b["m3_each"] = round(each, 5) if each else None
		b["m3"] = round(each * b["boxes"], 3) if each else None
	volume = sum(b["m3"] or 0 for b in boxes)
	trucks = airport_trucks()
	chosen, short = plan_trucks(volume, trucks)
	return {
		"success": True,
		"delivery_date": day,
		"farm": farm,
		"boxes": boxes,
		"total_boxes": sum(b["boxes"] for b in boxes),
		"ordered_boxes": sum(b["ordered_boxes"] for b in boxes),
		"volume": round(volume, 3),
		"no_size": [b for b in boxes if b["boxes"] and b["m3"] is None],
		"plan": chosen,
		"cost": sum(t["cost"] for t in chosen),
		"capacity": sum(t["capacity"] for t in chosen),
		"short_m3": short,
		"trucks": trucks,
	}
