# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Buckets arriving at the sales farm (Kapkolia), on the quality app's Bucket Transfers page:
#   1. the trolley off the truck is scanned -- `trolley_buckets` lists its buckets still on
#      their way and those already in;
#   2. each bucket on it is scanned -- `mark_bucket_arrived` records that bucket "Arrived at
#      packhouse" then (its pick rows' arrived_at / arrived_by, through log_transfer_event).
# Shelving stays its own step: the pick rows' flags are not changed here, and the trip is
# stamped arrived when its first bucket is shelved, as before.

import frappe
from frappe import _
from frappe.utils import add_days, cint, today

from upande_packhouse.api.remote_transfer import transfer_scheduling as ts

ARRIVED = "Arrived at packhouse"


def _trolley_rows(trolley_id, include_shelved=False):
	"""This cycle's pick rows on `trolley_id` still on their way: loaded on the trolley or
	the truck, not shelved, issued or reported not found. A trolley id is reused, so only
	rows loaded within the trip lookback count."""
	since = add_days(today(), -ts.TRIP_LOOKBACK_DAYS)
	stamp = (
		"COALESCE(pli.loaded_in_trolley_at, pli.modified)"
		if frappe.db.has_column("Pick List Item", "loaded_in_trolley_at")
		else "pli.modified"
	)
	# a trolley reopened shows its shelved buckets too; a bucket is scanned in only while on its way
	shelved_ok = "pli.shelved = 1" if include_shelved else "0"
	shelved_in = "(0, 1)" if include_shelved else "(0)"
	arrived = "pli.arrived_at" if frappe.db.has_column("Pick List Item", "arrived_at") else "NULL"
	# nosemgrep: frappe-sql-format-injection -- the holes are this function's fixed SQL fragments; every value is bound
	return frappe.db.sql(
		f"""SELECT pli.name, pli.parent, pli.bucket, pli.transit_truck, pli.item_code, pli.stem_length,
		       pli.stock_qty, {arrived} AS arrived_at, opl.order_name, opl.customer,
		       IFNULL(pli.shelved, 0) AS shelved, COALESCE(NULLIF(pli.farm, ''),
		         SUBSTRING_INDEX(COALESCE(NULLIF(pli.source_warehouse, ''), pli.warehouse), ' ', 1)) AS from_farm
		FROM `tabPick List Item` pli
		JOIN `tabOrder Pick List` opl ON opl.name = pli.parent AND opl.docstatus < 2
		WHERE pli.parenttype = 'Order Pick List' AND UPPER(TRIM(pli.trolley_id)) = UPPER(TRIM(%(t)s))
		  AND (pli.loaded_in_trolley = 1 OR pli.in_transit = 1 OR {shelved_ok})
		  AND IFNULL(pli.shelved, 0) IN {shelved_in} AND IFNULL(pli.issued, 0) = 0 AND IFNULL(pli.not_found, 0) = 0
		  AND IFNULL(pli.bucket, '') != '' AND {stamp} >= %(since)s
		ORDER BY pli.parent, pli.bucket""",
		{"t": trolley_id, "since": since},
		as_dict=True,
	)


def _arrived_event(bucket, opl):
	return frappe.db.exists(
		"Bucket Transfer Event",
		{
			"bucket": bucket,
			"order_pick_list": opl,
			"stage": ARRIVED,
			"outcome": "Done",
			"creation": (">=", add_days(today(), -ts.TRIP_LOOKBACK_DAYS)),
		},
	)


def _schedule(opls):
	"""{opl: (team, sequence)} from each pick list's latest Packhouse Schedule."""
	if not opls:
		return {}
	out = {}
	for r in frappe.db.sql(
		"""SELECT pso.order_pick_list, ps.team, pso.sequence FROM `tabPackhouse Schedule Order` pso
		JOIN `tabPackhouse Schedule` ps ON ps.name = pso.parent
		WHERE pso.order_pick_list IN %(o)s ORDER BY ps.schedule_date ASC, ps.modified ASC""",
		{"o": tuple(opls)},
		as_dict=True,
	):
		out[r.order_pick_list] = (r.team or "", int(r.sequence or 0))
	return out


def _teams(buckets):
	"""The trolley's buckets per packing team, each team in its packing sequence; unscheduled last."""
	teams = {}
	for b in buckets:
		teams.setdefault(b["team"] or "", []).append(b)
	out = []
	for team, bs in teams.items():
		bs.sort(key=lambda b: (b["sequence"] or 10**6, (b["orders"] or [""])[0], b["arrived"], b["bucket"]))
		out.append(
			{
				"team": team,
				"buckets": bs,
				"total": len(bs),
				"arrived": sum(1 for b in bs if b["arrived"]),
			}
		)
	out.sort(key=lambda t: (not t["team"], t["team"]))
	return out


