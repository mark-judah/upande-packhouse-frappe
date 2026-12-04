# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Cold Room v2 (www/cold-room-v2.html).

Filters (every endpoint, every number):
  region    Ravine / Karen (core/region.py), intersected with `farm`
  farm      the SHELF's farm for stock (README rule 6); for flows, the farm the
            event was posted at (Receiving / Discard Stock Entry farm) or the
            pick list's farm (Order Pick List.farm, else Pick List Item.farm)
  from_date / to_date   the page's one date meaning: WHEN THE STOCK CAME IN
            - stock on shelf: the live shelf position (Shelf Item, the source
              of truth -- audit stock.md) restricted to stems whose age anchor
              (harvest date, else shelving date; stock.bucket_rows) falls in
              the range. A historical "position as at a date" cannot be rebuilt:
              the Shelving Log is incomplete and the Bin ledger unusable (ST, MV-7).
            - flows: the event's own date (Receiving / Discard posting_date,
              Order Pick List.date_created).

Stock numbers come only from core/stock.py (bucket_rows -> summarize/totals), so
shelved = held + allocated + free everywhere and buckets are counted distinct.

"Received, not shelved" (the floor of the receiving cold room) has one definition,
shared with Stock Visibility's "Coldroom floor" (audit ST-7 / ST-23): the bucket's
latest receipt in the range (default: the last FLOW_DAYS days) whose journey is still
open -- no later receipt or harvest of the same bucket id (it was emptied and refilled;
read from core/bucket_cycle, newest entry by creation time), no live Shelf Item or Shelving Log row
shelved on/after the receipt, no Discard, issue or onward movement on/after it,
no issued pick-list line on a pick list created on/after it.
"""

import re
from collections import defaultdict
from typing import Any

import frappe
from frappe.utils import add_days, getdate

from upande_packhouse.api.v2 import cold_room_capacity as capacity_mod
from upande_packhouse.api.v2.core import bucket_cycle, stock
from upande_packhouse.api.v2.core import region as region_mod
from upande_packhouse.api.v2.core import rose as rose_mod

RECEIPT_TYPES = ("Receiving", "Late Receipt")
# Stock Entry types that move a bucket on after receipt (it left the cold room
# some other way than via a shelf).
ONWARD_TYPES = (
	"Discard",
	"Issuing From Cold Store",
	"Issue From The Cold Store",
	"Offline Issuing",
	"Move To Graded Sold",
	"Packing",
	"Dispatch",
)
AGE_EDGES = (1, 2, 3, 4, 5, 6, 7)  # Day 0 ... Day 6, then Day 7+
FLOW_DAYS = 5  # "received, not shelved" window when the page has no date range (Stock Visibility's too)


# ── argument handling ──────────────────────────────────────────────────


def _scope(region=None, farm=None, from_date=None, to_date=None, crop=None):
	farms = region_mod.farms_for(region=region, farm=farm)
	f = getdate(from_date) if from_date else None
	t = getdate(to_date) if to_date else None
	if f and t and f > t:
		f, t = t, f
	return frappe._dict(
		farms=farms,
		from_date=f,
		to_date=t,
		region=region_mod.normalize(region),
		farm=(farm or "").strip() or None,
		crop=rose_mod.normalize_crop(crop),
	)


def _of_crop(rows, sc):
	"""The rows of the scope's crop (standards, sprays or fillers: every crop that is no rose)."""
	if sc.get("crop", "all") == "all":
		return rows
	crops = rose_mod.item_crops([r.variety for r in rows])
	return [r for r in rows if crops.get(r.variety, "fillers") == sc.crop]


def _farm_cond(col, sc, params, key="farms"):
	if sc.farms is None:
		return ""
	params[key] = region_mod.sql_tuple(sc.farms)
	return f" AND {col} IN %({key})s"


def _date_cond(col, sc, params):
	out = ""
	if sc.from_date:
		out += f" AND {col} >= %(from_date)s"
		params["from_date"] = sc.from_date
	if sc.to_date:
		out += f" AND {col} <= %(to_date)s"
		params["to_date"] = sc.to_date
	return out


