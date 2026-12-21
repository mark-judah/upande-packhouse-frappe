# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Live shelf stock, one row per (bucket, variety, stem length).

Every v2 page that shows stock on a shelf -- Stock Visibility, Avails, Cold
Room, Allocation Planning, Stem Movement's "on shelf", Bucket Journey -- reads
it from here. Each row's stems are split into exactly one state each, so the
parts always add up to what is on the shelf (audit ST-2):

    shelved = held + allocated + free

  held       the whole bucket is on an open discard request. The hold is per
             BUCKET, not per variety row (ST-1): a discard request keeps one
             row per bucket, but the allocator (availability.reserved_bucket_ids)
             refuses every stem in that bucket, and so does v2.
  allocated  outstanding allocation for this (bucket, variety, length)
             (Bucket Allocation Status.allocated_quantity, which equals the
             uncancelled, unissued Bucket Allocations exactly -- ST-13), capped
             at the stems present. Matched on bucket AND variety AND length, so a
             reused bucket's stale allocation never hits a different variety (ST-6).
  free       the rest.

  spare      part of `free` on a bucket that is allocated, in transit, to an order at ANOTHER farm. The
             allocator sends such a bucket whole to the order that holds it, so its remaining stems are
             not offered to anyone else until the bucket arrives (Sales Allocation: remote_bucket_owners).

The free stems that are not allocatable are split by their one reason, so a page can show every
withheld stem by reason: aged_stems (too old), cooling_stems (still cooling), spare, reserved.
free = allocatable + aged_stems + cooling_stems + spare + reserved.

Two more flags mirror the allocator (sales_allocation.get_sales_order_items_with_buckets)
so "available" here is what allocation will actually accept (OR-A5):
  too_old    age (days since harvest, else since shelving) over the shelf farm's
             max allocation age, or at/over the discard age
  cooling    fewer hours since it was received into a cold store than the farm's cooling hours
`allocatable` = free stems that are neither too old nor cooling.

