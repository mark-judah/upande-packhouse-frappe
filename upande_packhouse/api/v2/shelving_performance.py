# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt

"""Shelving Performance v2 - how much of what each cold room receives gets shelved, how fast,
by whom, and how often a bucket called from a shelf cannot be found.

Sources
    Received   submitted Stock Entries of type Receiving (greenhouse -> farm cold room) and
               Remote Transfers (farm cold room -> Kapkolia) whose target is a
               "<Farm> Receiving Cold Store" warehouse. One receipt per bucket, cold room and
               day: a bucket re-scanned the same day counts once, at its first scan.
    Shelved    Shelving Log rows (one per stint on a shelf: shelved_on, shelved_by, farm).
    Missing    Bucket Replacement with reason Missing (the bucket was not on its shelf when
               called), by the farm of the shelf it was expected on.
    Requested  the buckets requested from the remote farms for the orders delivering in the dates
               picked (the pick rows Bucket Logistics counts), by the sales farm they go to: their
               arrival there (Remote Transfers into its cold room) and first shelving there after it.
               Only these: a sales farm's receipts from its own harvest are left out.

Numbers
    Shelved %        receipts whose bucket was put on a shelf of the same cold room after the
                     receipt (from 30 minutes before, allowing for scan order) and before the
                     bucket's next receipt there, at most 3 days later.
    On time %        receipts shelved within the target (default 2 hours).
    Time to shelve   receipt -> first shelving, in minutes (median and 90th percentile).
    Waiting          receipts of the dates picked with no shelving yet.
    Missing %        missing reports / buckets called from that farm's shelves (issued, issued
                     offline, loaded on a trolley or truck, plus the missing ones).

Greenhouse  each receipt, shelving, call and missing report belongs to the greenhouse of the bucket's latest
            harvest before it (within 30 days).

Filters: from/to over the receipt date, region / farm (the cold room's farm), greenhouses (comma-separated:
only buckets harvested there), target minutes.
"""

from collections import defaultdict
from datetime import timedelta

import frappe
from frappe.utils import cint, flt, get_datetime, getdate, now_datetime

from upande_packhouse.api import bucket_replacement
from upande_packhouse.api.v2.core import region as region_core

EARLY = timedelta(minutes=30)
WINDOW = timedelta(days=3)
# rows a list sends: the waiting and missing lists hold every bucket their tiles count
ROW_LIMIT = 50000
CALLED = ("Issued to Sales Order", "Offline Issuing", "Transferred (Trolley/Truck)")
COLD_STORE = " Receiving Cold Store"
HARVEST_LOOKBACK = timedelta(days=30)
CHUNK = 1000


def _args(kw):
	def g(k):
		return str(kw.get(k) or "").strip()

	today = getdate()
	return {
		"from_date": getdate(g("from_date") or today - timedelta(days=6)),
		"to_date": getdate(g("to_date") or today),
		"region": g("region"),
		"farm": g("farm"),
		"target": max(cint(g("target_minutes")) or 120, 5),
		"greenhouses": {x.strip() for x in g("greenhouses").split(",") if x.strip()},
	}


def _greenhouse_of(pairs):
	"""{(BUCKET, at): greenhouse of the bucket's latest harvest at or before `at`, within HARVEST_LOOKBACK}."""
	pairs = [(str(b).upper(), get_datetime(at)) for b, at in pairs if b and at]
	if not pairs:
		return {}
	lo = min(at for _b, at in pairs) - HARVEST_LOOKBACK
	hi = max(at for _b, at in pairs)
	buckets = sorted({b for b, _at in pairs})
	harvests = defaultdict(list)
	for i in range(0, len(buckets), CHUNK):
		for r in frappe.db.sql(
			"""SELECT UPPER(se.custom_bucket_id) AS bucket, TIMESTAMP(se.posting_date, se.posting_time) AS at,
			       se.custom_greenhouse AS greenhouse
			FROM `tabStock Entry` se
			WHERE se.docstatus = 1 AND se.stock_entry_type = 'Harvesting'
			  AND se.custom_bucket_id IN %(b)s AND se.posting_date BETWEEN %(f)s AND %(t)s""",
			{"b": tuple(buckets[i : i + CHUNK]), "f": lo.date(), "t": hi.date()},
			as_dict=True,
		):
			harvests[r.bucket].append((r.at, r.greenhouse or ""))
	for v in harvests.values():
		v.sort()
	out = {}
	for b, at in pairs:
		gh = ""
		for h_at, h_gh in harvests.get(b, []):
			if h_at > at:
				break
			if h_at >= at - HARVEST_LOOKBACK:
				gh = h_gh
		out[(b, at)] = gh
	return out


