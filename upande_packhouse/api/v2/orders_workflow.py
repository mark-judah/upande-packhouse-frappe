# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Orders & Workflow v2 (www/packhouse-dashboard-v2.html).

The old "Packhouse Workflow" and "Order Summary" pages merged into one. The unit
is an ITEM: one Sales Order line on one Order Pick List (a line with no pick
list is one item on its own), named "<order name> · <variety> · <length> · <OPL>".
Items are grouped by packing team (default) or by customer; both groupings
partition the same items, so totals are identical between views.

Numbers (stems unless the key says *_boxes):
  picked / issued / planned   per (pick list, line): Pick List Item.stock_qty,
                              issued = issued OR issued_offline, Packing Guide stems
  ordered / confirmed / allocated / packed / staged / loaded / dispatched
                              per line from pipeline.attach_pipeline; a line on
                              several pick lists carries them on its first in-scope
                              pick list only (0 on the others), so sums stay exact
  planned / complete / staged / loaded boxes   per pick list, counted once per
                              distinct pick list in a group
  boxes (ordered)            boxes.order_boxes over each order's primary items (KPI only)
Roll-ups are sums of items on the server; KPI = sum of sections = sum of items.

Date meaning: Sales Order delivery_date (README rule 4); submitted orders.
Farm / region: the SALES farm that packs the row -- its team's sales farm (the pick list's team, else the
team Allocation Planning gave the line), else the order's processing sales farm, else the ORDER's farm
(region.order_farm_sql: Sales Order.farm, custom_farm, else Order Pick List.farm). A Chepsito team packing a
Kapkolia order is Chepsito's. Rows with no farm anywhere drop out while a farm/region filter is on. The pick
list farm (Pick List Item origin) is shown per row as "origin_farm" only. Team: the pick list's team; unallocated lines drop out while a
team is chosen. The pipeline is attached to every line of the date range
first and the filters applied afterwards, so a Delivery Note row without
so_detail is attributed the same way whatever the filters are.
"""

from collections import defaultdict
from typing import Any

import frappe
from frappe.utils import getdate, today

from upande_packhouse import quality_b
from upande_packhouse.api.v2.core import boxes as bx
from upande_packhouse.api.v2.core import pipeline
from upande_packhouse.api.v2.core import region as region_mod
from upande_packhouse.api.v2.core import rose as rose_mod
from upande_packhouse.api.v2.core.units import line_kind

NO_TEAM = "No team"
NOT_ALLOCATED = "Not allocated"

STEM_MEASURES = (
	"ordered_stems",
	"to_deliver_stems",
	"confirmed_stems",
	"allocated_stems",
	"picked_stems",
	"issued_stems",
	"planned_stems",
	"packed_stems",
	"precooled_stems",
	"staged_stems",
	"loaded_stems",
	"dispatched_stems",
)

# One word per stage and state from core.pipeline.stage_word (a stage is
# "Loaded" only when ALL its stems are; otherwise "Loading"). The item stage is
# the furthest stage with any stems, plus whether that stage is complete.
STAGE_LABEL = {
	"notalloc": "Not allocated",
	# a draft pick list: its buckets still coming from a remote farm, or not every box allocated yet
	"awaiting": "Waiting transfer",
	"allocating": "Part allocated",
	"to_issue": "Ready to issue",
	"issuing": pipeline.stage_word("issued", "partial"),
	"to_pack": "To pack",  # fully issued, nothing packed yet
	"packing": pipeline.stage_word("packed", "partial"),
	"packed": pipeline.stage_word("packed", "done"),
	"precooling": pipeline.stage_word("precooling", "partial"),
	"precooled": pipeline.stage_word("precooling", "done"),
	"staging": pipeline.stage_word("staged", "partial"),
	"staged": pipeline.stage_word("staged", "done"),
	"loading": pipeline.stage_word("loaded", "partial"),
	"loaded": pipeline.stage_word("loaded", "done"),
	"dispatching": pipeline.stage_word("dispatched", "partial"),
	"dispatched": pipeline.stage_word("dispatched", "done"),
	"invoiced": "Invoiced",
}
# Stage tabs on the page (Order Summary's buckets) -> the row stages they hold.
BUCKETS = {
	"notalloc": ("notalloc",),
	"issue": ("awaiting", "allocating", "to_issue", "issuing"),
	"pack": ("to_pack", "packing"),
	"packed": ("packed",),
	"staged": ("staging", "staged"),
	"precooling": ("precooling", "precooled"),
	"loaded": ("loading", "loaded"),
	"dispatched": ("dispatching", "dispatched"),
	"invoiced": ("invoiced",),
}
# Stages from "packed" onward: the stems have been packed (used by the late flags).
PACKED_OR_BEYOND = (
	"packed", "staging", "staged", "precooling", "precooled", "loading", "loaded",
	"dispatching", "dispatched", "invoiced",
)  # fmt: skip


def _num(v):
	try:
		return float(v or 0)
	except (TypeError, ValueError):
		return 0.0


def _pct(num, den):
	return round(num * 100.0 / den, 1) if den else None


def _s(v):
	return (v or "").strip() if isinstance(v, str) else (v or "")


# ---------------------------------------------------------------- filters


def _doc_orders(sales_order=None, delivery_note=None, sales_invoice=None):
	"""Sales Orders a document filter points at, or None when no document filter."""
	sets = []
	if sales_order:
		sets.append({sales_order})
	if delivery_note:
		sets.append(
			set(
				frappe.db.sql_list(
					"""SELECT DISTINCT against_sales_order FROM `tabDelivery Note Item`
				   WHERE parent = %s AND IFNULL(against_sales_order, '') != ''""",
					delivery_note,
				)
			)
		)
	if sales_invoice:
		sos = set(
			frappe.db.sql_list(
				"""SELECT sales_order FROM `tabSales Invoice Item`
			   WHERE parent = %(si)s AND IFNULL(sales_order, '') != ''
			   UNION
			   SELECT dni.against_sales_order FROM `tabSales Invoice Item` sii
			   INNER JOIN `tabDelivery Note Item` dni ON dni.parent = sii.delivery_note
			   WHERE sii.parent = %(si)s AND IFNULL(dni.against_sales_order, '') != ''
			   UNION
			   SELECT custom_so FROM `tabSales Invoice`
			   WHERE name = %(si)s AND IFNULL(custom_so, '') != ''""",
				{"si": sales_invoice},
			)
		)
		sets.append(sos)
	if not sets:
		return None
	out = sets[0]
	for s in sets[1:]:
		out = out & s
	return out


def _opl_farms(opls):
	"""{opl: set(farms)} -- Order Pick List.farm, else its Pick List Item farms."""
	out = {}
	missing = []
	for name, o in opls.items():
		if o.get("farm"):
			out[name] = {o.farm}
		else:
			missing.append(name)
	if missing:
		for r in frappe.db.sql(
			"""SELECT DISTINCT parent, farm FROM `tabPick List Item`
			   WHERE parent IN %(o)s AND IFNULL(farm, '') != ''""",
			{"o": tuple(missing)},
			as_dict=True,
		):
			out.setdefault(r.parent, set()).add(r.farm)
	return out


def _pairs(opl_names):
	"""{(opl, soi): {picked, issued, planned}} -- pipeline steps 4/5 kept per pair."""
	out = defaultdict(
		lambda: {
			"picked_stems": 0.0,
			"ready_issue_stems": 0.0,
			"issued_stems": 0.0,
			"ready_pack_stems": 0.0,
			"waiting_stems": 0.0,
			"not_found_stems": 0.0,
			"planned_stems": 0.0,
			"buckets": 0,
		}
	)
	if not opl_names:
		return out
	# ready to issue: the bucket is at the sales farm (shelved there, or never needed a transfer), or already
	# issued; ready to pack: issued on a pick list released to packing (submitted)
	for r in frappe.db.sql(
		"""SELECT p.parent AS opl, p.sales_order_item AS soi, SUM(p.stock_qty) AS picked,
		          SUM(CASE WHEN p.issued = 1 OR p.issued_offline = 1 THEN p.stock_qty ELSE 0 END) AS issued,
		          SUM(CASE WHEN p.issued = 1 OR p.issued_offline = 1 OR IFNULL(p.custom_ready_for_packing, 0) = 1
		                   OR (IFNULL(p.awaiting_transfer, 0) = 0 AND IFNULL(p.in_transit, 0) = 0
		                       AND IFNULL(p.loaded_in_trolley, 0) = 0 AND IFNULL(p.not_found, 0) = 0)
		              THEN p.stock_qty ELSE 0 END) AS ready_issue,
		          SUM(CASE WHEN (p.issued = 1 OR p.issued_offline = 1) AND o.docstatus = 1
		              THEN p.stock_qty ELSE 0 END) AS ready_pack,
		          SUM(CASE WHEN IFNULL(p.issued, 0) = 0 AND IFNULL(p.issued_offline, 0) = 0
		                   AND IFNULL(p.not_found, 0) = 0 AND IFNULL(p.custom_ready_for_packing, 0) = 0
		                   AND (IFNULL(p.awaiting_transfer, 0) = 1 OR IFNULL(p.in_transit, 0) = 1
		                        OR IFNULL(p.loaded_in_trolley, 0) = 1)
		              THEN p.stock_qty ELSE 0 END) AS waiting,
		          SUM(CASE WHEN IFNULL(p.not_found, 0) = 1 AND IFNULL(p.issued, 0) = 0
		                   AND IFNULL(p.issued_offline, 0) = 0
		              THEN p.stock_qty ELSE 0 END) AS not_found,
		          COUNT(DISTINCT UPPER(p.bucket)) AS buckets
		   FROM `tabPick List Item` p JOIN `tabOrder Pick List` o ON o.name = p.parent
		   WHERE p.parent IN %(o)s
		   GROUP BY p.parent, p.sales_order_item""",
		{"o": tuple(opl_names)},
		as_dict=True,
	):
		c = out[(r.opl, r.soi)]
		c["picked_stems"] += _num(r.picked)
		c["ready_issue_stems"] += _num(r.ready_issue)
		c["issued_stems"] += _num(r.issued)
		c["ready_pack_stems"] += _num(r.ready_pack)
		c["waiting_stems"] += _num(r.waiting)
		c["not_found_stems"] += _num(r.not_found)
		c["buckets"] += int(r.buckets or 0)
	for r in frappe.db.sql(
		"""SELECT parent AS opl, sales_order_item AS soi, SUM(stems) AS stems
		   FROM `tabPacking Guide` WHERE parenttype = 'Order Pick List' AND parent IN %(o)s
		   GROUP BY parent, sales_order_item""",
		{"o": tuple(opl_names)},
		as_dict=True,
	):
		out[(r.opl, r.soi)]["planned_stems"] += _num(r.stems)
	return out


def _ts(x):
	return str(x)[:19] if x else None


def _secs(a, b):
	"""Whole seconds from a to b; None when either is missing or b is BEFORE a."""
	return int((b - a).total_seconds()) if a and b and b >= a else None


def _first_issue(opl_names):
	"""{opl: first issue time}. Takt starts when the FIRST stem of the pick list is
	issued: MIN(Pick List Item.issued_at), else the row's `modified` for rows issued
	before issued_at existed."""
	out = {}
	if not opl_names:
		return out
	for o, t in frappe.db.sql(
		"""SELECT parent, MIN(COALESCE(issued_at, modified)) FROM `tabPick List Item`
		   WHERE parent IN %(o)s AND (issued = 1 OR issued_offline = 1) GROUP BY parent""",
		{"o": tuple(opl_names)},
	):
		out[o] = t
	return out


def _staged_times(opl_names):
	"""{opl: {boxes, staged_boxes, last_staged}} over Box Labels that came from a Farm
	Pack List. A box is staged at `staged_at` (the staging scan stamps it; before that field was kept, at
	`precooled_at`), else the label's `modified`; the pick list is fully
	staged when every one of its labelled boxes is."""
	out = {}
	if not opl_names:
		return out
	for r in frappe.db.sql(
		"""SELECT order_pick_list AS opl, COUNT(*) AS boxes,
		          SUM(IFNULL(staged, 0) OR IFNULL(loaded, 0) OR IFNULL(delivered, 0)) AS staged,
		          MAX(CASE WHEN IFNULL(staged, 0) OR IFNULL(loaded, 0) OR IFNULL(delivered, 0)
		                   THEN COALESCE(staged_at, precooled_at, modified) END) AS last_staged
		   FROM `tabBox Label`
		   WHERE order_pick_list IN %(o)s AND IFNULL(farm_pack_lis, '') != ''
		   GROUP BY order_pick_list""",
		{"o": tuple(opl_names)},
		as_dict=True,
	):
		out[r.opl] = {
			"boxes": int(r.boxes or 0),
			"staged_boxes": int(r.staged or 0),
			"last_staged": r.last_staged,
		}
	return out


def _takt(opl, planned_boxes, issue, staged, now, stems_staged=None, packed_any=False):
	"""Takt time of a pick list = FIRST issue -> LAST box staged, in seconds (`secs`).

	state 'done'    every box is staged: secs = last staged - first issue.
	state 'running' still staging: secs = now - first issue (time so far).
	state 'none'    no number; `reason` says why: no issue scan was recorded (stems were
	                packed but no Pick List Item was ever issued), or not issued yet.
	state 'invalid' staging was recorded BEFORE the first issue, so there is no honest takt.
	`stems_staged` (False when this line's staged stems don't yet cover what is ordered)
	keeps it running even if every box labelled so far is staged."""
	first = issue.get(opl)
	if not first:
		why = "No issue scan recorded" if packed_any else "Not issued yet"
		return {
			"state": "none",
			"secs": None,
			"mins": None,
			"reason": why,
			"issued_at": None,
			"staged_at": None,
		}
	st = staged.get(opl) or {}
	total = max(planned_boxes or 0, st.get("boxes", 0))
	if stems_staged is not False and total and st.get("staged_boxes", 0) >= total and st.get("last_staged"):
		secs = _secs(first, st["last_staged"])
		return {
			"state": "done" if secs is not None else "invalid",
			"secs": secs,
			"mins": None if secs is None else secs // 60,
			"reason": None if secs is not None else "Staging recorded before issue",
			"issued_at": _ts(first),
			"staged_at": _ts(st["last_staged"]),
		}
	secs = _secs(first, now)
	return {
		"state": "running",
		"secs": secs,
		"mins": None if secs is None else secs // 60,
		"issued_at": _ts(first),
		"staged_at": None,
		"staged_boxes": st.get("staged_boxes", 0),
		"boxes": total,
	}


def _flow_times(opl):
	"""Per-box times of one pick list (mobile/api.py order: Issue -> Pack -> Precooling
	-> Stage -> Load -> Dispatch).

	Takt time = issuing -> staging: from the pick list's FIRST issue (_first_issue) to
	the box's staging time (`precooled_at`, set by the staging scan; `modified` for a
	staged box without one). Per-box takt = box staged - first issue, None until staged.
	The pick list's takt (_takt) uses the last box. Packed = Box Label creation; loaded =
	the box's Loading Sheet Item creation; dispatched = delivery note posting. Times are
	'YYYY-MM-DD HH:MM:SS' strings or None."""
	first = _first_issue([opl]).get(opl)
	rows = frappe.db.sql(
		"""SELECT bl.name, bl.box_number, bl.creation, bl.precooling_in_at, bl.precooled_at, bl.staged_at,
		          bl.staged, bl.loaded, bl.delivered, bl.modified, bl.delivery_note,
		          (SELECT MIN(lsi.creation) FROM `tabLoading Sheet Item` lsi WHERE lsi.box_label = bl.name) AS load_at,
		          (SELECT TIMESTAMP(dn.posting_date, dn.posting_time) FROM `tabDelivery Note` dn
		            WHERE dn.name = bl.delivery_note AND dn.docstatus = 1) AS dispatch_at
		   FROM `tabBox Label` bl
		   WHERE bl.order_pick_list = %s AND IFNULL(bl.farm_pack_lis, '') != ''
		   ORDER BY bl.box_number, bl.name""",
		opl,
		as_dict=True,
	)
	boxes = []
	for r in rows:
		in_stage = bool(r.staged or r.loaded or r.delivered)
		staged_at = (r.staged_at or r.precooled_at or r.modified) if in_stage else None
		loaded_at = r.load_at or (r.modified if (r.loaded or r.delivered) else None)
		boxes.append(
			{
				"box": r.name,
				"no": r.box_number,
				"packed_at": _ts(r.creation),
				"precooling_at": _ts(r.precooling_in_at),
				"staged_at": _ts(staged_at),
				"loaded_at": _ts(loaded_at),
				"dispatched_at": _ts(r.dispatch_at),
				"takt_secs": _secs(first, staged_at),
				"takt_note": (
					"Staging recorded before issue"
					if first and staged_at and staged_at < first
					else ("No issue scan recorded" if not first and staged_at else None)
				),
			}
		)
	return {"issued_at": _ts(first), "boxes": boxes}


def _issue_counts(opl_names):
	"""{opl: packing issues} -- Packing Bypass Log rows + under-packed pack-list rows."""
	out = defaultdict(int)
	if not opl_names:
		return out
	for o, n in frappe.db.sql(
		"""SELECT order_pick_list, COUNT(*) FROM `tabPacking Bypass Log`
		   WHERE order_pick_list IN %(o)s GROUP BY order_pick_list""",
		{"o": tuple(opl_names)},
	):
		out[o] += int(n)
	for o, n in frappe.db.sql(
		"""SELECT fpl.order_pick_list, COUNT(*) FROM `tabFarm Packlist Item` fpi
		   INNER JOIN `tabFarm Pack List` fpl ON fpl.name = fpi.parent
		   WHERE fpl.docstatus < 2 AND fpl.order_pick_list IN %(o)s
		     AND IFNULL(fpi.under_pack_reason, '') != ''
		   GROUP BY fpl.order_pick_list""",
		{"o": tuple(opl_names)},
	):
		out[o] += int(n)
	return out


def _documents(sos):
	"""({so: [delivery notes]}, {so: [sales invoices]}) -- submitted documents."""
	dns, sis = defaultdict(list), defaultdict(list)
	if not sos:
		return dns, sis
	for so, dn in frappe.db.sql(
		"""SELECT DISTINCT dni.against_sales_order, dn.name
		   FROM `tabDelivery Note Item` dni INNER JOIN `tabDelivery Note` dn ON dn.name = dni.parent
		   WHERE dn.docstatus = 1 AND dni.against_sales_order IN %(s)s
		   ORDER BY dn.creation""",
		{"s": tuple(sos)},
	):
		if dn not in dns[so]:
			dns[so].append(dn)
	for so, si in frappe.db.sql(
		"""SELECT so_name, name FROM (
		     SELECT si.custom_so AS so_name, si.name, si.creation FROM `tabSales Invoice` si
		     WHERE si.docstatus = 1 AND si.custom_so IN %(s)s
		     UNION
		     SELECT sii.sales_order, si.name, si.creation FROM `tabSales Invoice Item` sii
		     INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
		     WHERE si.docstatus = 1 AND sii.sales_order IN %(s)s
		   ) x ORDER BY creation""",
		{"s": tuple(sos)},
	):
		if si not in sis[so]:
			sis[so].append(si)
	return dns, sis


# ---------------------------------------------------------------- items
#
# The unit of this page is an ITEM = one Sales Order line on one pick list
# (or, for a line with no pick list, the line alone). Team sections and
# customer sections are two groupings of the same items, so their totals are
# identical for identical filters.
#
# A line on several pick lists (2 lines on this site) is listed once per pick
# list: picked / issued / planned are that pick list's own rows. Figures the
# pipeline only knows per LINE (ordered, confirmed, allocated, packed, staged,
# loaded, dispatched) are attributed to the line's FIRST in-scope pick list
# (`primary`), and are 0 on its other items, so every sum over items equals the
# line figure once. Pick-list box counts (planned / complete / staged / loaded)
# are counted once per distinct pick list.


def _full_boxes(o):
	"""A pick list's boxes packed to 100%: every variety of the Packing Guide in it. A box closed short on purpose
	(an under-pack reason) is finished, but not counted as packed."""
	return len(set(o.get("complete_boxes") or ()) - set(o.get("under_packed_boxes") or ()))


def _ladder(it):
	"""[(core stage, stems done, stems expected)] for an item. Issuing is against
	what is picked on the pick list, packing against the Packing Guide plan, every
	later stage against the ordered stems (so 'Loaded' means ALL ordered stems)."""
	ref = it["ordered_stems"] or it["planned_stems"]
	return (
		("issued", it["issued_stems"], it["picked_stems"]),
		("packed", it["packed_stems"], it["planned_stems"] or it["picked_stems"] or ref),
		("precooling", it["precooled_stems"], ref),
		("staged", it["staged_stems"], ref),
		("loaded", it["loaded_stems"], ref),
		("dispatched", it["dispatched_stems"], ref),
	)


def _stage(it):
	"""The item's current stage: its furthest stage with any stems, 'done' wording
	only when that stage covers its total (core.pipeline.stage_state)."""
	if not it["opl"]:
		return "notalloc"
	if it["docstatus"] == 0:
		# a draft waits for its remote buckets, else for the rest of its allocation
		return "awaiting" if it.get("opl_waiting") else "allocating"
	far = None
	for stage, done, total in _ladder(it):
		if done > 0:
			far = (stage, pipeline.stage_state(done, total))
	if not far:
		return "to_issue"
	stage, state = far
	whole = state == "done"
	if stage == "issued":
		return "to_pack" if whole else "issuing"
	# packing (or anything after it) never hides stems still to issue: the line is issuing until every picked
	# stem is issued or reported not found
	if it.get("open_issue_stems", 0) > pipeline.STAGE_TOLERANCE:
		return "issuing"
	if stage == "dispatched" and whole and it["sales_invoices"]:
		return "invoiced"
	word = {
		"packed": ("packing", "packed"),
		"precooling": ("precooling", "precooled"),
		"staged": ("staging", "staged"),
		"loaded": ("loading", "loaded"),
		"dispatched": ("dispatching", "dispatched"),
	}[stage]
	return word[1] if whole else word[0]


#: the steps before and between issuing and packing the order card shows: (stage, in progress, done)
READY_WORDS = {
	"allocated": ("Allocating", "Allocated"),
	"ready_issue": ("Ready to issue", "Ready to issue"),
	"ready_pack": ("Ready to pack", "Ready to pack"),
}


def _progress(it):
	"""Per-stage bars for the order card: [{stage, word, done, total, state}]: allocated (on the pick list of the
	ordered stems), ready to issue (at the sales farm), issued, ready to pack (issued on a pick list released to
	packing), then packed onwards. `word` follows the one rule (Loaded only when complete, else Loading)."""
	ladder = {stage: (stage, done, total) for stage, done, total in _ladder(it)}
	picked = it["picked_stems"]
	# the order the packhouse works in: packed, staged, then precooled
	steps = [
		("allocated", picked, it["ordered_stems"] or picked),
		("ready_issue", it.get("ready_issue_stems", 0.0), picked),
		ladder["issued"],
		("ready_pack", it.get("ready_pack_stems", 0.0), picked),
		ladder["packed"],
		ladder["staged"],
		ladder["precooling"],
		ladder["loaded"],
		ladder["dispatched"],
	]
	out = []
	for stage, done, total in steps:
		if stage in READY_WORDS:
			state = pipeline.stage_state(done, total)
			doing, whole = READY_WORDS[stage]
			out.append(
				{
					"stage": stage,
					"word": ("Not " + whole[0].lower() + whole[1:])
					if state == "none"
					else (whole if state == "done" else doing),
					"done": done,
					"total": total,
					"state": state,
				}
			)
			continue
		state = pipeline.stage_state(done, total)
		out.append(
			{
				"stage": stage,
				"word": pipeline.stage_word(stage, state),
				"done": done,
				"total": total,
				"state": state,
			}
		)
	return out


def _flags(it, today_d):
	"""Problems on an item, most severe first: [{code, label, sev}] (sev bad|warn)."""
	st = it["stage"]
	f = []
	due = getdate(it["delivery_date"]) if it["delivery_date"] else None
	days = (due - today_d).days if due else None
	packed_done = st in PACKED_OR_BEYOND
	if days is not None and days < 0 and st not in ("dispatched", "invoiced"):  # dispatching = still open
		if st == "notalloc":
			f.append({"code": "late", "label": "Past due · not allocated", "sev": "bad"})
		elif not packed_done:
			f.append({"code": "late", "label": "Past due · not packed", "sev": "bad"})
		else:
			f.append({"code": "late_dispatch", "label": "Past due · not dispatched", "sev": "warn"})
	elif days == 0 and not packed_done:
		f.append(
			{
				"code": "due_today",
				"label": "Due today · not packed",
				"sev": "bad" if st == "notalloc" else "warn",
			}
		)
	elif days == 1 and st == "notalloc":
		f.append({"code": "due_soon", "label": "Due tomorrow · not allocated", "sev": "warn"})
	if it["opl"]:
		if it["packed_stems"] > it["issued_stems"] + 0.5:
			f.append({"code": "packed_unissued", "label": "Packed more than issued", "sev": "warn"})
		elif (
			it["docstatus"] == 1
			and it["picked_stems"] > 0
			and it["issued_stems"] == 0
			and it["packed_stems"] == 0
		):
			f.append({"code": "not_issued", "label": "Allocated · not issued", "sev": "warn"})
		elif st == "to_pack":
			f.append({"code": "not_packing", "label": "Issued · not packing", "sev": "warn"})
		if it.get("not_found_stems", 0) > 0.5:
			f.append(
				{
					"code": "not_found",
					"label": "{0} stems not found · not replaced".format(int(it["not_found_stems"])),
					"sev": "bad",
				}
			)
		if it["primary"] and it["ordered_stems"] and it["picked_stems"] < it["ordered_stems"] - 0.5:
			f.append({"code": "short", "label": "Short on pick list", "sev": "warn"})
	f.sort(key=lambda x: 0 if x["sev"] == "bad" else 1)
	return f


def _sum_items(items, opls):
	"""Stem sums over items; box counts once per distinct pick list; percentages."""
	t = {m: float(sum(i[m] for i in items)) for m in STEM_MEASURES}
	names = {i["opl"] for i in items if i["opl"]}
	t["planned_boxes"] = sum(opls[o].planned_box_count for o in names)
	t["complete_boxes"] = sum(_full_boxes(opls[o]) for o in names)
	t["precooled_boxes"] = sum(opls[o].precooled_boxes for o in names)
	t["staged_boxes"] = sum(opls[o].staged_boxes for o in names)
	t["loaded_boxes"] = sum(opls[o].loaded_boxes for o in names)
	t["issuing_pct"] = _pct(t["issued_stems"], t["picked_stems"])
	t["packing_pct"] = _pct(t["packed_stems"], t["planned_stems"])
	t["allocated_pct"] = _pct(t["picked_stems"], t["ordered_stems"])
	t["dispatched_pct"] = _pct(t["dispatched_stems"], t["ordered_stems"])
	t["lines"] = len(items)
	t["orders"] = len({i["sales_order"] for i in items})
	t["opls"] = len(names)
	t["bad"] = sum(1 for i in items if i["severity"] == "bad")
	t["warn"] = sum(1 for i in items if i["severity"] == "warn")
	return t


@frappe.whitelist()
def get_orders_workflow(
	from_date: Any = None,
	to_date: Any = None,
	region: Any = None,
	farm: Any = None,
	team: Any = None,
	rose_type: Any = None,
	item_group: Any = None,
	customer: Any = None,
	sales_order: Any = None,
	delivery_note: Any = None,
	sales_invoice: Any = None,
	q: Any = None,
	stage: Any = None,
	view: Any = None,
	packed_today: Any = None,
	order_kind: Any = None,
):
	"""Lines grouped by team (view=team, default) or customer (view=customer), plus KPIs.

	packed_today: only the pick lists that had a Farm Pack List created today, whatever their
	delivery date (the date range is then ignored).
	"""
	from_date = from_date or today()
	to_date = to_date or from_date
	if str(from_date) > str(to_date):
		from_date, to_date = to_date, from_date
	today_d = getdate(today())
	farm, team, customer = _s(farm), _s(team), _s(customer)
	# one team or several, comma-separated ("Bravo,Chepsito A")
	teams = {t.strip() for t in (team or "").split(",") if t.strip()}
	item_group, q, stage = _s(item_group), _s(q).lower(), _s(stage) or "all"
	view = "customer" if _s(view) == "customer" else "team"

	params = {}
	extra = rose_mod.rose_sql("soi.item_group", rose_type, params)
	if item_group:
		extra += " AND soi.item_group IN %(ow_ig)s"
		params["ow_ig"] = tuple(_groups_under(item_group)) or (item_group,)
	if customer:
		extra += " AND so.customer = %(ow_cust)s"
		params["ow_cust"] = customer

	doc_sos = _doc_orders(_s(sales_order), _s(delivery_note), _s(sales_invoice))
	farms = region_mod.farms_for(region=region, farm=farm)

	# Pipeline over every line of the range (attribution independent of filters).
	packed_opls = None
	if str(packed_today or "").lower() in ("1", "true", "yes"):
		packed_opls = set(
			frappe.db.sql_list(
				"""SELECT DISTINCT order_pick_list FROM `tabFarm Pack List`
				   WHERE docstatus < 2 AND creation >= %s AND IFNULL(order_pick_list, '') != ''""",
				str(today_d),
			)
		)
		pt_orders = (
			set(
				frappe.db.sql_list(
					"SELECT DISTINCT sales_order FROM `tabOrder Pick List` WHERE name IN %(o)s",
					{"o": tuple(packed_opls)},
				)
			)
			if packed_opls
			else set()
		)
		all_lines = pipeline.fetch_lines(sales_orders=pt_orders)
	else:
		all_lines = pipeline.fetch_lines(delivery_from=from_date, delivery_to=to_date)
	opls = pipeline.attach_pipeline(all_lines)
	keep = (
		set(
			frappe.db.sql_list(
				f"""SELECT soi.name FROM `tabSales Order Item` soi
				   INNER JOIN `tabSales Order` so ON so.name = soi.parent
				   WHERE soi.name IN %(ow_all)s {extra}""",  # nosemgrep: extra is fixed SQL with bound values
				dict(params, ow_all=tuple(ln.name for ln in all_lines) or ("",)),
			)
		)
		if (extra and all_lines)
		else {ln.name for ln in all_lines}
	)
	lines = [ln for ln in all_lines if ln.name in keep and (doc_sos is None or ln.parent in doc_sos)]

	opl_farm = _opl_farms(opls)  # pick list farm: where the stems came from (origin), display only
	so_farm = {
		r.name: r.farm
		for r in frappe.db.sql(
			f"""SELECT so.name, {region_mod.order_farm_sql("so", None)} AS farm
			   FROM `tabSales Order` so WHERE so.name IN %(s)s""",  # nosemgrep: fixed SQL, bound values
			{"s": tuple({ln.parent for ln in lines}) or ("",)},
			as_dict=True,
		)
	}

	plan_team = {}

	def order_farm(so, opl=None):
		"""The ORDER's farm (README rule 6): Sales Order.farm, custom_farm, else the pick list's."""
		f = so_farm.get(so)
		if not f and opl and opl_farm.get(opl):
			f = sorted(opl_farm[opl])[0]
		return f or ""

	from upande_packhouse.api.v2.allocation_teams import team_sales_farms

	team_home = team_sales_farms()
	so_psf = (
		{
			r.name: r.custom_processing_sales_farm
			for r in frappe.get_all(
				"Sales Order",
				filters={"name": ["in", list({ln.parent for ln in lines}) or [""]]},
				fields=["name", "custom_processing_sales_farm"],
			)
			if r.custom_processing_sales_farm
		}
		if frappe.db.has_column("Sales Order", "custom_processing_sales_farm")
		else {}
	)

	def sales_farm(so, opl=None, soi=None):
		"""The sales farm that packs the row: its team's, else the order's processing farm, else the order's farm."""
		team_ = (opls[opl].get("team") if opl and opl in opls else plan_team.get(soi)) or ""
		return team_home.get(team_) or so_psf.get(so) or order_farm(so, opl)

	def farm_ok(so, opl=None, soi=None):
		return farms is None or sales_farm(so, opl, soi) in farms

	cells = _pairs(list(opls))
	# pick lists with buckets still coming from a remote farm
	opl_waiting = defaultdict(float)
	for (o_, _soi), c_ in cells.items():
		opl_waiting[o_] += c_["waiting_stems"]
	order_names = {
		r.name: r.custom_order_name
		for r in frappe.get_all(
			"Sales Order",
			filters={"name": ["in", list({ln.parent for ln in lines}) or [""]]},
			fields=["name", "custom_order_name"],
		)
	}
	opl_order_name = {
		r.name: r.order_name
		for r in frappe.get_all(
			"Order Pick List", filters={"name": ["in", list(opls) or [""]]}, fields=["name", "order_name"]
		)
	}

	dns, sis = _documents({ln.parent for ln in lines})
	# stems Allocation Planning set for each line, in whole boxes (never past what was ordered)
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2 import planned_stems

	plan = planned_stems([ln.name for ln in lines], delivery_passed=True)
	# a line with no pick list yet carries the team Allocation Planning gave it: the team filter finds it too
	from upande_packhouse.allocation_plan import planned_teams

	plan_team.update(planned_teams([ln.name for ln in lines if not ln.opls]))

	# One item per (line, pick list); a line with none is one item of its own.
	items = []
	for ln in lines:
		in_scope = sorted(
			o
			for o in ln.opls
			if (not teams or (opls[o].get("team") or "") in teams)
			and farm_ok(ln.parent, o, ln.name)
			and (packed_opls is None or o in packed_opls)
		)
		if not ln.opls:
			if (
				(teams and plan_team.get(ln.name) not in teams)
				or packed_opls is not None
				or not farm_ok(ln.parent, None, ln.name)
			):
				continue
			in_scope = [None]
		# Picked on every pick list of the line: below the ordered stems it is allocated partially.
		line_picked = sum(cells[(o, ln.name)]["picked_stems"] for o in ln.opls if (o, ln.name) in cells)
		for i, o in enumerate(in_scope):
			primary = i == 0
			cell = cells.get((o, ln.name)) if o else None
			opl = opls.get(o) if o else None
			oname = (opl_order_name.get(o) if o else None) or order_names.get(ln.parent) or ln.parent
			it = {
				"key": "{0}::{1}".format(o or "so", ln.name),
				"soi": ln.name,
				"opl": o,
				"docstatus": opl.get("docstatus") if opl else None,
				"team": (opl.get("team") if opl else plan_team.get(ln.name)) or "",
				"sales_order": ln.parent,
				"order_name": oname,
				"customer": ln.customer,
				"customer_name": ln.customer_name or ln.customer,
				"delivery_date": str(ln.delivery_date) if ln.delivery_date else None,
				"variety": ln.item_code,
				"item_name": ln.item_name,
				"item_group": ln.item_group,
				"rose_type": ln.rose_type,
				"quality_b": (ln.order_type or "") == quality_b.ORDER_TYPE,
				"length": ln.custom_length,
				"box_type": ln.custom_box_type,
				"mix_name": ln.custom_mix_name,
				# how it is packed: mixed_bunch, mixed_box or straight (core.units.line_kind); with box_key, a spec's
				# box holding a mix bunch and mono bunches groups as one
				"line_kind": line_kind(ln),
				# the physical boxes it shares with other lines of its order (core.boxes): what the page's
				# Analysis counts boxes by, so its boxes are the Orders tile's
				"box_key": "{0}|{1}".format(ln.parent, bx.box_key(ln)),
				"farm": sales_farm(ln.parent, o, ln.name),
				"origin_farm": ", ".join(sorted(opl_farm.get(o, set()))) if o else "",
				"primary": primary,
				"line_boxes": ln.boxes if primary else 0,
				"stems_per_box": ln.stems_per_box,
				"picked_stems": cell["picked_stems"] if cell else 0.0,
				"ready_issue_stems": cell["ready_issue_stems"] if cell else 0.0,
				"issued_stems": cell["issued_stems"] if cell else 0.0,
				"ready_pack_stems": cell["ready_pack_stems"] if cell else 0.0,
				"planned_stems": cell["planned_stems"] if cell else 0.0,
				"plan_stems": float(plan.get(ln.name) or 0) if primary else 0.0,
				"delivery_notes": dns.get(ln.parent, []),
				"sales_invoices": sis.get(ln.parent, []),
			}
			for m in (
				"ordered_stems",
				"confirmed_stems",
				"allocated_stems",
				"packed_stems",
				"precooled_stems",
				"staged_stems",
				"loaded_stems",
				"dispatched_stems",
			):
				it[m] = float(ln[m] or 0) if primary else 0.0
			# Stems still to go out: this line's ordered less dispatched, never below 0
			# (a line over-dispatched must not hide stems another line still owes).
			it["to_deliver_stems"] = max(0.0, it["ordered_stems"] - it["dispatched_stems"])
			it["completion_pct"] = pipeline.completion_pct(it["staged_stems"], it["ordered_stems"])
			# Gaps shown in the Issuing / Packing drill-downs.
			it["not_issued_stems"] = max(0.0, it["picked_stems"] - it["issued_stems"])
			# picked on this pick list and still to issue: neither issued nor reported not found
			# reported not found and never replaced: a replaced row points at its new bucket, so these are the
			# stems the order is short of until another bucket is allocated
			it["not_found_stems"] = (cell or {}).get("not_found_stems") or 0.0
			it["open_issue_stems"] = max(0.0, it["not_issued_stems"] - it["not_found_stems"])
			it["not_packed_stems"] = max(0.0, it["planned_stems"] - it["packed_stems"])
			it["planned_minus_picked"] = it["planned_stems"] - it["picked_stems"]
			ordered_here = float(ln["ordered_stems"] or 0)
			it["line_picked_stems"] = line_picked if primary else 0.0
			it["partial"] = bool(
				primary and o and 0 < line_picked < ordered_here - 0.5
			)  # allocated partially: some stems on a pick list, not all
			it["short_stems"] = max(0.0, ordered_here - line_picked) if it["partial"] else 0.0
			it["name"] = " · ".join([oname, ln.item_code or "", ln.custom_length or "", o or "No pick list"])
			it["opl_waiting"] = opl_waiting.get(o, 0.0) if o else 0.0
			it["stage"] = _stage(it)
			it["stage_label"] = STAGE_LABEL[it["stage"]]
			it["progress"] = _progress(it)
			it["flags"] = _flags(it, today_d)
			it["severity"] = it["flags"][0]["sev"] if it["flags"] else ""
			items.append(it)

	if q:
		items = [
			i
			for i in items
			if q
			in " ".join(
				str(x or "")
				for x in [i["name"], i["sales_order"], i["customer"], i["customer_name"], i["team"], i["opl"]]
				+ i["delivery_notes"]
				+ i["sales_invoices"]
			).lower()
		]

	# Quality B orders (webstore), counted in orders over every other filter; order_kind narrows to them or
	# to every other order (export).
	quality_b_orders = len({i["sales_order"] for i in items if i["quality_b"]})
	order_kind = _s(order_kind)
	if order_kind == "qualityb":
		items = [i for i in items if i["quality_b"]]
	elif order_kind == "export":
		items = [i for i in items if not i["quality_b"]]

	# Stage counts over every filter except the stage itself.
	counts = {"all": len(items)}
	for b, stages in BUCKETS.items():
		counts[b] = sum(1 for i in items if i["stage"] in stages)
	counts["partial"] = sum(1 for i in items if i["partial"])
	if stage == "partial":
		items = [i for i in items if i["partial"]]
	elif stage != "all" and stage in BUCKETS:
		items = [i for i in items if i["stage"] in BUCKETS[stage]]

	# Pick-list level facts for the drill-down and the issue count.
	names = sorted({i["opl"] for i in items if i["opl"]})
	issues = _issue_counts(names)
	issue_at, staged_at = _first_issue(names), _staged_times(names)
	now = frappe.utils.now_datetime()
	for i in items:
		o = opls.get(i["opl"]) if i["opl"] else None
		i["opl_boxes"] = (
			{
				"planned": o.planned_box_count,
				"complete": _full_boxes(o),
				"precooled": o.precooled_boxes,
				"staged": o.staged_boxes,
				"loaded": o.loaded_boxes,
			}
			if o
			else None
		)
		i["packing_issues"] = issues.get(i["opl"], 0) if i["opl"] else 0
		i["takt"] = (
			_takt(
				i["opl"],
				o.planned_box_count,
				issue_at,
				staged_at,
				now,
				packed_any=i["packed_stems"] > 0 or i["staged_stems"] > 0,
				stems_staged=(
					next(p for p in i["progress"] if p["stage"] == "staged")["state"] == "done"
					if i["primary"]
					else None
				),
			)
			if o
			else {
				"state": "none",
				"secs": None,
				"mins": None,
				"reason": "No pick list",
				"issued_at": None,
				"staged_at": None,
			}
		)

	sev_rank = {"bad": 0, "warn": 1, "": 2}
	groups = defaultdict(list)
	for i in items:
		if stage == "partial":
			key = (3, "Allocated partially")
		elif view == "team":
			key = (2, NOT_ALLOCATED) if not i["opl"] else ((0, i["team"]) if i["team"] else (1, NO_TEAM))
		else:
			key = (0, i["customer"] or "—")
		groups[key].append(i)
	sections = []
	for key, rs in sorted(groups.items(), key=lambda kv: tuple(str(x) for x in kv[0])):
		rs.sort(key=lambda r: (sev_rank[r["severity"]], r["delivery_date"] or "", r["name"]))
		tot = _sum_items(rs, opls)
		if view == "team" or stage == "partial":
			kind, name, skey = ("team", "noteam", "unallocated", "partial")[key[0]], key[1], key[1]
		else:
			kind, skey = "customer", key[1]
			name = rs[0]["customer_name"] or key[1]
		sections.append(
			{
				"key": skey,
				"name": name,
				"kind": kind,
				"totals": tot,
				"stage_counts": {k: sum(1 for r in rs if r["stage"] in v) for k, v in BUCKETS.items()},
				"rows": rs,
			}
		)
	if view == "customer":
		sections.sort(key=lambda x: x["name"].lower())

	k = _sum_items(items, opls)
	k.update(
		rows=len(items),
		ready_to_issue=sum(1 for i in items if i["stage"] in ("to_issue", "issuing")),
		unallocated_lines=sum(1 for i in items if not i["opl"]),
		unallocated_orders=len({i["sales_order"] for i in items if not i["opl"]}),
		packing_issues=sum(issues.values()),
		customers=len({i["customer"] for i in items}),
	)
	# Ordered boxes: physical boxes once per order over each line's primary item.
	by_so = defaultdict(list)
	prim = {ln.name: ln for ln in lines}
	used = {i["soi"] for i in items if i["primary"]}
	for s_ in used:
		by_so[prim[s_].parent].append(prim[s_])
	k["boxes"] = sum(bx.order_boxes(v) for v in by_so.values())
	return {
		"success": True,
		"from_date": str(from_date),
		"to_date": str(to_date),
		"today": str(today_d),
		"view": view,
		"packed_today": packed_opls is not None,
		"farms": farms,
		"kpis": k,
		"stage_counts": counts,
		"quality_b_orders": quality_b_orders,
		"sections": sections,
	}