Location is the SHELF's farm (Shelf.farm) everywhere (ST-22). Age has one
anchor: Shelf Item.harvest_date, else date_added -- the allocator's own (ST-8);
never the latest harvest of a reused bucket id (ST-19).
"""

from collections import defaultdict
from datetime import datetime, timedelta

import frappe
from frappe.utils import get_datetime, now_datetime

from upande_packhouse.api.v2.core.rose import rose_sql, rose_type
from upande_packhouse.availability import reserved_bucket_ids

# The ONE sentence every page uses for "available stock" (tooltips, legends).
AVAILABLE_DEFINITION = (
	"Available stock = stems on a shelf at the farm that are not held (bucket on an open discard "
	"request), not already allocated to an order, not too old to allocate and not still cooling "
	"- exactly what Stock Visibility calls Allocatable."
)


def _config():
	from upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation import (
		_get_production_config,
	)

	return _get_production_config()


def bucket_rows(*, farms=None, varieties=None, lengths=None, rose=None, company=None):
	"""Live stock rows with their state split. Filters are applied in SQL."""
	params = {"now": now_datetime()}
	where = ["si.stem_qty > 0", "IFNULL(si.bucket_id, '') != ''", "IFNULL(si.variety, '') != ''"]
	# None = no farm filter; an empty list means "no such farm" and matches nothing.
	# The farm / company filters are applied to the GROUPED row (HAVING on MIN(s.farm)),
	# never to individual Shelf Items. A bucket id whose items sit on shelves of two
	# farms (31 such groups locally) is one row located at its first farm; filtering
	# the items instead would split that row differently depending on the filter, so
	# Allocation Planning, Stock Visibility, Avails and Cold Room disagreed by farm.
	having = []
	if farms is not None:
		having.append("MIN(s.farm) IN %(farms)s")
		params["farms"] = tuple(farms) or ("",)
	if varieties:
		where.append("si.variety IN %(varieties)s")
		params["varieties"] = tuple(varieties)
	if lengths:
		where.append("si.stem_length IN %(lengths)s")
		params["lengths"] = tuple(lengths)
	if company:
		having.append("MIN(s.farm) IN (SELECT name FROM `tabFarm` WHERE company = %(company)s)")
		params["company"] = company
	rose_cond = rose_sql("i.item_group", rose, params)
	# nosemgrep: frappe-sql-format-injection -- the f-string holes are fixed SQL fragments; every value is bound
	rows = frappe.db.sql(
		f"""
		SELECT si.bucket_id, si.variety, si.stem_length,
		       MIN(s.farm) AS shelf_farm, MIN(s.name) AS shelf, COUNT(DISTINCT s.name) AS shelves,
		       SUM(si.stem_qty) AS stems,
		       MIN(si.date_added) AS date_added,
		       MIN(COALESCE(si.harvest_date, DATE(si.date_added))) AS age_anchor,
		       DATEDIFF(CURDATE(), MIN(COALESCE(si.harvest_date, DATE(si.date_added)))) AS age_days,
		       TIMESTAMPDIFF(HOUR, MIN(si.date_added), %(now)s) AS hours_on_shelf,
		       MIN(si.date_added) AS shelved_at,
		       MIN(si.cut_stage) AS cut_stage, MIN(si.greenhouse) AS greenhouse,
		       i.item_name, i.item_group
		FROM `tabShelf Item` si
		INNER JOIN `tabShelf` s ON s.name = si.parent
		LEFT JOIN `tabItem` i ON i.name = si.variety
		WHERE {" AND ".join(where)} {rose_cond}
		GROUP BY si.bucket_id, si.variety, si.stem_length
		{("HAVING " + " AND ".join(having)) if having else ""}
		""",
		params,
		as_dict=True,
	)  # nosemgrep: the f-string holes are fixed SQL, values are bound
	if not rows:
		return []

	alloc = {}
	for r in frappe.db.sql(
		"""SELECT bucket_id, item_code, IFNULL(stem_length, '') AS stem_length,
		          SUM(allocated_quantity) AS allocated
		   FROM `tabBucket Allocation Status`
		   WHERE bucket_id IN %(b)s AND allocated_quantity > 0
		   GROUP BY bucket_id, item_code, IFNULL(stem_length, '')""",
		{"b": tuple({r.bucket_id for r in rows})},
		as_dict=True,
	):
		alloc[(r.bucket_id, r.item_code, r.stem_length)] = float(r.allocated or 0)

	# Buckets allocated in transit to an order at another farm: {(bucket, variety, length): {order farms}}
	remote_owner_farms = defaultdict(set)
	for r in frappe.db.sql(
		"""SELECT bas.bucket_id, bas.item_code, IFNULL(bas.stem_length, '') AS stem_length,
		          COALESCE(NULLIF(so.farm, ''), NULLIF(so.custom_farm, '')) AS order_farm
		   FROM `tabBucket Allocation Status` bas
		   INNER JOIN `tabBucket Allocations` ba ON ba.parent = bas.name AND ba.parenttype = 'Bucket Allocation Status'
		   INNER JOIN `tabSales Order Item` soi ON soi.name = ba.sales_order_item
		   INNER JOIN `tabSales Order` so ON so.name = soi.parent
		   WHERE bas.bucket_id IN %(b)s AND bas.in_transit = 1 AND bas.allocated_quantity > 0
		     AND ba.cancelled = 0 AND IFNULL(ba.issued, 0) = 0""",
		{"b": tuple({r.bucket_id for r in rows})},
		as_dict=True,
	):
		if r.order_farm:
			remote_owner_farms[(r.bucket_id, r.item_code, r.stem_length)].add(r.order_farm)

	held_ids = reserved_bucket_ids()
	cfg = _config()
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2 import (
		variety_discard_ages,
	)

	# each variety's own discard age (its item group's, else the default)
	age_of = variety_discard_ages({r.variety for r in rows}, cfg["discard_age"])
	fc = cfg["farm_config"]
	# cooling counts from when the bucket reached a cold store, at whichever farm, not from its shelving
	# only a farm with cooling hours set can have a bucket still cooling: the receipts of every other farm's
	# buckets are not read (the lookup was most of this function's time)
	needs_cooling = {
		r.bucket_id: r.shelved_at for r in rows if (fc.get(r.shelf_farm, {}).get("cooling_hours") or 0) > 0
	}
	cooled = hours_since_received(needs_cooling, params["now"]) if needs_cooling else {}
	# a shelf row whose stems already left the bucket (issued or discarded) stays on the shelf, not in stock
	from upande_packhouse.shelving_fill import cap_to_fill

	spent = cap_to_fill(rows)
	for r in rows:
		r.spent = spent.get(id(r), 0.0)
		stems = float(r.stems or 0) - r.spent
		a = alloc.get((r.bucket_id, r.variety, r.stem_length or ""), 0.0)
		r.stems = stems
		r.rose_type = rose_type(r.item_group)
		r.in_discard_request = r.bucket_id in held_ids
		if r.in_discard_request:
			r.held, r.allocated, r.free = stems, 0.0, 0.0
			r.reserved = 0.0
			r.spare = r.aged_stems = r.cooling_stems = 0.0
			r.allocated_in_held = min(a, stems)  # alert: an order is promised stock queued for discard
			r.over_allocated = 0.0
		else:
			r.held = 0.0
			r.allocated = min(a, stems)
			r.free = stems - r.allocated
			r.allocated_in_held = 0.0
			r.over_allocated = max(0.0, a - stems)
		farm_cfg = fc.get(r.shelf_farm, {})
		age = r.age_days if r.age_days is not None else 0
		discard_age = age_of.get(r.variety, cfg["discard_age"])
		r.too_old = age > farm_cfg.get("max_allocation_age", discard_age) or age >= discard_age
		r.hours_cooled = cooled.get(r.bucket_id, r.hours_on_shelf or 0)
		r.cooling = (r.hours_cooled or 0) < farm_cfg.get("cooling_hours", 0)
		# the free stems, each in one bucket: too old, cooling, spare on a bucket going to another farm, or
		# allocatable. Nothing is reserved: the plan holds stems, not buckets (Bucket Reservation is gone)
		owners = remote_owner_farms.get((r.bucket_id, r.variety, r.stem_length or ""), set())
		going_elsewhere = bool(owners - {r.shelf_farm})
		r.aged_stems = r.free if r.too_old else 0.0
		r.cooling_stems = r.free if (r.cooling and not r.too_old) else 0.0
		r.spare = r.free if (going_elsewhere and not r.too_old and not r.cooling) else 0.0
		r.reserved = 0.0
		r.allocatable = 0.0 if (r.too_old or r.cooling or r.spare) else r.free
	return rows


#: Buckets shelved longer ago than this are not looked up for cooling (hours_since_received).
RECEIPT_LOOKBACK_DAYS = 14


def _dt(value):
	"""A datetime as is (most values already are: get_datetime's parsing is the cost over many rows)."""
	return value if type(value) is datetime else get_datetime(value)


def hours_since_received(shelved_at, now=None):
	"""{bucket_id: whole hours since the receipt its shelf stems came from}, for `shelved_at` {bucket_id:
	when it was shelved}: the bucket's latest Receiving / Late Receipt entry on or before that, wherever it was
	received (a remote farm's bucket keeps cooling on the truck and at the hub). A receipt after the shelving
	is a later harvest and does not count. A bucket with no such receipt is left out (the caller falls back to
	its time on the shelf)."""
	now = _dt(now or now_datetime())
	# cooling counts in a bucket's first hours: one shelved weeks ago is long cooled, and its time on the shelf
	# (the caller's fallback) says as much -- looking its receipt up stretched the read back to the oldest shelf row
	recent = now - timedelta(days=RECEIPT_LOOKBACK_DAYS)
	shelved_at = {b: t for b, t in (shelved_at or {}).items() if b and (not t or _dt(t) >= recent)}
	if not shelved_at:
		return {}
	latest = {}
	# the receipts of the last weeks only: a bucket on the shelf was received well within them
	oldest = min((_dt(t) for t in shelved_at.values() if t), default=now)
	since = (oldest - timedelta(days=30)).date()
	receipts = """SELECT custom_bucket_id, {0} FROM `tabStock Entry`
		WHERE custom_bucket_id IN %(b)s AND docstatus = 1 AND stock_entry_type IN ('Receiving', 'Late Receipt')
		  AND posting_date >= %(since)s {1}"""
	# each bucket's latest receipt; only a bucket received again after its shelving (a later harvest) has its
	# receipts read one by one, to find the one its shelf stems came from
	later = []
	# nosemgrep: frappe-sql-format-injection -- receipts' holes take fixed SQL fragments, values are bound
	for b, at in frappe.db.sql(
		receipts.format("MAX(TIMESTAMP(posting_date, posting_time))", "GROUP BY custom_bucket_id"),
		{"b": tuple(shelved_at), "since": since},
	):
		at = _dt(at)
		limit = shelved_at.get(b)
		if limit and at > _dt(limit):
			later.append(b)
		else:
			latest[b] = at
	if later:
		# nosemgrep: frappe-sql-format-injection -- receipts' holes take fixed SQL fragments, values are bound
		for b, at in frappe.db.sql(
			receipts.format("TIMESTAMP(posting_date, posting_time)", ""), {"b": tuple(later), "since": since}
		):
			at = _dt(at)
			limit = shelved_at.get(b)
			if limit and at > _dt(limit):
				continue
			if b not in latest or at > latest[b]:
				latest[b] = at
	return {b: max(0, int((now - at).total_seconds() // 3600)) for b, at in latest.items()}


SUM_FIELDS = (
	"stems",
	"held",
	"allocated",
	"free",
	"allocatable",
	"aged_stems",
	"cooling_stems",
	"spare",
	"allocated_in_held",
	"over_allocated",
)


def summarize(rows, by=("variety", "stem_length", "shelf_farm")):
	"""Group bucket rows. Buckets are counted once per group (distinct ids),
	oldest age and a stem-weighted average age are kept."""
	groups = {}
	for r in rows:
		key = tuple(r.get(k) for k in by)
		g = groups.get(key)
		if g is None:
			g = groups[key] = frappe._dict({k: r.get(k) for k in by})
			for f in SUM_FIELDS:
				g[f] = 0.0
			g.bucket_ids = set()
			g.oldest_days = None
			g._age_x_stems = 0.0
		for f in SUM_FIELDS:
			g[f] += r[f]
		g.bucket_ids.add(r.bucket_id)
		age = r.age_days or 0
		g.oldest_days = age if g.oldest_days is None else max(g.oldest_days, age)
		g._age_x_stems += age * r.stems
	out = []
	for g in groups.values():
		g.buckets = len(g.bucket_ids)
		g.avg_age_days = round(g._age_x_stems / g.stems, 1) if g.stems else None
		del g["bucket_ids"], g["_age_x_stems"]
		out.append(g)
	return out


def totals(rows):
	"""Whole-scope totals: stems by state, distinct buckets and shelves, ages."""
	t = frappe._dict({f: sum(r[f] for r in rows) for f in SUM_FIELDS})
	t.buckets = len({r.bucket_id for r in rows})
	t.shelves = len({r.shelf for r in rows})
	t.varieties = len({r.variety for r in rows})
	t.oldest_days = max((r.age_days or 0 for r in rows), default=None)
	t.avg_age_days = round(sum((r.age_days or 0) * r.stems for r in rows) / t.stems, 1) if t.stems else None
	return t


def age_bands(rows, edges=(1, 2, 3, 5, 7)):
	"""Stems per age band in days: [0,1), [1,2) ... [7, inf)."""
	labels = []
	lo = 0
	for e in edges:
		labels.append((lo, e))
		lo = e
	labels.append((lo, None))
	out = defaultdict(float)
	for r in rows:
		age = r.age_days or 0
		for lo_, hi in labels:
			if age >= lo_ and (hi is None or age < hi):
				out[(lo_, hi)] += r.stems
				break
	return [{"from_days": lo_, "to_days": hi, "stems": out.get((lo_, hi), 0.0)} for lo_, hi in labels]


def available_cells(*, farms=None, varieties=None, lengths=None, rose=None, company=None, pairs=None):
	"""{(variety, stem_length, shelf_farm): summary} -- the single "available stock" read.

	`available` is `allocatable` (see AVAILABLE_DEFINITION): the figure Stock
	Visibility shows as Allocatable, Avails shows as `allocatable`, and Allocation
	Planning shows as Available. `pairs` (optional set of (variety, length)) narrows
	the result to exactly those pairs after the SQL read; a "" length matches
	stock with no length. Returns (cells, rows) so callers can also total the rows.
	"""
	rows = bucket_rows(farms=farms, varieties=varieties, lengths=lengths, rose=rose, company=company)
	if pairs is not None:
		rows = [r for r in rows if (r.variety, r.stem_length or "") in pairs]
	cells = {}
	for g in summarize(rows, by=("variety", "stem_length", "shelf_farm")):
		cells[(g.variety, g.stem_length or "", g.shelf_farm)] = g
	return cells, rows


def variety_availability(varieties, lengths=None, farms=None):
	"""{variety: {farm: available_stems}} on the core definition (allocatable).

	Drop-in for upande_packhouse.availability.variety_availability (used by
	spec_autofill / the Sales Order v2 spec popup), which counts free stems
	including too-old / cooling ones and groups by Shelf Item.farm."""
	varieties = [v for v in (varieties or []) if v]
	if not varieties:
		return {}
	cells, _rows = available_cells(farms=farms, varieties=varieties, lengths=list(lengths or []) or None)
	out = {}
	for (v, _ln, farm), g in cells.items():
		if g.allocatable > 0:
			d = out.setdefault(v, {})
			d[farm or "Unknown"] = d.get(farm or "Unknown", 0.0) + g.allocatable
	return out