def _receipts(a, farms):
	rows = frappe.db.sql(
		"""SELECT se.custom_bucket_id AS bucket,
		       TRIM(SUBSTRING_INDEX(sed.t_warehouse, %(cs)s, 1)) AS farm,
		       se.stock_entry_type AS source, se.owner AS received_by, sed.s_warehouse AS greenhouse_wh,
		       TIMESTAMP(se.posting_date, se.posting_time) AS at,
		       sed.item_code AS variety, sed.transfer_qty AS stems
		FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.docstatus = 1 AND se.stock_entry_type IN ('Receiving', 'Remote Transfers')
		  AND se.posting_date BETWEEN %(f)s AND %(t)s
		  AND sed.t_warehouse LIKE %(like)s AND IFNULL(se.custom_bucket_id, '') != ''
		ORDER BY at""",
		{"f": a["from_date"], "t": a["to_date"], "cs": COLD_STORE, "like": "%" + COLD_STORE + "%"},
		as_dict=True,
	)
	# a greenhouse QC'd at its farm but kept in another farm's cold room (Production Settings > Receiving Control
	# Points): its receipts count at that cold room, those received before the point was set too
	points = _control_points()
	out = {}
	for r in rows:
		if points and r.source == "Receiving":
			r.farm = _received_into(r.greenhouse_wh, r.variety, points) or r.farm
		if farms is not None and r.farm not in farms:
			continue
		key = (r.bucket.upper(), r.farm, r.at.date())
		if key in out:
			out[key]["stems"] += flt(r.stems)
			continue
		out[key] = {**r, "bucket": r.bucket, "stems": flt(r.stems)}
	rows = list(out.values())
	gh = _greenhouse_of([(r["bucket"], r["at"]) for r in rows])
	for r in rows:
		r["greenhouse"] = gh.get((r["bucket"].upper(), get_datetime(r["at"])), "")
	if a["greenhouses"]:
		rows = [r for r in rows if r["greenhouse"] in a["greenhouses"]]
	return rows


def _control_points():
	try:
		from upande_quality.receiving_points import _points
	except ImportError:
		return []
	return _points()


def _received_into(greenhouse, variety, points):
	try:
		from upande_quality.receiving_points import receiving_farm
	except ImportError:
		return None

	return receiving_farm(greenhouse, variety, points)


def _harvested(a, farms):
	"""({farm: buckets harvested}, {greenhouse: (farm, buckets harvested)}) in the dates picked."""
	by_gh = _harvested_by_greenhouse(a, farms)
	by_farm = defaultdict(int)
	for gh, (farm, n) in by_gh.items():
		if not a["greenhouses"] or gh in a["greenhouses"]:
			by_farm[farm] += n
	return dict(by_farm), by_gh


def _harvested_by_greenhouse(a, farms):
	"""{farm: buckets harvested} in the dates picked: each bucket once a day, its farm the harvest's own (the
	Stock Entry's farm), else the greenhouse's -- a greenhouse named past its farm ("Kapkolia Wetland GH Block 06")
	still counts at Kapkolia, the farm the page and its filters know."""
	rows = frappe.db.sql(
		"""SELECT COALESCE(NULLIF(se.farm, ''), TRIM(SUBSTRING_INDEX(se.custom_greenhouse, ' GH', 1))) AS gh_farm,
		          IFNULL(se.custom_greenhouse, '') AS greenhouse,
		          COUNT(DISTINCT CONCAT(UPPER(se.custom_bucket_id), '|', se.posting_date)) AS n
		FROM `tabStock Entry` se
		WHERE se.docstatus = 1 AND se.stock_entry_type = 'Harvesting'
		  AND se.posting_date BETWEEN %(f)s AND %(t)s AND IFNULL(se.custom_bucket_id, '') != ''
		GROUP BY gh_farm, greenhouse""",
		{"f": a["from_date"], "t": a["to_date"]},
		as_dict=True,
	)
	out = {}
	for r in rows:
		if r.gh_farm and (farms is None or r.gh_farm in farms):
			farm, n = out.get(r.greenhouse, (r.gh_farm, 0))
			out[r.greenhouse] = (farm, n + cint(r.n))
	return out


def _shelvings(a, farms):
	rows = frappe.db.sql(
		"""SELECT bucket_id, farm, shelf, shelved_on, shelved_by, stem_qty, variety
		FROM `tabShelving Log`
		WHERE shelved_on BETWEEN %(f)s AND %(t)s""",
		{
			"f": get_datetime(a["from_date"]) - EARLY,
			"t": get_datetime(a["to_date"]) + timedelta(days=1) + WINDOW,
		},
		as_dict=True,
	)
	# a bucket on a shelf now counts as shelved even when no Shelving Log row was written for it (a move that
	# skipped the log): its Shelf Item row, at its shelf's farm, from when it was put there
	logged = {(r.bucket_id.upper(), r.shelf) for r in rows if r.bucket_id and r.shelf}
	for si in frappe.db.sql(
		"""SELECT si.bucket_id, sh.farm, si.parent AS shelf, si.date_added AS shelved_on, si.owner AS shelved_by,
			si.stem_qty, si.variety
		FROM `tabShelf Item` si JOIN `tabShelf` sh ON sh.name = si.parent
		WHERE si.parenttype = 'Shelf' AND IFNULL(si.bucket_id, '') != '' AND si.date_added BETWEEN %(f)s AND %(t)s""",
		{
			"f": get_datetime(a["from_date"]) - EARLY,
			"t": get_datetime(a["to_date"]) + timedelta(days=1) + WINDOW,
		},
		as_dict=True,
	):
		if (si.bucket_id.upper(), si.shelf) not in logged:
			rows.append(si)
	rows = [r for r in rows if r.bucket_id and (farms is None or r.farm in farms)]
	return _in_greenhouses(a, rows, "bucket_id", "shelved_on")