@frappe.whitelist()
def get_opl_detail(opl: Any):
	"""Drill-down extras for one pick list: shelves and packing issues."""
	if not opl or not frappe.db.exists("Order Pick List", opl):
		return {"success": False, "error": "Pick list not found."}
	shelves = frappe.db.sql_list(
		"""SELECT DISTINCT TRIM(shelf) FROM `tabPick List Item`
		   WHERE parent = %s AND IFNULL(TRIM(shelf), '') != '' ORDER BY 1""",
		opl,
	)
	issues = []
	for r in frappe.get_all(
		"Packing Bypass Log",
		filters={"order_pick_list": opl},
		fields=["box_id", "reason", "bunches", "packed_by", "creation"],
		order_by="creation desc",
	):
		issues.append(
			{
				"type": "Bypass",
				"box_id": r.box_id,
				"reason": r.reason,
				"quantity": r.bunches,
				"unit": "bunches",
				"packed_by": r.packed_by,
				"creation": str(r.creation),
			}
		)
	for r in frappe.db.sql(
		"""SELECT fpi.box_id, fpi.under_pack_reason AS reason, fpi.stock_qty, fpi.item_code,
		          fpl.owner AS packed_by, fpl.creation
		   FROM `tabFarm Packlist Item` fpi
		   INNER JOIN `tabFarm Pack List` fpl ON fpl.name = fpi.parent
		   WHERE fpl.order_pick_list = %s AND fpl.docstatus < 2
		     AND IFNULL(fpi.under_pack_reason, '') != ''
		   ORDER BY fpl.creation DESC""",
		opl,
		as_dict=True,
	):
		issues.append(
			{
				"type": "Under-pack",
				"box_id": r.box_id,
				"reason": r.reason,
				"quantity": _num(r.stock_qty),
				"unit": "stems (" + (r.item_code or "") + ")",
				"packed_by": r.packed_by,
				"creation": str(r.creation),
			}
		)
	return {
		"success": True,
		"opl": opl,
		"shelves": shelves,
		"packing_issues": issues,
		"flow": _flow_times(opl),
	}