def _buckets(rows):
	"""One entry per physical bucket on the trolley: its orders, variety, stems, arrived or not."""
	sched = _schedule(list({r.parent for r in rows}))
	out = {}
	for r in rows:
		b = out.setdefault(
			r.bucket.upper(),
			{
				"bucket": r.bucket,
				"orders": [],
				"variety": r.item_code,
				"stem_length": r.stem_length,
				"stems": 0.0,
				"truck": r.transit_truck or "",
				"arrived": False,
				"team": "",
				"sequence": 0,
				"farm": r.from_farm or "",
				"shelved": False,
			},
		)
		if r.shelved:
			b["shelved"] = b["arrived"] = True
		team, seq = sched.get(r.parent, ("", 0))
		if seq and (not b["sequence"] or seq < b["sequence"]):
			b["team"], b["sequence"] = team, seq
		elif team and not b["team"]:
			b["team"] = team
		if r.order_name or r.parent not in b["orders"]:
			label = r.order_name or r.parent
			if label not in b["orders"]:
				b["orders"].append(label)
		b["stems"] += float(r.stock_qty or 0)
		if r.arrived_at or _arrived_event(r.bucket, r.parent):
			b["arrived"] = True
	return sorted(out.values(), key=lambda b: (b["arrived"], b["bucket"]))


def _farms(buckets):
	return sorted({b["farm"] for b in buckets if b["farm"]})


def _trolley(trolley_id, include_shelved=False):
	trolley_id = (trolley_id or "").strip()
	if not trolley_id:
		frappe.throw(_("Scan a trolley."))
	rows = _trolley_rows(trolley_id, include_shelved)
	if not rows:
		frappe.throw(_("Trolley {0} has no bucket on its way.").format(trolley_id))
	return trolley_id, rows


@frappe.whitelist(methods=["GET", "POST"])
def trolley_buckets(trolley_id: str):
	"""Step 1: the trolley scanned off the truck -- its buckets, those still to scan first."""
	trolley_id, rows = _trolley(trolley_id, include_shelved=True)
	buckets = _buckets(rows)
	return {
		"trolley": trolley_id,
		"farms": _farms(buckets),
		"buckets": buckets,
		"teams": _teams(buckets),
		"total": len(buckets),
		"arrived": sum(1 for b in buckets if b["arrived"]),
	}


def _arrive(rows, trolley_id, farm):
	"""Log "Arrived at packhouse" for each (bucket, order) of `rows` not logged yet. Returns
	(the pick lists touched, how many were logged)."""
	logged, opls = 0, set()
	for (bucket, opl), r in {(x.bucket.upper(), x.parent): x for x in rows}.items():
		opls.add(opl)
		if _arrived_event(r.bucket, opl):
			continue
		ts.log_transfer_event(
			r.bucket,
			ARRIVED,
			opl=opl,
			farm=farm or ts.opl_hub(opl) or None,
			vehicle=r.transit_truck or None,
			details="Trolley {0}".format(trolley_id),
		)
		logged += 1
	return opls, logged


def submit_arrived(opls):
	"""Draft pick lists whose every bucket is at the sales farm now -- arrived counts, shelving
	is still needed before issuing -- are submitted. Never fails the scan. Returns the submitted."""
	from upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation import (
		opl_submit_blockers,
	)

	done = []
	for name in sorted(opls or []):
		if frappe.db.get_value("Order Pick List", name, "docstatus") != 0:
			continue
		try:
			opl = frappe.get_doc("Order Pick List", name)
			if opl_submit_blockers(opl):
				continue
			opl.flags.ignore_permissions = True
			opl.flags.ignore_links = True
			opl.submit()
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- one pick list at a time
			done.append(name)
		except Exception:
			frappe.db.rollback()
			frappe.clear_last_message()
			frappe.log_error(
				title="Trolley arrival: submit failed", message=f"opl={name}\n{frappe.get_traceback()}"
			)
	return done


def _reply(trolley_id, message, **extra):
	buckets = _buckets(_trolley_rows(trolley_id, include_shelved=True))
	return {
		"trolley": trolley_id,
		"farms": _farms(buckets),
		"buckets": buckets,
		"teams": _teams(buckets),
		"total": len(buckets),
		"arrived": sum(1 for b in buckets if b["arrived"]),
		"message": message,
		**extra,
	}