def _flow_scope(sc):
	"""Received, not shelved is about recent events; with no date range set it covers
	the last FLOW_DAYS days instead of all history (an all-time "not shelved" would
	list every old receipt)."""
	fs = frappe._dict(sc)
	if not fs.from_date and not fs.to_date:
		fs.from_date = add_days(getdate(), -FLOW_DAYS)
		fs.defaulted = True
	return fs


def _stock(sc):
	"""Rows on the shelves now in the farm and crop scope: stock is the position today, whatever the date range
	-- the range is for what happened (received, not shelved). Filtered by harvest date, "Today" showed only
	stock harvested today."""
	if sc.farms == []:
		return []
	return _of_crop(stock.bucket_rows(farms=sc.farms), sc)


def _shelf_names(sc):
	"""(bucket, variety, length) -> set of shelves holding it."""
	params = {}
	cond = _farm_cond("s.farm", sc, params)
	out = defaultdict(set)
	for bucket_id, variety, length, shelf in frappe.db.sql(
		f"""SELECT si.bucket_id, si.variety, si.stem_length, s.name
		    FROM `tabShelf Item` si INNER JOIN `tabShelf` s ON s.name = si.parent
		    WHERE si.stem_qty > 0 AND IFNULL(si.bucket_id, '') != '' AND IFNULL(si.variety, '') != ''{cond}""",
		params,
	):  # nosemgrep: fixed SQL fragments, bound values
		out[(bucket_id, variety, length)].add(shelf)
	return out


# ── flows ──────────────────────────────────────────────────────────────


def _not_shelved(sc):
	"""Buckets received in range and still waiting for a shelf (one row per
	bucket / variety / length of its latest receipt)."""
	if sc.farms == []:
		return []
	params = {"rt": RECEIPT_TYPES}
	cond = _farm_cond("se.farm", sc, params) + _date_cond("se.posting_date", sc, params)
	rows = frappe.db.sql(
		f"""
		SELECT se.custom_bucket_id AS bucket_id, se.farm, sed.item_code AS variety,
		       se.custom_stem_length AS stem_length, se.posting_date AS received_on, se.creation AS received_at,
		       se.name AS stock_entry, SUM(sed.qty) AS stems
		FROM `tabStock Entry` se
		INNER JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.docstatus = 1 AND se.stock_entry_type IN %(rt)s
		  AND IFNULL(se.custom_bucket_id, '') != ''{cond}
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabShelf Item` si
		      WHERE si.bucket_id = se.custom_bucket_id AND si.stem_qty > 0
		        AND DATE(si.date_added) >= se.posting_date)
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabShelving Log` sl
		      WHERE sl.bucket_id = se.custom_bucket_id AND DATE(sl.shelved_on) >= se.posting_date)
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabPick List Item` p
		      INNER JOIN `tabOrder Pick List` o ON o.name = p.parent
		      WHERE p.bucket = se.custom_bucket_id AND p.issued = 1 AND o.docstatus < 2
		        AND o.date_created >= se.posting_date)
		GROUP BY se.custom_bucket_id, se.farm, sed.item_code, se.custom_stem_length, se.posting_date, se.creation, se.name
		ORDER BY se.farm, sed.item_code
		""",
		params,
		as_dict=True,
	)  # nosemgrep: fixed SQL fragments, bound values
	# A later receipt or harvest of the same bucket means this receipt is not its last place: the bucket was emptied
	# and refilled. Read from the cached bucket index (core/bucket_cycle), not a subquery per receipt.
	cycles = bucket_cycle.index()
	# sea freight buckets are received and issued, never shelved: not waiting for a shelf
	from upande_packhouse.api.sea_freight import sea_freight_receipts

	sea_freight = sea_freight_receipts([r.stock_entry for r in rows])
	rows = [
		r
		for r in rows
		if r.stock_entry not in sea_freight
		and not bucket_cycle.later_entry(cycles, r.bucket_id, RECEIPT_TYPES + ("Harvesting",), r.received_at)
		# ...and a discard, issue or onward move on or after the receipt day means it left the floor some other way
		and not bucket_cycle.posted_since(cycles, r.bucket_id, ONWARD_TYPES, getdate(r.received_on))
	]
	for r in rows:
		r.stems = float(r.stems or 0)
		r.age_days = (getdate() - getdate(r.received_on)).days if r.received_on else None
		r.days_on_floor = r.age_days
		hd = bucket_cycle.harvest_date(cycles, r.bucket_id)
		r.harvest_date = hd if hd and r.received_on and getdate(hd) <= getdate(r.received_on) else None
		r.pop("received_at", None)
	return _of_crop(rows, sc)