def _parent_groups():
	"""Item group -> the parent group the filter shows it under (a group that is itself a parent stays as is)."""
	return {
		r.name: r.name if r.is_group or not r.parent_item_group else r.parent_item_group
		for r in frappe.get_all("Item Group", fields=["name", "parent_item_group", "is_group"])
	}


def _groups_under(parent):
	return [g for g, p in _parent_groups().items() if p == parent]


@frappe.whitelist()
def get_filter_options():
	"""Teams (Packing Teams + any team on a pick list), farms and item groups."""
	teams = set(frappe.get_all("Packing Teams", pluck="name"))
	teams |= set(
		frappe.db.sql_list("SELECT DISTINCT team FROM `tabOrder Pick List` WHERE IFNULL(team, '') != ''")
	)
	farms = frappe.get_all("Farm", pluck="name", order_by="name asc")
	used = frappe.db.sql_list(
		"""SELECT DISTINCT item_group FROM `tabSales Order Item`
		   WHERE IFNULL(TRIM(item_group), '') != ''"""
	)
	parent = _parent_groups()
	groups = sorted({parent.get(g, g) for g in used})
	# each team's sales farm (Packing Teams > Sales Farm), so the team list follows the site picked
	team_farm = {}
	if frappe.db.has_column("Packing Teams", "sales_farm"):
		team_farm = {
			r.name: r.sales_farm
			for r in frappe.get_all("Packing Teams", fields=["name", "sales_farm"])
			if r.sales_farm
		}
	return {
		"success": True,
		"teams": sorted(teams),
		"team_farm": team_farm,
		"farms": farms,
		"item_groups": groups,
	}