def _missing(a, farms):
	rows = frappe.db.sql(
		"""SELECT name, farm, old_bucket AS bucket, expected_shelf, item_code AS variety, stems,
		       reported_by, reported_at, status, resolution, order_pick_list, order_name
		FROM `tabBucket Replacement`
		WHERE reason = 'Missing' AND DATE(reported_at) BETWEEN %(f)s AND %(t)s
		ORDER BY reported_at""",
		{"f": a["from_date"], "t": a["to_date"]},
		as_dict=True,
	)
	rows = [r for r in rows if farms is None or r.farm in farms]
	rows = _in_greenhouses(a, rows, "bucket", "reported_at")
	issued = bucket_replacement.already_issued(rows)
	# a bucket known to have gone to discard was not missing: it is left out (resolved Discarded, or on a discard
	# request, scanned out as discarded or posted to a discard entry in the same journey)
	discarded = bucket_replacement.already_discarded(rows)
	rows = [r for r in rows if r.status != "Discarded" and r.name not in discarded]
	# one row per bucket and day: a bucket on several orders is reported by each of them, once
	out = {}
	for r in rows:
		hit = issued.get(r.name)
		key = (r.bucket.upper(), str(getdate(r.reported_at)))
		m = out.get(key)
		if not m:
			m = out[key] = frappe._dict(r, orders=[], issued="", issued_to="")
		order = r.order_name or r.order_pick_list
		if order and order not in m.orders:
			m.orders.append(order)
		if hit:
			m.issued, m.issued_to = bucket_replacement.issued_text(hit), hit["order"]
		elif m.status != "Open":
			m.status = r.status
	return sorted(out.values(), key=lambda m: m.reported_at, reverse=True)


def _called(a, farms):
	rows = frappe.db.sql(
		"""SELECT farm, bucket_id, removed_on FROM `tabShelving Log`
		WHERE reason IN %(r)s AND DATE(removed_on) BETWEEN %(f)s AND %(t)s""",
		{"r": CALLED, "f": a["from_date"], "t": a["to_date"]},
		as_dict=True,
	)
	rows = [r for r in rows if farms is None or r.farm in farms]
	rows = _in_greenhouses(a, rows, "bucket_id", "removed_on")
	out = defaultdict(int)
	for r in rows:
		out[r.farm] += 1
	return dict(out)


def _in_greenhouses(a, rows, bucket_key, at_key):
	"""The rows whose bucket was harvested in one of the greenhouses picked (all of them when none is)."""
	if not a["greenhouses"]:
		return rows
	gh = _greenhouse_of([(r[bucket_key], r[at_key]) for r in rows])
	return [
		r
		for r in rows
		if r[bucket_key]
		and r[at_key]
		and gh.get((str(r[bucket_key]).upper(), get_datetime(r[at_key]))) in a["greenhouses"]
	]