def _capacity(sc):
	if not frappe.db.table_exists("Cold Store Capacity"):
		return []
	params = {}
	cond = _farm_cond("farm", sc, params)
	return frappe.db.sql(
		f"""SELECT farm, sensor_name, max_shelves, max_buckets, max_stems,
		           temp_min, temp_max, humidity_min, humidity_max
		    FROM `tabCold Store Capacity` WHERE 1=1{cond} ORDER BY farm""",
		params,
		as_dict=True,
	)  # nosemgrep


def _flow_total(rows):
	return frappe._dict(
		stems=sum(r.stems for r in rows), buckets=len({r.bucket_id for r in rows if r.bucket_id})
	)


def _sensors_available():
	"""The temperature / humidity charts call the optional upande_sensors app. When
	it is missing, or installed without the chart API (the local site), the page
	hides the two cards instead of calling a method that does not exist."""
	try:
		frappe.get_attr("upande_sensors.api.sensor_charts.get_sensor_chart_data")
		return True
	except Exception:
		return False


def _farm_options():
	return [
		r[0]
		for r in frappe.db.sql(
			"SELECT DISTINCT farm FROM `tabShelf` WHERE IFNULL(farm, '') != '' ORDER BY farm"
		)
	]


def _meta(sc):
	return {
		"region": sc.region,
		"farm": sc.farm,
		"farms": sc.farms,
		"from_date": str(sc.from_date) if sc.from_date else None,
		"to_date": str(sc.to_date) if sc.to_date else None,
		"date_meaning": "Stock on shelf: harvest date (else shelving date). Flows: receipt / discard posting date, pick list creation date.",
	}


def _clean(d):
	"""frappe._dict -> plain dict with JSON-safe values (sets, dates)."""
	return {k: (str(v) if hasattr(v, "isoformat") else v) for k, v in d.items()}


# ── endpoints ──────────────────────────────────────────────────────────


def _all_crop_capacity(sc, rows, ns_farm):
	"""Shelf capacity in use: every crop's buckets, whatever crop the page shows."""
	if sc.get("crop", "all") != "all":
		every = frappe._dict(sc, crop="all")
		rows = _stock(every)
		ns_farm = defaultdict(lambda: {"buckets": set()})
		for r in _not_shelved(_flow_scope(every)):
			ns_farm[r.farm or "Unknown"]["buckets"].add(r.bucket_id)
	return capacity_mod.build(
		rows,
		sc.farms,
		incoming={f: len(v["buckets"]) for f, v in ns_farm.items()},
	)