@frappe.whitelist()
def get_document_dates(doctype: Any, name: Any):
	"""Delivery-date span of the Sales Orders a document belongs to, so picking a
	document from the search moves the page's date range onto it."""
	kw = {"Sales Order": "sales_order", "Delivery Note": "delivery_note", "Sales Invoice": "sales_invoice"}
	if doctype not in kw or not name:
		return {"success": False, "error": "Choose a sales order, delivery note or sales invoice."}
	sos = _doc_orders(**{kw[doctype]: name}) or set()
	if not sos:
		return {"success": True, "from_date": None, "to_date": None, "sales_orders": []}
	lo, hi = frappe.db.sql(
		"SELECT MIN(delivery_date), MAX(delivery_date) FROM `tabSales Order` WHERE name IN %(s)s",
		{"s": tuple(sos)},
	)[0]
	return {
		"success": True,
		"from_date": str(lo) if lo else None,
		"to_date": str(hi) if hi else None,
		"sales_orders": sorted(sos),
	}


@frappe.whitelist()
def get_orders(sales_orders: Any = None):
	"""The orders the dashboard is showing (`sales_orders`, a JSON list of Sales Order names): each with its
	customer, order name, delivery date and when it was created, oldest delivery first."""
	names = frappe.parse_json(sales_orders) if isinstance(sales_orders, str) else (sales_orders or [])
	names = [n for n in names if n]
	if not names:
		return []
	return frappe.get_all(
		"Sales Order",
		filters={"name": ["in", names]},
		fields=[
			"name",
			"customer",
			"customer_name",
			"custom_order_name as order_name",
			"delivery_date",
			"creation",
			"owner",
			"status",
		],
		order_by="delivery_date asc, creation asc",
		limit_page_length=0,
	)
