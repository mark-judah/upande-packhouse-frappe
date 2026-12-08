# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Bucket Journey -> Bucket Dispatch: the empty buckets sent back to the farms (the quality app's Bucket Return
Dispatch), what each farm scanned in (Bucket Return Receipt), what it has used and where every bucket is now.

Per bucket sent:
  from       a return records only where it goes: the farm it was sent from is the dispatcher's farm (the farm on
             most of their stock entries), else where most of its buckets were last seen; each bucket also shows
             its last recorded place before it was sent
  received   scanned in on Bucket Return Receipt
  used       harvested into at the farm it was sent to since it was sent ("used elsewhere": at another farm)
  where now  its latest place since it was sent: on a shelf, the warehouse of its latest stock entry (cold store,
             greenhouse, packhouse store...), else at the farm, empty (received, not filled yet) or empty and not scanned in

Bucket Return / Bucket Return Item are desk-made doctypes (Upande Quality). Read only.
"""

import re
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_days, getdate, now_datetime, today

from upande_packhouse.api.v2.core import region as rgn

DOC, ITEM = "Bucket Return", "Bucket Return Item"
ROW_CAP = 5000
#: How far back to look for where a bucket was before it was sent.
FROM_LOOKBACK_DAYS = 30


def _ready():
	return frappe.db.table_exists(DOC) and frappe.db.table_exists(ITEM)


_QR = re.compile(r'"([A-Za-z0-9]+)"\s*:\s*"bucket"', re.I)


def _code(raw):
	"""A bucket id as scanned: a bare id, or the bucket QR's {"<id>": "bucket"} text."""
	raw = (raw or "").strip()
	m = _QR.search(raw)
	return (m.group(1) if m else raw).upper()


def _ts(v):
	return v.strftime("%Y-%m-%d %H:%M:%S") if v else ""


class _Names:
	def __init__(self):
		self.c = {}

	def __call__(self, user):
		if not user:
			return ""
		if user not in self.c:
			self.c[user] = frappe.db.get_value("User", user, "full_name") or user
		return self.c[user]


def _heads(date_from, date_to):
	# a site's Bucket Return may record who received only on its bucket rows
	received_by = "received_by" if frappe.db.has_column(DOC, "received_by") else "NULL AS received_by"
	# nosemgrep: frappe-sql-format-injection -- the holes are this module's doctype and column names; every value is bound
	return frappe.db.sql(
		f"""SELECT name, target_farm, vehicle, status, dispatch_datetime, dispatched_by, {received_by}
		FROM `tab{DOC}` WHERE DATE(dispatch_datetime) BETWEEN %(f)s AND %(t)s ORDER BY dispatch_datetime DESC""",
		{"f": date_from, "t": date_to},
		as_dict=True,
	)


def _items(names):
	out = defaultdict(list)
	if names:
		# nosemgrep: frappe-sql-format-injection -- the holes are this module's doctype names; every value is bound
		for i in frappe.db.sql(
			f"""SELECT parent, bucket_id, scanned_time, IFNULL(received, 0) AS received, received_time, received_by
			FROM `tab{ITEM}` WHERE parent IN %(p)s AND IFNULL(bucket_id, '') != '' ORDER BY idx""",
			{"p": tuple(names)},
			as_dict=True,
		):
			i.bucket = _code(i.bucket_id)
			out[i.parent].append(i)
	return out


def _entries(buckets, since):
	"""{BUCKET: [stock entries since `since`, oldest first]} with type, time, farm, variety and warehouses."""
	out = defaultdict(list)
	if not buckets:
		return out
	for r in frappe.db.sql(
		"""SELECT UPPER(se.custom_bucket_id) AS b, se.name, se.stock_entry_type AS t, se.creation AS at, se.farm,
		       MIN(sed.item_code) AS variety, MIN(sed.s_warehouse) AS s_wh, MIN(sed.t_warehouse) AS t_wh
		FROM `tabStock Entry` se JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.docstatus = 1 AND se.custom_bucket_id IN %(b)s AND se.creation >= %(since)s
		GROUP BY se.name ORDER BY se.creation""",
		{"b": tuple(buckets), "since": since},
		as_dict=True,
	):
		out[r.b].append(r)
	return out


def _shelves(buckets):
	"""{BUCKET: (shelf, farm, shelved at)} of the buckets on a shelf now."""
	out = {}
	if buckets:
		for b, shelf, farm, added in frappe.db.sql(
			"""SELECT UPPER(si.bucket_id), si.parent, sh.farm, si.date_added FROM `tabShelf Item` si
			LEFT JOIN `tabShelf` sh ON sh.name = si.parent
			WHERE si.bucket_id IN %(b)s AND IFNULL(si.stem_qty, 0) > 0""",
			{"b": tuple(buckets)},
		):
			out[b] = (shelf, farm or "", added)
	return out