@frappe.whitelist()
def get_cold_room(
	region: Any = None, farm: Any = None, from_date: Any = None, to_date: Any = None, crop: Any = None
):
	"""Dashboard + shelf-contents data. Every number honours every filter (shelf capacity is every crop's)."""
	try:
		sc = _scope(region, farm, from_date, to_date, crop)
		rows = _stock(sc)
		t = stock.totals(rows)
		fs = _flow_scope(sc)
		ns = _not_shelved(fs)

		# per shelf farm (farm chart)
		by_farm = {g.shelf_farm: g for g in stock.summarize(rows, by=("shelf_farm",))}
		ns_farm = defaultdict(lambda: {"stems": 0.0, "buckets": set()})
		for r in ns:
			ns_farm[r.farm or "Unknown"]["stems"] += r.stems
			ns_farm[r.farm or "Unknown"]["buckets"].add(r.bucket_id)
		farms_out = []
		# a shelf with no farm set sorts last instead of stopping the page
		for f in sorted(set(by_farm) | set(ns_farm), key=lambda f: (f is None, f or "")):
			g = by_farm.get(f) or {}
			n = ns_farm.get(f) or {"stems": 0.0, "buckets": set()}
			farms_out.append(
				{
					"farm": f,
					"stems": g.get("stems", 0.0),
					"held": g.get("held", 0.0),
					"allocated": g.get("allocated", 0.0),
					"free": g.get("free", 0.0),
					"buckets": g.get("buckets", 0),
					"not_shelved_stems": n["stems"],
					"not_shelved_buckets": len(n["buckets"]),
				}
			)

		# shelf contents: variety x length x farm, shelved + not shelved
		names = _shelf_names(sc)
		shelf_map = {}
		for g in stock.summarize(rows, by=("variety", "stem_length", "shelf_farm")):
			shelf_map[(g.variety, g.stem_length or "", g.shelf_farm)] = {
				"variety": g.variety,
				"stem_length": g.stem_length,
				"farm": g.shelf_farm,
				"shelved": g.stems,
				"held": g.held,
				"allocated": g.allocated,
				"free": g.free,
				"buckets": g.buckets,
				"avg_age_days": g.avg_age_days,
				"oldest_days": g.oldest_days,
				"not_shelved": 0.0,
				"_shelves": set(),
			}
		for r in rows:
			k = (r.variety, r.stem_length or "", r.shelf_farm)
			shelf_map[k]["_shelves"] |= names.get((r.bucket_id, r.variety, r.stem_length), {r.shelf})
		for r in ns:
			k = (r.variety, r.stem_length or "", r.farm)
			m = shelf_map.get(k)
			if m is None:
				m = shelf_map[k] = {
					"variety": r.variety,
					"stem_length": r.stem_length,
					"farm": r.farm,
					"shelved": 0.0,
					"held": 0.0,
					"allocated": 0.0,
					"free": 0.0,
					"buckets": 0,
					"avg_age_days": None,
					"oldest_days": None,
					"not_shelved": 0.0,
					"_shelves": set(),
				}
			m["not_shelved"] += r.stems
		shelf_rows = []
		for m in shelf_map.values():
			m["total"] = m["shelved"] + m["not_shelved"]
			m["shelves"] = ", ".join(sorted(m.pop("_shelves")))
			shelf_rows.append(m)
		shelf_rows.sort(key=lambda m: (m["variety"] or "", str(m["stem_length"] or ""), m["farm"] or ""))

		variety = sorted(
			({"variety": g.variety, "stems": g.stems} for g in stock.summarize(rows, by=("variety",))),
			key=lambda x: -x["stems"],
		)
		length = sorted(
			(
				{"stem_length": g.stem_length, "stems": g.stems}
				for g in stock.summarize(rows, by=("stem_length",))
			),
			key=lambda x: _length_key(x["stem_length"]),
		)

		ns_t = _flow_total(ns)
		return {
			"success": True,
			"scope": dict(
				_meta(sc),
				flow_days=FLOW_DAYS,
				flow_from=str(fs.from_date),
				flow_to=str(fs.to_date) if fs.to_date else None,
				flow_defaulted=bool(fs.get("defaulted")),
			),
			"totals": {
				**_clean(t),
				"not_shelved_stems": ns_t.stems,
				"not_shelved_buckets": ns_t.buckets,
			},
			"flows": {"not_shelved": ns_t},
			"by_farm": farms_out,
			"by_variety": variety,
			"by_length": length,
			"age_bands": stock.age_bands(rows, edges=AGE_EDGES),
			"shelf_rows": shelf_rows,
			"capacity": _capacity(sc),
			# live bucket capacity: all stock in the farm scope, not date-limited, every crop (a shelf holds them all)
			"bucket_capacity": _all_crop_capacity(sc, rows, ns_farm),
			"sensors_available": _sensors_available(),
			"farm_options": _farm_options(),
		}
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Cold Room v2: get_cold_room")
		return {"success": False, "error": "Could not load cold room data. The error was logged."}