def _match(receipts, shelvings, elsewhere=None):
	"""Each receipt's first shelving in the same cold room, before the bucket's next receipt there -- else its first
	shelving at another farm in the same window (received at one farm, carried to another and shelved there), with
	no time to shelve: the time it took includes the trip. `elsewhere`: shelvings at every farm (default
	`shelvings`)."""
	logs = defaultdict(list)
	for s in shelvings:
		logs[(s.bucket_id.upper(), s.farm)].append(s)
	any_farm = defaultdict(list)
	for s in shelvings if elsewhere is None else elsewhere:
		any_farm[s.bucket_id.upper()].append(s)
	for v in list(logs.values()) + list(any_farm.values()):
		v.sort(key=lambda s: s.shelved_on)
	nxt, prev = {}, {}
	by_key = defaultdict(list)
	by_bucket = defaultdict(list)
	harvests = defaultdict(list)  # bucket -> receipt times from a harvest, at any farm: a new cycle each
	for r in receipts:
		by_key[(r["bucket"].upper(), r["farm"])].append(r)
		by_bucket[r["bucket"].upper()].append(r)
		if r.get("source") == "Receiving":
			harvests[r["bucket"].upper()].append(r["at"])
	for v in by_key.values():
		v.sort(key=lambda r: r["at"])
		for i, r in enumerate(v):
			nxt[id(r)] = v[i + 1]["at"] if i + 1 < len(v) else None
	for v in by_bucket.values():
		# the bucket's receipt before this one, at any farm
		v.sort(key=lambda r: r["at"])
		for i, r in enumerate(v):
			prev[id(r)] = v[i - 1]["at"] if i else None
	for r in receipts:
		end = r["at"] + WINDOW
		if nxt[id(r)] and nxt[id(r)] < end:
			end = nxt[id(r)]
		key = r["bucket"].upper()
		r["shelving"] = next(
			(s for s in logs.get((key, r["farm"]), []) if r["at"] - EARLY <= s.shelved_on < end),
			None,
		)
		since = prev[id(r)] or (r["at"] - WINDOW if r.get("source") == "Remote Transfers" else None)
		if not r["shelving"] and since:
			# shelved here before its arrival was posted (a truck's arrival leg posted only when the bucket was
			# issued): a shelving in this cold room since the bucket's receipt before this one, shelved at once
			r["shelving"] = next(
				(
					s
					for s in reversed(logs.get((key, r["farm"]), []))
					if since < s.shelved_on < r["at"] - EARLY
				),
				None,
			)
		r["shelved_at"] = None
		if r["shelving"]:
			r["minutes"] = max(int((r["shelving"].shelved_on - r["at"]).total_seconds() // 60), 0)
			continue
		r["minutes"] = None
		later = [t for t in harvests.get(key, []) if t > r["at"]]
		cycle_end = min([r["at"] + WINDOW, *later])
		r["shelving"] = next(
			(
				s
				for s in any_farm.get(key, [])
				if s.farm != r["farm"] and r["at"] - EARLY <= s.shelved_on < cycle_end
			),
			None,
		)
		if r["shelving"]:
			r["shelved_at"] = r["shelving"].farm


OWN_LEGS = timedelta(minutes=2)
#: an arrival scan this long before the shelving is a scan; closer, it was stamped by the shelving itself
SCAN_GAP = timedelta(seconds=5)


#: where a received bucket went instead of a shelf, by the first stock entry after its receipt
MOVED_AS = {
	"Receiving Quarantined": "Quarantined",
	"Quarantine Rejects": "Quarantined",
	"Quarantine Accept": "Quarantined",
	"Remote Transfers": "Trucked to another farm",
	"Material Transfer": "Moved to another store",
	"Move To Graded Sold": "Issued",
	"Issuing From Cold Store": "Issued",
	"Issue From The Cold Store": "Issued",
	"Offline Issuing": "Issued",
	"Discard": "Discarded",
	"Coldroom Rejects": "Discarded",
	"Grade B Transfer": "Discarded",
	"Harvesting": "Harvested again",
}
#: quarantine's own entries: a bucket accepted back from quarantine waits for a shelf again
QUARANTINE_ENTRIES = ("Receiving Quarantined", "Quarantine Accept")
#: a bucket rejected at receipt: never to be shelved, left out of the shelved %
REJECT_ENTRIES = ("Quarantine Rejects", "Coldroom Rejects")


def _still_waiting(rows, moved=None):
	"""The unshelved receipts whose bucket is on no shelf and had no stock entry since -- the receipt's own legs
	(a Kapkolia arrival posts its sale leg seconds after) aside. The others go into `moved` (when given), each with
	where it went: on a shelf (of another cold room, or with no shelving logged), or its first stock entry since."""
	if not rows:
		return rows
	ids = tuple({r["bucket"] for r in rows})
	on_shelf = {
		b.upper()
		for (b,) in frappe.db.sql(
			"SELECT DISTINCT bucket_id FROM `tabShelf Item` WHERE parenttype = 'Shelf' AND bucket_id IN %(b)s",
			{"b": ids},
		)
	}
	entries = defaultdict(list)  # bucket -> [(at, stock entry type)], oldest first
	for b, at, t in frappe.db.sql(
		"""SELECT custom_bucket_id, TIMESTAMP(posting_date, posting_time), stock_entry_type FROM `tabStock Entry`
		WHERE docstatus = 1 AND custom_bucket_id IN %(b)s
		  AND stock_entry_type NOT IN ('Receiving', 'Late Receipt')
		ORDER BY 2""",
		{"b": ids},
	):
		entries[b.upper()].append((at, t))
	out = []
	for r in rows:
		k = r["bucket"].upper()
		after = [(at, t) for at, t in entries.get(k, []) if at > r["at"] + OWN_LEGS]
		rejected = next(((at, t) for at, t in after if t in REJECT_ENTRIES), None)
		if rejected:
			r["rejected"] = True
			if moved is not None:
				moved.append(dict(r, moved_as="Rejected", moved_at=rejected[0]))
			continue
		if after and after[-1][1] == "Quarantine Accept" and all(t in QUARANTINE_ENTRIES for _at, t in after):
			after = []  # accepted back: waiting for a shelf, or on one
		if after:
			# its first stock entry since the receipt says where it went (the shelf it is on now may hold a later fill)
			if moved is not None:
				moved.append(dict(r, moved_as=MOVED_AS.get(after[0][1], after[0][1]), moved_at=after[0][0]))
			continue
		if k in on_shelf:
			if moved is not None:
				moved.append(dict(r, moved_as="On a shelf", moved_at=None))
			continue
		out.append(r)
	return out


def _shelved_at(rs):
	"""{farm: buckets} of the receipts shelved at another farm than the one that received them."""
	out = defaultdict(int)
	for r in rs:
		if r.get("shelved_at"):
			out[r["shelved_at"]] += 1
	return dict(sorted(out.items(), key=lambda x: -x[1]))


def _pct(n, d):
	return round(100.0 * n / d, 1) if d else None


def _quantile(values, q):
	if not values:
		return None
	v = sorted(values)
	return v[min(len(v) - 1, int(q * (len(v) - 1) + 0.5))]


def _summary(rs, target):
	done = [r["minutes"] for r in rs if r["minutes"] is not None]
	# shelved at another farm: shelved, but not timed (its time includes the trip there)
	elsewhere = sum(1 for r in rs if r.get("shelved_at"))
	shelved = len(done) + elsewhere
	# a bucket rejected at receipt is never shelved: left out of the percentages
	rejected = sum(1 for r in rs if r.get("rejected"))
	to_shelve = len(rs) - rejected
	return {
		"received": len(rs),
		"rejected": rejected,
		"shelved": shelved,
		"shelved_pct": _pct(shelved, to_shelve),
		"shelved_elsewhere": elsewhere,
		"on_time": sum(1 for m in done if m <= target),
		"on_time_pct": _pct(sum(1 for m in done if m <= target), to_shelve - elsewhere),
		"median_minutes": _quantile(done, 0.5),
		"p90_minutes": _quantile(done, 0.9),
	}


@frappe.whitelist()
def get_shelving_performance(**kw):
	"""Everything the page shows for the filters."""
	a = _args(kw)
	farms = region_core.farms_for(region=a["region"], farm=a["farm"])
	target, now = a["target"], now_datetime()

	receipts = _receipts(a, farms)
	shelvings = _shelvings(a, farms)
	# a bucket received here and shelved at another farm is shelved: its shelvings at every farm
	_match(receipts, shelvings, shelvings if farms is None else _shelvings(a, None))
	reported = _missing(a, farms)
	# a bucket already issued to another order was not missing: the order that reported it came too late
	missing = [m for m in reported if not m.issued]
	called = _called(a, farms)
	harvested, harvested_gh = _harvested(a, farms)

	# every receipt of the dates picked with no shelving yet, however recent -- and still waiting: a bucket on a
	# shelf now (anywhere), or moved on since (trucked, quarantined, issued, graded, discarded, harvested again), is
	# not waiting for a shelf here (the Quality app's Received Not Shelved, same rule). Shelved % still counts them.
	moved = []
	waiting = _still_waiting([r for r in receipts if not r["shelving"]], moved)

	by_room = defaultdict(list)
	for r in receipts:
		by_room[r["farm"]].append(r)
	miss_by_farm = defaultdict(int)
	for m in missing:
		miss_by_farm[m.farm] += 1
	rooms = []
	# a receipt or bucket with no farm sorts last (None cannot be compared with a farm name)
	# every farm with something to show: receipts, missing reports, calls, or harvests (a farm that harvested and
	# received nothing still has a row, so the rooms add up to the totals)
	shown = set(by_room) | set(miss_by_farm) | set(called) | set(harvested)
	for farm in sorted(shown, key=lambda f: (f is None, f or "")):
		rs = by_room.get(farm, [])
		calls = called.get(farm, 0) + miss_by_farm.get(farm, 0)
		rooms.append(
			{
				# receipts recorded without a farm are kept, under a name of their own
				"farm": farm or "No farm",
				**_summary(rs, target),
				"harvested": harvested.get(farm, 0),
				"from_harvest": sum(1 for r in rs if r["source"] == "Receiving"),
				"from_farms": sum(1 for r in rs if r["source"] == "Remote Transfers"),
				"from_farms_shelved": sum(
					1 for r in rs if r["source"] == "Remote Transfers" and r["shelving"]
				),
				"shelved_at": _shelved_at(rs),
				"waiting": sum(1 for r in waiting if r["farm"] == farm),
				"moved": sum(1 for r in moved if r["farm"] == farm),
				"called": calls,
				"missing": miss_by_farm.get(farm, 0),
				"missing_pct": _pct(miss_by_farm.get(farm, 0), calls),
			}
		)

	# who shelved: every bucket each person put on a shelf in the dates picked, once per bucket, cold room and day
	# (the rows of a bucket carrying several varieties are one bucket) -- what they scanned onto shelves, whatever day
	# the bucket was received. Their time to shelve and on time come from the receipts of the dates they shelved.
	people = {}
	counted, stem_rows = set(), set()
	for sh in shelvings:
		day = getdate(sh.shelved_on)
		if not (a["from_date"] <= day <= a["to_date"]):
			continue
		p = people.setdefault(
			sh.shelved_by or "",
			{
				"user": sh.shelved_by or "",
				"farms": set(),
				"buckets": 0,
				"stems": 0.0,
				"timed": [],
				# each day they shelved: the days they were at work
				"days": defaultdict(lambda: {"buckets": 0, "stems": 0.0, "timed": [], "farms": set()}),
			},
		)
		p["farms"].add(sh.farm)
		pd = p["days"][str(day)]
		pd["farms"].add(sh.farm)
		key = (sh.shelved_by or "", sh.bucket_id.upper(), sh.farm, day)
		if key not in counted:
			counted.add(key)
			p["buckets"] += 1
			pd["buckets"] += 1
		if key + (sh.variety or "",) not in stem_rows:
			stem_rows.add(key + (sh.variety or "",))
			p["stems"] += flt(sh.stem_qty)
			pd["stems"] += flt(sh.stem_qty)
	for r in receipts:
		sh = r["shelving"]
		if sh and r["minutes"] is not None and (sh.shelved_by or "") in people:
			p = people[sh.shelved_by or ""]
			p["timed"].append(r["minutes"])
			day = str(getdate(sh.shelved_on))
			if day in p["days"]:
				p["days"][day]["timed"].append(r["minutes"])
	names = _names(
		{u for u in people}
		| {r["received_by"] for r in waiting}
		| {r["received_by"] for r in moved}
		| {m.reported_by for m in reported}
	)
	total_harvested = sum(harvested.values())
	total_shelved = sum(p["buckets"] for p in people.values())
	shelvers = sorted(
		(
			{
				"user": u,
				"name": names.get(u) or u or "Unknown",
				"farms": ", ".join(sorted(f for f in p["farms"] if f)),
				# received into their cold rooms, and how many of those they shelved
				"received": sum(len(by_room.get(f, [])) for f in p["farms"] if f),
				"buckets": p["buckets"],
				"stems": p["stems"],
				"timed": len(p["timed"]),
				"median_minutes": _quantile(p["timed"], 0.5),
				"on_time_pct": _pct(sum(1 for m in p["timed"] if m <= target), len(p["timed"])),
				"days_worked": len(p["days"]),
				"by_day": [
					{
						"date": day,
						"farms": ", ".join(sorted(f for f in x["farms"] if f)),
						"buckets": x["buckets"],
						"stems": x["stems"],
						"timed": len(x["timed"]),
						"on_time": sum(1 for m in x["timed"] if m <= target),
						"on_time_pct": _pct(sum(1 for m in x["timed"] if m <= target), len(x["timed"])),
						"median_minutes": _quantile(x["timed"], 0.5),
					}
					for day, x in sorted(p["days"].items())
				],
			}
			for u, p in people.items()
		),
		key=lambda x: -x["buckets"],
	)

	days = defaultdict(lambda: defaultdict(list))
	for r in receipts:
		days[str(r["at"].date())][r["farm"]].append(r)
	trend = [
		{"date": d, "rooms": {f: _summary(rs, target) for f, rs in v.items()}}
		for d, v in sorted(days.items())
	]

	by_variety = defaultdict(list)
	for r in receipts:
		by_variety[r["variety"] or ""].append(r)
	waiting_ids = {id(r) for r in waiting}
	varieties = sorted(
		(
			{
				"variety": v or "No variety",
				**_summary(rs, target),
				"stems": sum(r["stems"] for r in rs),
				"waiting": sum(1 for r in rs if id(r) in waiting_ids),
			}
			for v, rs in by_variety.items()
		),
		key=lambda x: -x["received"],
	)

	# per greenhouse: buckets harvested there, received at the farm from the harvest, and shelved
	from_harvest = defaultdict(list)
	for r in receipts:
		if r["source"] == "Receiving":
			from_harvest[r["greenhouse"]].append(r)
	greenhouses = []
	for gh in sorted(set(harvested_gh) | set(from_harvest), key=lambda g: (not g, g)):
		if a["greenhouses"] and gh not in a["greenhouses"]:
			continue
		rs = from_harvest.get(gh, [])
		farm, n = harvested_gh.get(gh, (rs[0]["farm"] if rs else "", 0))
		greenhouses.append(
			{
				"greenhouse": gh or "No greenhouse",
				"farm": farm or "",
				"harvested": n,
				**_summary(rs, target),
				"received_pct": _pct(len(rs), n),
				"waiting": sum(1 for r in rs if id(r) in waiting_ids),
			}
		)

	return {
		"success": True,
		"target_minutes": target,
		"requested": _requested(a, farms, target),
		"varieties": varieties,
		"totals": {
			**_summary(receipts, target),
			"waiting": len(waiting),
			"moved": len(moved),
			"moved_as": dict(
				sorted(
					(
						(k, sum(1 for r in moved if r["moved_as"] == k))
						for k in {r["moved_as"] for r in moved}
					),
					key=lambda x: -x[1],
				)
			),
			"harvested": total_harvested,
			"shelved_buckets": total_shelved,
			"called": sum(x["called"] for x in rooms),
			"missing": len(missing),
			"already_issued": len(reported) - len(missing),
			"missing_pct": _pct(len(missing), sum(x["called"] for x in rooms)),
			"shelvers": len([s for s in shelvers if s["user"]]),
		},
		"rooms": rooms,
		"greenhouses": greenhouses,
		"greenhouse_options": sorted(g for g in harvested_gh if g),
		"shelvers": shelvers,
		"trend": trend,
		"waiting": [
			{
				"bucket": r["bucket"],
				"farm": r["farm"],
				"variety": r["variety"],
				"stems": r["stems"],
				"source": "From farm" if r["source"] == "Remote Transfers" else "From harvest",
				"received_at": str(r["at"]),
				"received_by": names.get(r["received_by"]) or r["received_by"],
				"hours": round((now - r["at"]).total_seconds() / 3600, 1),
			}
			for r in sorted(waiting, key=lambda r: r["at"])[:ROW_LIMIT]
		],
		"moved": [
			{
				"bucket": r["bucket"],
				"farm": r["farm"],
				"variety": r["variety"],
				"stems": r["stems"],
				"received_at": str(r["at"]),
				"received_by": names.get(r["received_by"]) or r["received_by"],
				"moved_as": r["moved_as"],
				"moved_at": str(r["moved_at"]) if r["moved_at"] else "",
			}
			for r in sorted(moved, key=lambda r: r["at"])[:ROW_LIMIT]
		],
		"missing": [
			{
				"bucket": m.bucket,
				"farm": m.farm,
				"shelf": m.expected_shelf,
				"variety": m.variety,
				"stems": flt(m.stems),
				"reported_by": names.get(m.reported_by) or m.reported_by,
				"reported_at": str(m.reported_at) if m.reported_at else "",
				"status": "Already issued" if m.issued else m.status,
				"orders": ", ".join(m.orders),
				"issued": m.issued,
			}
			for m in reported[:ROW_LIMIT]
		],
		"farms": sorted(
			f for f in {r["farm"] for r in receipts} | set(called) | {m.farm for m in missing} if f
		),
	}


def _requested(a, farms, target):
	"""The buckets requested from the remote farms for the orders delivering from_date..to_date, each with its
	arrival at its order's sales farm and first shelving there after it; per sales farm and in total."""
	from upande_packhouse.api.remote_transfer.bucket_logistics import (
		BKT,
		FARM_EXPR,
		REACHED_SHELVED,
		REACHED_TRANSIT,
		REACHED_TROLLEY,
		transfer_cond,
	)
	from upande_packhouse.api.remote_transfer.transfer_scheduling import not_at_hub_sql, opl_hub_sql

	rows = frappe.db.sql(
		"SELECT "
		+ BKT
		+ " AS bucket, "
		+ FARM_EXPR
		+ " AS from_farm, MAX("
		+ opl_hub_sql()
		+ ") AS hub, so.delivery_date AS delivery_date,"
		" GROUP_CONCAT(DISTINCT pli.item_code ORDER BY pli.item_code SEPARATOR ', ') AS variety,"
		" IFNULL(SUM(pli.stock_qty), 0) AS stems,"
		" GROUP_CONCAT(DISTINCT COALESCE(NULLIF(opl.order_name, ''), opl.name) ORDER BY 1 SEPARATOR ', ') AS orders,"
		" MIN(pli.creation) AS requested_at, "
		+ ("MIN(pli.arrived_at)" if frappe.db.has_column("Pick List Item", "arrived_at") else "NULL")
		+ " AS scanned_at,"
		" MAX(" + REACHED_SHELVED + ") AS reached_shelved, MAX(" + REACHED_TRANSIT + ") AS reached_transit,"
		" MAX(" + REACHED_TROLLEY + ") AS reached_trolley, MAX(IFNULL(pli.not_found, 0)) AS not_found"
		" FROM `tabPick List Item` pli"
		" JOIN `tabOrder Pick List` opl ON opl.name = pli.parent"
		" JOIN `tabSales Order` so ON so.name = opl.sales_order"
		" WHERE opl.docstatus < 2 AND pli.parenttype = 'Order Pick List'"
		" AND so.delivery_date BETWEEN %(f)s AND %(t)s AND "
		+ transfer_cond()
		+ " AND "
		+ not_at_hub_sql(FARM_EXPR)
		+ " GROUP BY 1, 2, 4",
		{"f": a["from_date"], "t": a["to_date"]},
		as_dict=True,
	)
	rows = [r for r in rows if r.bucket and (farms is None or r.hub in farms)]
	if not rows:
		return {"totals": _requested_summary([], target), "farms": [], "rows": []}
	ids = sorted({r.bucket.upper() for r in rows})
	lo = min(get_datetime(r.requested_at) for r in rows) - timedelta(days=1)
	arrivals, trucks, shelved = defaultdict(list), defaultdict(list), defaultdict(list)
	for i in range(0, len(ids), CHUNK):
		chunk = tuple(ids[i : i + CHUNK])
		for b, farm, at in frappe.db.sql(
			"""SELECT UPPER(se.custom_bucket_id), TRIM(SUBSTRING_INDEX(sed.t_warehouse, %(cs)s, 1)),
			       TIMESTAMP(se.posting_date, se.posting_time)
			FROM `tabStock Entry` se JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
			WHERE se.docstatus = 1 AND se.stock_entry_type = 'Remote Transfers' AND se.custom_bucket_id IN %(b)s
			  AND se.posting_date >= %(lo)s AND sed.t_warehouse LIKE %(like)s""",
			{"b": chunk, "lo": lo.date(), "cs": COLD_STORE, "like": "%" + COLD_STORE + "%"},
		):
			arrivals[(b, farm)].append(at)
		for b, at in frappe.db.sql(
			"""SELECT UPPER(tb.bucket), t.arrived_at FROM `tabBucket Request Trip Bucket` tb
			JOIN `tabBucket Request Trip` t ON t.name = tb.parent
			WHERE tb.bucket IN %(b)s AND t.arrived_at >= %(lo)s""",
			{"b": chunk, "lo": lo},
		):
			trucks[b].append(at)
		for b, farm, at, by in frappe.db.sql(
			"""SELECT UPPER(bucket_id), farm, shelved_on, shelved_by FROM `tabShelving Log`
			WHERE bucket_id IN %(b)s AND shelved_on >= %(lo)s""",
			{"b": chunk, "lo": lo},
		):
			shelved[(b, farm)].append((at, by))
		for b, farm, at, by in frappe.db.sql(
			"""SELECT UPPER(si.bucket_id), sh.farm, si.date_added, si.owner FROM `tabShelf Item` si
			JOIN `tabShelf` sh ON sh.name = si.parent
			WHERE si.parenttype = 'Shelf' AND si.bucket_id IN %(b)s AND si.date_added >= %(lo)s""",
			{"b": chunk, "lo": lo},
		):
			shelved[(b, farm)].append((at, by))
	out = []
	for r in rows:
		k, req = r.bucket.upper(), get_datetime(r.requested_at)
		# arrival at the sales farm: the bucket scanned off its trolley there, else its truck's arrival, else its
		# arrival stock entry. Only the scan times the shelving: a trip is stamped arrived when its first bucket is
		# shelved, and the arrival entry is posted with the shelving.
		posted = next((t for t in sorted(arrivals.get((k, r.hub), [])) if t >= req - EARLY), None)
		truck = next((t for t in sorted(trucks.get(k, [])) if t >= req - EARLY), None)
		scanned = get_datetime(r.scanned_at) if r.scanned_at else None
		arrived = scanned or truck or posted
		timed_from = scanned
		since = req - EARLY
		shelf = next(
			(x for x in sorted(shelved.get((k, r.hub), []), key=lambda x: x[0]) if x[0] >= since), None
		)
		is_shelved = bool(shelf) or bool(r.reached_shelved)
		# a bucket shelved with no arrival scan gets its arrival stamped as it is shelved: only a scan made before the
		# shelving (SCAN_GAP) is one
		scan_first = bool(shelf and timed_from and timed_from < shelf[0] - SCAN_GAP)
		minutes = int((shelf[0] - timed_from).total_seconds() // 60) if scan_first else None
		if r.not_found and not is_shelved:
			status = "Not found"
		elif is_shelved:
			status = "Shelved"
		elif arrived:
			status = "Arrived, not shelved"
		elif r.reached_transit or r.reached_trolley:
			status = "On the way"
		else:
			status = "At the farm"
		out.append(
			{
				"bucket": r.bucket,
				"from_farm": r.from_farm or "",
				"farm": r.hub or "",
				"variety": r.variety,
				"stems": flt(r.stems),
				"orders": r.orders,
				"delivery_date": str(r.delivery_date),
				"requested_at": str(req),
				"arrived_at": str(arrived) if arrived else "",
				"shelved_at": str(shelf[0]) if shelf else "",
				"shelved_by": shelf[1] if shelf else "",
				"minutes": minutes,
				"scanned": scan_first,
				"status": status,
			}
		)
	names = _names({x["shelved_by"] for x in out if x["shelved_by"]})
	for x in out:
		x["shelved_by"] = names.get(x["shelved_by"]) or x["shelved_by"]
	by_farm = defaultdict(list)
	for x in out:
		by_farm[x["farm"]].append(x)
	return {
		"totals": _requested_summary(out, target),
		"farms": sorted(
			({"farm": f or "No farm", **_requested_summary(xs, target)} for f, xs in by_farm.items()),
			key=lambda x: -x["requested"],
		),
		"rows": sorted(
			out, key=lambda x: (x["farm"], x["status"] != "Arrived, not shelved", x["arrived_at"] or "~")
		)[:ROW_LIMIT],
	}


def _requested_summary(xs, target):
	timed = [x["minutes"] for x in xs if x["minutes"] is not None]
	arrived = sum(1 for x in xs if x["arrived_at"] or x["status"] == "Shelved")
	shelved = sum(1 for x in xs if x["status"] == "Shelved")
	on_time = sum(1 for m in timed if m <= target)
	return {
		"requested": len(xs),
		"arrived": arrived,
		"shelved": shelved,
		"shelved_pct": _pct(shelved, arrived),
		"not_shelved": sum(1 for x in xs if x["status"] == "Arrived, not shelved"),
		"to_arrive": sum(1 for x in xs if x["status"] in ("On the way", "At the farm")),
		"not_found": sum(1 for x in xs if x["status"] == "Not found"),
		"scanned": len(timed),
		"scanned_pct": _pct(len(timed), shelved),
		"on_time": on_time,
		"on_time_pct": _pct(on_time, len(timed)),
		"median_minutes": _quantile(timed, 0.5),
		"p90_minutes": _quantile(timed, 0.9),
	}


def _names(users):
	users = [u for u in users if u]
	if not users:
		return {}
	return dict(
		frappe.get_all("User", filters={"name": ["in", users]}, fields=["name", "full_name"], as_list=True)
	)