class _WhFarm:
	"""A warehouse's farm (Warehouse > Farm), else the first word of its name (Kapkolia Packhouse Store -> Kapkolia)."""

	def __init__(self):
		self.c = None

	def __call__(self, wh):
		if not wh:
			return ""
		if self.c is None:
			self.c = (
				dict(frappe.get_all("Warehouse", fields=["name", "custom_farm"], as_list=True))
				if frappe.db.has_column("Warehouse", "custom_farm")
				else {}
			)
		return self.c.get(wh) or wh.split(" ")[0]


def _user_farms(users, since):
	"""{user: the farm on most of their stock entries since `since`}: where a dispatcher works."""
	out = {}
	users = [u for u in users if u]
	if users:
		for u, farm, _n in frappe.db.sql(
			"""SELECT owner, farm, COUNT(*) AS n FROM `tabStock Entry`
			WHERE owner IN %(u)s AND creation >= %(since)s AND docstatus = 1 AND IFNULL(farm, '') != ''
			GROUP BY owner, farm ORDER BY n DESC""",
			{"u": tuple(set(users)), "since": since},
		):
			out.setdefault(u, farm)
	return out


def _where(sent, farm, received, later, shelf):
	"""(state, place) of a bucket now, from what happened to it since it was sent to `farm`."""
	if shelf:
		return "Filled, on a shelf", f"{shelf[0]} ({shelf[1]})" if shelf[1] else shelf[0]
	if later:
		e = later[-1]
		place = e.t_wh or e.s_wh or e.farm or ""
		if e.t == "Harvesting":
			return "Filled, not received", place
		if e.t in ("Receiving", "Late Receipt"):
			return "Filled, in the cold store", place
		if e.t in (
			"Issuing From Cold Store",
			"Issue From The Cold Store",
			"Offline Issuing",
			"Packing",
			"Dispatch",
		):
			return "Filled, issued / packed", place
		if e.t == "Discard":
			return "Discarded", place
		return e.t, place
	if received:
		return "At the farm, empty", farm
	return "Empty, not scanned in", ""


def compute(date_from=None, date_to=None, farm=None, region=None, search=None, from_farm=None):
	date_to = getdate(date_to or today())
	date_from = getdate(date_from or date_to)
	empty = {"farms": [], "from_farms": [], "dispatches": [], "buckets": [], "by_farm": []}
	if not _ready():
		return date_from, date_to, empty
	heads = _heads(date_from, date_to)
	farms_all = sorted({h.target_farm for h in heads if h.target_farm})
	scope = rgn.farms_for(region=region) if region else None
	if scope is not None:
		fl = {f.lower() for f in scope}
		heads = [h for h in heads if (h.target_farm or "").lower() in fl]
	if farm:
		heads = [h for h in heads if (h.target_farm or "").lower() == farm.lower()]
	items = _items([h.name for h in heads])
	allb = {i.bucket for its in items.values() for i in its}
	since = min((h.dispatch_datetime for h in heads if h.dispatch_datetime), default=None)
	# from a month before the first dispatch: where each bucket was before it was sent
	entries = _entries(allb, add_days(since, -FROM_LOOKBACK_DAYS)) if since else {}
	wh_farm = _WhFarm()
	home = (
		_user_farms([h.dispatched_by for h in heads], add_days(since, -FROM_LOOKBACK_DAYS)) if since else {}
	)
	shelves = _shelves(allb)
	who = _Names()
	q = (search or "").strip().upper()
	dispatches, buckets = [], []
	for h in heads:
		its = items.get(h.name, [])
		sent = h.dispatch_datetime
		rows = []
		for i in its:
			history = entries.get(i.bucket, [])
			later = [e for e in history if sent and e.at >= sent]
			before = [e for e in history if sent and e.at < sent]
			last = before[-1] if before else None
			from_place = (last.t_wh or last.s_wh or "") if last else ""
			seen_farm = (wh_farm(from_place) or last.farm or "") if last else ""
			harvests = [e for e in later if e.t == "Harvesting"]
			here = [e for e in harvests if (e.farm or "").lower() == (h.target_farm or "").lower()]
			used = here[0] if here else None
			elsewhere = harvests[0] if harvests and not here else None
			shelf = shelves.get(i.bucket)
			# a shelf record from before it was sent out empty is stale: the bucket left that shelf
			if shelf and sent and shelf[2] and shelf[2] < sent:
				shelf = None
			state, place = _where(sent, h.target_farm or "", i.received, later, shelf)
			rows.append(
				{
					"dispatch": h.name,
					"farm": h.target_farm or "",
					"seen_farm": seen_farm,
					"from_place": from_place,
					"from_event": last.t if last else "",
					"from_at": _ts(last.at) if last else "",
					"vehicle": h.vehicle or "",
					"sent_at": _ts(sent),
					"sent_by": who(h.dispatched_by),
					"bucket": i.bucket,
					"received": 1 if i.received else 0,
					"received_at": _ts(i.received_time),
					"received_by": who(i.received_by),
					"used": 1 if used else 0,
					"used_at": _ts(used.at) if used else "",
					"used_variety": used.variety if used else "",
					"used_place": (used.t_wh or "") if used else "",
					"used_elsewhere": elsewhere.farm if elsewhere else "",
					"used_elsewhere_at": _ts(elsewhere.at) if elsewhere else "",
					"state": state,
					"place": place,
					"last_at": _ts(later[-1].at) if later else "",
				}
			)
		# a dispatch is scanned out at one place: the dispatcher's farm, else where most of its buckets last were
		seen = defaultdict(int)
		for r in rows:
			if r["seen_farm"]:
				seen[r["seen_farm"]] += 1
		origin = home.get(h.dispatched_by) or (max(seen, key=seen.get) if seen else "")
		for r in rows:
			r["from_farm"] = origin
		if from_farm and origin.lower() != from_farm.lower():
			continue
		if q and not (
			q in h.name.upper()
			or q in (h.target_farm or "").upper()
			or q in (h.vehicle or "").upper()
			or any(q in r["bucket"] for r in rows)
		):
			continue
		got = [r for r in rows if r["received"]]
		last_in = max((r["received_at"] for r in got if r["received_at"]), default="")
		dispatches.append(
			{
				"name": h.name,
				"farm": h.target_farm or "",
				"from_farm": origin,
				"vehicle": h.vehicle or "",
				"status": h.status or "",
				"sent_at": _ts(sent),
				"sent_by": who(h.dispatched_by),
				"sent": len(rows),
				"received": len(got),
				"received_at": last_in,
				"received_by": who(h.received_by)
				or next((r["received_by"] for r in got if r["received_by"]), ""),
				"used": sum(r["used"] for r in rows),
				"not_used": sum(1 for r in rows if not r["used"]),
				"not_received": sum(1 for r in rows if not r["received"]),
			}
		)
		buckets += rows
	by = {}
	for r in buckets:
		f = by.setdefault(
			r["farm"],
			{
				"farm": r["farm"],
				"dispatches": set(),
				"sent": 0,
				"received": 0,
				"used": 0,
				"used_elsewhere": 0,
				"not_used": 0,
				"not_received": 0,
				"states": defaultdict(int),
				"from": defaultdict(int),
			},
		)
		f["dispatches"].add(r["dispatch"])
		f["sent"] += 1
		f["received"] += r["received"]
		f["used"] += r["used"]
		f["used_elsewhere"] += 1 if r["used_elsewhere"] else 0
		f["not_used"] += 0 if r["used"] else 1
		f["not_received"] += 0 if r["received"] else 1
		f["states"][r["state"]] += 1
		f["from"][r["from_farm"] or "Unknown"] += 1
	by_farm = [
		{**f, "dispatches": len(f["dispatches"]), "states": dict(f["states"]), "from": dict(f["from"])}
		for f in sorted(by.values(), key=lambda x: -x["sent"])
	]
	return (
		date_from,
		date_to,
		{
			"farms": farms_all,
			"from_farms": sorted({r["from_farm"] for r in buckets if r["from_farm"]}),
			"dispatches": dispatches,
			"buckets": buckets,
			"by_farm": by_farm,
		},
	)