@frappe.whitelist()
def get_cold_room_buckets(
	region: Any = None, farm: Any = None, from_date: Any = None, to_date: Any = None, crop: Any = None
):
	"""Bucket-level rows behind the page's drilldowns, same filters as get_cold_room.
	`age` holds one row per (bucket, variety, length) on the shelf; its stems
	add up to the dashboard's "Stems on shelf"."""
	try:
		sc = _scope(region, farm, from_date, to_date, crop)
		rows = _stock(sc)
		names = _shelf_names(sc)
		crops = rose_mod.item_crops([r.variety for r in rows])
		age = []
		for r in rows:
			shelves = sorted(names.get((r.bucket_id, r.variety, r.stem_length), {r.shelf}))
			row = {
				"bucket_id": r.bucket_id,
				"variety": r.variety,
				"crop": crops.get(r.variety, "fillers"),
				"stem_length": r.stem_length,
				"farm": r.shelf_farm,
				"shelf": ", ".join(shelves),
				"stems": r.stems,
				"allocated": r.allocated,
				"held": r.held,
				"free": r.free,
				"age_days": r.age_days,
				"anchor": str(r.age_anchor) if r.age_anchor else None,
				"state": "held" if r.in_discard_request else ("allocated" if r.allocated else "free"),
			}
			age.append(row)
		age.sort(key=lambda x: (x["age_days"] if x["age_days"] is not None else 1e9, x["variety"] or ""))
		fs = _flow_scope(sc)
		ns = _not_shelved(fs)
		t = stock.totals(rows)
		return {
			"success": True,
			"scope": _meta(sc),
			"age": age,
			"received_not_shelved": [_clean(r) for r in ns],
			"summary": {
				"stems": t.stems,
				"buckets": t.buckets,
				"rows": len(age),
				"not_shelved": _flow_total(ns),
			},
		}
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Cold Room v2: get_cold_room_buckets")
		return {"success": False, "error": "Could not load cold room buckets. The error was logged."}


@frappe.whitelist()
def get_bucket_location(bucket_id: str, variety: str | None = None, stem_length: str | None = None):
	"""Where one bucket is now: the shelves holding it and the cold room (warehouse) its stock sits in."""
	try:
		params = {"b": bucket_id, "v": variety or "", "l": stem_length or ""}
		shelves = frappe.db.sql(
			"""SELECT s.name AS shelf, s.farm, si.variety, si.stem_length, SUM(si.stem_qty) AS stems,
			          MIN(COALESCE(si.harvest_date, DATE(si.date_added))) AS harvest_date, MIN(si.date_added) AS shelved_at,
			          DATEDIFF(CURDATE(), MIN(COALESCE(si.harvest_date, DATE(si.date_added)))) AS age_days
			   FROM `tabShelf Item` si INNER JOIN `tabShelf` s ON s.name = si.parent
			   WHERE si.bucket_id = %(b)s AND si.stem_qty > 0
			     AND (%(v)s = '' OR si.variety = %(v)s) AND (%(l)s = '' OR IFNULL(si.stem_length, '') = %(l)s)
			   GROUP BY s.name, s.farm, si.variety, si.stem_length
			   ORDER BY s.name""",
			params,
			as_dict=True,
		)
		room = frappe.db.sql(
			"""SELECT sed.t_warehouse, se.stock_entry_type, se.posting_date
			   FROM `tabStock Entry` se INNER JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
			   WHERE se.custom_bucket_id = %(b)s AND se.docstatus = 1 AND IFNULL(sed.t_warehouse, '') != ''
			     AND (%(v)s = '' OR sed.item_code = %(v)s)
			   ORDER BY se.posting_date DESC, se.posting_time DESC, se.creation DESC
			   LIMIT 1""",
			params,
			as_dict=True,
		)
		r = room[0] if room else {}
		return {
			"success": True,
			"bucket_id": bucket_id,
			"cold_room": r.get("t_warehouse"),
			"moved_by": r.get("stock_entry_type"),
			"moved_on": str(r["posting_date"]) if r.get("posting_date") else None,
			"shelves": [_clean(x) for x in shelves],
		}
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Cold Room v2: get_bucket_location")
		return {"success": False, "error": "Could not load the bucket's location. The error was logged."}


def _length_key(length):
	"""Shortest first: '42cm' -> 42, '42' -> 42; no number (N/A) last."""
	m = re.match(r"\s*(\d+(?:\.\d+)?)", str(length or ""))
	return (0, float(m.group(1)), str(length)) if m else (1, 0.0, str(length or ""))