@frappe.whitelist(methods=["POST"])
def count_trolley(trolley_id: str, count: int, farm: str | None = None, bucket: str | None = None):
	"""Step 2a: how many buckets QC received physically off `trolley_id`, against how many the
	farm loaded onto it.
	- Fewer received: each received bucket is scanned (step 2b, mark_bucket_arrived).
	- All received: one bucket off the trolley is scanned to confirm (`bucket`), and then every
	  one has arrived. Without `bucket` the reply asks for it.
	Either way the pick lists whose buckets are all in are submitted."""
	trolley_id, rows = _trolley(trolley_id)
	count = cint(count)
	todo = [b for b in _buckets(rows) if not b["arrived"]]
	if count < 0 or count > len(todo):
		frappe.throw(
			_(
				"Trolley {0} was loaded with {1} bucket(s) still to come in; {2} received is more. Check the count."
			).format(trolley_id, len(todo), count)
		)
	if count < len(todo):
		return _reply(
			trolley_id,
			_("{0} of {1} received: scan each received bucket.").format(count, len(todo)),
			scan=True,
			confirm=False,
			counted=count,
			expected=len(todo),
		)
	want = (bucket or "").strip().upper()
	if not want:
		return _reply(
			trolley_id,
			_("All {0} received: scan one bucket off the trolley to confirm.").format(len(todo)),
			scan=False,
			confirm=True,
			counted=count,
			expected=len(todo),
		)
	if not any(r.bucket.upper() == want for r in rows):
		frappe.throw(_("Bucket {0} is not on trolley {1}.").format(bucket, trolley_id))
	opls, _logged = _arrive(rows, trolley_id, farm)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- a scan from the app, applied at once
	submitted = submit_arrived(opls)
	return _reply(
		trolley_id,
		_("All {0} bucket(s) on {1} received. Shelve them next.").format(len(todo), trolley_id),
		scan=False,
		confirm=False,
		counted=count,
		expected=len(todo),
		submitted=submitted,
	)


@frappe.whitelist(methods=["POST"])
def mark_bucket_arrived(trolley_id: str, bucket: str, farm: str | None = None):
	"""Step 2b: a bucket off `trolley_id` scanned in at `farm` (the scanning station; else its
	order's sales farm): it has arrived now. A bucket already in is answered, not logged twice."""
	trolley_id, rows = _trolley(trolley_id)
	want = (bucket or "").strip().upper()
	if not want:
		frappe.throw(_("Scan a bucket."))
	mine = [r for r in rows if r.bucket.upper() == want]
	if not mine:
		if any(r.bucket.upper() == want for r in _trolley_rows(trolley_id, include_shelved=True)):
			frappe.throw(_("Bucket {0} is already in and shelved.").format(bucket))
		frappe.throw(_("Bucket {0} is not on trolley {1}.").format(bucket, trolley_id))
	frappe.db.sql("SELECT name FROM `tabBucket QR Code` WHERE name = %s FOR UPDATE", mine[0].bucket)
	opls, logged = _arrive(mine, trolley_id, farm)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- a scan from the app, applied at once
	submitted = submit_arrived(opls)
	reply = _reply(trolley_id, "", bucket=mine[0].bucket, already=not logged, submitted=submitted)
	reply["message"] = (
		_("{0} was already in.").format(mine[0].bucket)
		if not logged
		else _("{0} arrived ({1}/{2} on trolley {3}).").format(
			mine[0].bucket, reply["arrived"], reply["total"], trolley_id
		)
	)
	return reply


@frappe.whitelist(methods=["GET", "POST"])
def received_trolleys(farm: str | None = None, date: str | None = None):
	"""The trolleys with a bucket scanned in on `date` (default today) -- at `farm` when given --
	newest first: where they came from, how many of their buckets are in, when."""
	day = date or today()
	filters = {
		"stage": ARRIVED,
		"outcome": "Done",
		"details": ["like", "Trolley %"],
		"creation": ["between", [day + " 00:00:00", day + " 23:59:59.999999"]],
	}
	if farm:
		filters["farm"] = farm
	seen = {}
	for e in frappe.get_all(
		"Bucket Transfer Event", filters=filters, fields=["details", "creation"], order_by="creation desc"
	):
		t = (e.details or "")[len("Trolley ") :].strip()
		if t and t.upper() not in {k.upper() for k in seen}:
			seen[t] = e.creation
	out = []
	for t, last in seen.items():
		rows = _trolley_rows(t, include_shelved=True)
		buckets = _buckets(rows) if rows else []
		out.append(
			{
				"trolley": t,
				"farms": _farms(buckets),
				"total": len(buckets),
				"arrived": sum(1 for b in buckets if b["arrived"]),
				"last_scan": str(last),
			}
		)
	return {"date": day, "trolleys": out}