@frappe.whitelist()
def get_bucket_dispatch(
	date_from: str | None = None,
	date_to: str | None = None,
	farm: str | None = None,
	region: str | None = None,
	search: str | None = None,
	from_farm: str | None = None,
):
	"""Empty buckets sent to the farms between two dates (default today): per farm, per dispatch and per
	bucket -- received, used at the farm, and where each bucket is now."""
	if _ready():
		frappe.has_permission(DOC, "read", throw=True)
	f, t, d = compute(date_from, date_to, farm, region, search, from_farm)
	b = d["buckets"]
	states = defaultdict(int)
	for r in b:
		states[r["state"]] += 1
	return {
		"ready": _ready(),
		"date_from": str(f),
		"date_to": str(t),
		"farms": d["farms"],
		"from_farms": d["from_farms"],
		"by_farm": d["by_farm"],
		"dispatches": d["dispatches"],
		"buckets": b[:ROW_CAP],
		"truncated": len(b) > ROW_CAP,
		"states": dict(states),
		"kpi": {
			"dispatches": len(d["dispatches"]),
			"sent": len(b),
			"received": sum(r["received"] for r in b),
			"used": sum(r["used"] for r in b),
			"not_used": sum(1 for r in b if not r["used"]),
			"not_received": sum(1 for r in b if not r["received"]),
			"used_elsewhere": sum(1 for r in b if r["used_elsewhere"]),
		},
		"now_ts": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
	}


@frappe.whitelist()
def get_bucket_return(name: str):
	"""One dispatch: its buckets, each received or not, used or not and where it is now."""
	if not _ready():
		frappe.throw(_("Bucket Return is not set up on this site."))
	doc = frappe.get_doc(DOC, name)
	doc.check_permission("read")
	day = getdate(doc.get("dispatch_datetime") or today())
	_f, _t, d = compute(day, day, doc.get("target_farm"))
	rows = [r for r in d["buckets"] if r["dispatch"] == doc.name]
	head = next((x for x in d["dispatches"] if x["name"] == doc.name), {"name": doc.name})
	head["remarks"] = doc.get("remarks") or ""
	return {"head": head, "buckets": rows}
