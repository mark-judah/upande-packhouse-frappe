# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Stock that exists but is not on a shelf yet: received (waiting for a shelf) and harvested (not received).

  received, not shelved   a bucket with a submitted Receiving / Late Receipt entry that has no shelf row, no
                          shelving record and no later onward entry (discard, issue, packing, dispatch): the same
                          rule the Cold Room page uses for "received, not shelved" (cold_room._not_shelved). The cold
                          room is the receiving entry's target warehouse. Only buckets within the discard age (and the
                          farm's max allocation age) count, read from Production Settings through core/stock; buckets
                          already allocated are left out.
  harvested, not received a bucket on a submitted Harvesting entry for the day with no Receiving entry since.
                          "Harvested" is core/harvest's definition (Stock Entry Detail transfer_qty).

Both are real stock, so the plan confirms from the first exactly like shelf stock.
"""

import math
import time
from collections import defaultdict

import frappe
from frappe.utils import add_days, getdate, today

from upande_packhouse.api.v2.cold_room import ONWARD_TYPES, RECEIPT_TYPES
from upande_packhouse.api.v2.core import stock

#: These are facts about the floor, not about the plan, so a minute-old answer is as good as a fresh one and the
#: page can reload after every confirmation without asking the huge Stock Entry table again.
CACHE_SECONDS = 60

#: Between CACHE_SECONDS and this a screen shows what was read and has it read again in the background, so a planner
#: who confirms every minute or two never waits for the Stock Entry table. Past it (or with no worker) it is read.
KEPT_SECONDS = 180

#: The day's harvest is quick to read (_harvested_day), so it is only shared by the reads of one page load.
HARVEST_SECONDS = 10


def _cached(key, fn, again=None, fresh=False, seconds=CACHE_SECONDS):
	"""`fn()`, kept for `seconds`. `again`: the arguments of refresh() that read it again in the background, while an
	older answer is shown. `fresh`: never older than `seconds`, for whoever saves something from the answer."""
	key += ":at"
	got = frappe.cache.get_value(key)
	if got:
		if time.time() - got["at"] <= seconds:
			return got["rows"]
		if again and not fresh:
			frappe.enqueue(
				f"{__name__}.refresh", queue="short", job_id=f"packhouse:{key}", deduplicate=True, **again
			)
			return got["rows"]
	rows = fn()
	frappe.cache.set_value(
		key, {"at": time.time(), "rows": rows}, expires_in_sec=KEPT_SECONDS if again else seconds
	)
	return rows


def refresh(farms):
	"""Background job: read the received stock again."""
	received_unshelved(farms=farms, fresh=True)


def received_unshelved(*, farms=None, varieties=None, lengths=None, fresh=False):
	"""Buckets received and not yet shelved, within the discard age. One row per bucket with
	bucket_id, farm, variety, stem_length, stems, cold_room, received_on, harvest_date, age_days, stock_entry."""
	if farms is not None and not farms:
		return []
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2 import (
		longest_discard_age,
	)

	cfg = dict(stock._config())
	# read back as far as the longest discard age set; each bucket is then held to its own variety's
	cfg["longest_discard_age"] = longest_discard_age(cfg["discard_age"])
	key = "allocation_received:%s:%s:%s" % (
		tuple(sorted(farms)) if farms is not None else "*",
		cfg["longest_discard_age"],
		today(),
	)
	farms = tuple(farms) if farms is not None else None
	rows = _cached(key, lambda: _received_unshelved(farms, cfg), again={"farms": farms}, fresh=fresh)
	vs, ls = set(varieties or ()), set(lengths or ())
	return [r for r in rows if (not vs or r.variety in vs) and (not ls or (r.stem_length or "") in ls)]


def _received_unshelved(farms, cfg):
	varieties = lengths = None
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2.sales_allocation_v2 import (
		variety_discard_ages,
	)

	farm_cfg = cfg["farm_config"]
	since = add_days(
		today(), -min(math.ceil(cfg.get("longest_discard_age") or cfg["discard_age"]), 365)
	)  # a year is plenty: nothing waits that long
	params = {
		"rt": RECEIPT_TYPES,
		"cycle": RECEIPT_TYPES + ("Harvesting",),
		"onward": ONWARD_TYPES,
		"since": since,
	}
	cond = ""
	if farms is not None:
		cond += " AND se.farm IN %(farms)s"
		params["farms"] = tuple(farms)
	if varieties:
		cond += " AND sed.item_code IN %(varieties)s"
		params["varieties"] = tuple(varieties)
	if lengths:
		cond += " AND COALESCE(NULLIF(sed.custom_stem_length, ''), se.custom_stem_length) IN %(lengths)s"
		params["lengths"] = tuple(lengths)
	# the cheapest, most selective conditions first: shelved since (Shelving Log) leaves few rows for the others.
	# The harvest date is read afterwards, for the buckets still waiting only.
	# nosemgrep: frappe-sql-format-injection -- the only hole, `cond`, is built from fixed SQL; every value is bound
	rows = frappe.db.sql(
		f"""
		SELECT se.custom_bucket_id AS bucket_id, se.farm, sed.item_code AS variety,
		       COALESCE(NULLIF(sed.custom_stem_length, ''), se.custom_stem_length) AS stem_length,
		       se.posting_date AS received_on, se.name AS stock_entry,
		       MIN(sed.t_warehouse) AS cold_room, SUM(sed.qty) AS stems
		FROM `tabStock Entry` se FORCE INDEX (stock_entry_type_docstatus_posting_date_index)
		INNER JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.docstatus = 1 AND se.stock_entry_type IN %(rt)s AND se.posting_date >= %(since)s
		  AND IFNULL(se.custom_bucket_id, '') != ''{cond}
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabShelving Log` sl
		      WHERE sl.bucket_id = se.custom_bucket_id AND DATE(sl.shelved_on) >= se.posting_date)
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabShelf Item` si
		      WHERE si.bucket_id = se.custom_bucket_id AND si.stem_qty > 0
		        AND DATE(si.date_added) >= se.posting_date)
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabStock Entry` n
		      WHERE n.custom_bucket_id = se.custom_bucket_id AND n.docstatus = 1
		        AND n.stock_entry_type IN %(cycle)s AND n.name != se.name
		        AND (n.posting_date > se.posting_date
		             OR (n.posting_date = se.posting_date AND n.stock_entry_type != 'Harvesting'
		                 AND n.creation > se.creation)))
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabStock Entry` d
		      WHERE d.custom_bucket_id = se.custom_bucket_id AND d.docstatus = 1
		        AND d.stock_entry_type IN %(onward)s AND d.posting_date >= se.posting_date)
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabPick List Item` p
		      INNER JOIN `tabOrder Pick List` o ON o.name = p.parent
		      WHERE p.bucket = se.custom_bucket_id AND p.issued = 1 AND o.docstatus < 2
		        AND o.date_created >= se.posting_date)
		GROUP BY se.custom_bucket_id, se.farm, sed.item_code, stem_length, se.posting_date, se.name
		ORDER BY se.posting_date, se.custom_bucket_id
		""",
		params,
		as_dict=True,
	)  # nosemgrep: the f-string holes are fixed SQL, values are bound
	if rows:
		# each bucket's harvest: its latest Harvesting entry on or before the receipt
		harvests = {}
		for b, d in frappe.db.sql(
			"""SELECT custom_bucket_id, posting_date FROM `tabStock Entry`
			   WHERE custom_bucket_id IN %(b)s AND docstatus = 1 AND stock_entry_type = 'Harvesting'""",
			{"b": tuple({r.bucket_id for r in rows})},
		):
			harvests.setdefault(b, []).append(getdate(d))
		for r in rows:
			got = getdate(r.received_on)
			r.harvest_date = max((d for d in harvests.get(r.bucket_id, []) if d <= got), default=None)
	if rows:
		# sea freight buckets belong to their order: never stock for the plan, never waiting for a shelf
		from upande_packhouse.api.sea_freight import sea_freight_receipts

		sea_freight = sea_freight_receipts([r.stock_entry for r in rows])
		rows = [r for r in rows if r.stock_entry not in sea_freight]
	if not rows:
		return []
	allocated = {
		r[0]
		for r in frappe.db.sql(
			"""SELECT bucket_id FROM `tabBucket Allocation Status`
			   WHERE bucket_id IN %(b)s AND COALESCE(allocated_quantity, 0) > 0""",
			{"b": tuple({r.bucket_id for r in rows})},
		)
	}
	out, now = [], getdate(today())
	# each variety's own discard age (its item group's, else the default)
	age_of = variety_discard_ages({r.variety for r in rows}, cfg["discard_age"])
	for r in rows:
		if r.bucket_id in allocated:
			continue
		anchor = r.harvest_date or r.received_on
		age = (now - getdate(anchor)).days if anchor else 0
		discard_age = age_of.get(r.variety, cfg["discard_age"])
		limit = farm_cfg.get(r.farm, {}).get("max_allocation_age", discard_age)
		if age > limit or age >= discard_age:
			continue
		r.stems = float(r.stems or 0)
		r.age_days = age
		out.append(r)
	return out


def unshelved_bucket_ids(bucket_ids):
	"""Which of these buckets are received and still waiting for a shelf (any farm, any age)."""
	if not bucket_ids:
		return set()
	rows = frappe.db.sql(
		"""SELECT DISTINCT se.custom_bucket_id FROM `tabStock Entry` se
		   WHERE se.docstatus = 1 AND se.stock_entry_type IN %(rt)s AND se.custom_bucket_id IN %(b)s
		     AND NOT EXISTS (SELECT 1 FROM `tabShelf Item` si WHERE si.bucket_id = se.custom_bucket_id AND si.stem_qty > 0)
		     AND NOT EXISTS (SELECT 1 FROM `tabStock Entry` d WHERE d.custom_bucket_id = se.custom_bucket_id
		                     AND d.docstatus = 1 AND d.stock_entry_type IN %(onward)s AND d.posting_date >= se.posting_date)""",
		{"rt": RECEIPT_TYPES, "onward": ONWARD_TYPES, "b": tuple(bucket_ids)},
	)
	return {r[0] for r in rows}


def harvested_day(day, farms, varieties):
	"""{(variety, length): {"harvested": stems, "not_received": stems}} for one cutting day.

	`harvested` is every stem on that day's Harvesting entries at the farms; `not_received` the part whose
	bucket has no Receiving entry since. Never older than HARVEST_SECONDS, for a screen or for saving."""
	if not farms or not varieties:
		return {}
	all_ = _cached(
		"allocation_harvest:%s:%s" % (day, tuple(sorted(farms))),
		lambda: _harvested_day(day, tuple(farms)),
		seconds=HARVEST_SECONDS,
	)
	wanted = set(varieties)
	return {k: v for k, v in all_.items() if k[0] in wanted}


def _harvested_day(day, farms):
	# the buckets received since are listed once: asked bucket by bucket, MariaDB reads each bucket's whole history
	# (buckets are used again and again), about 1.5 million index rows for one day
	rows = frappe.db.sql(
		"""
		SELECT STRAIGHT_JOIN sed.item_code AS variety,
		       COALESCE(NULLIF(sed.custom_stem_length, ''), se.custom_stem_length) AS stem_length,
		       SUM(sed.transfer_qty) AS stems,
		       SUM(CASE WHEN IFNULL(se.custom_bucket_id, '') != '' AND se.custom_bucket_id NOT IN (
		               SELECT r.custom_bucket_id
		               FROM `tabStock Entry` r FORCE INDEX (stock_entry_type_docstatus_posting_date_index)
		               WHERE r.stock_entry_type IN %(rt)s AND r.docstatus = 1 AND r.posting_date >= %(d)s
		                 AND r.custom_bucket_id IS NOT NULL)
		           THEN sed.transfer_qty ELSE 0 END) AS not_received
		FROM `tabStock Entry` se FORCE INDEX (stock_entry_type_docstatus_posting_date_index)
		INNER JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.stock_entry_type = 'Harvesting' AND se.docstatus = 1 AND se.posting_date = %(d)s
		  AND se.farm IN %(farms)s
		GROUP BY sed.item_code, stem_length
		""",
		{"rt": RECEIPT_TYPES, "d": day, "farms": tuple(farms)},
		as_dict=True,
	)
	out = defaultdict(lambda: {"harvested": 0.0, "not_received": 0.0})
	for r in rows:
		k = (r.variety, r.stem_length or "")
		out[k]["harvested"] += float(r.stems or 0)
		out[k]["not_received"] += float(r.not_received or 0)
	return dict(out)


# ---------------------------------------------------------------- past harvests, for the rolling forecast

#: A past day's harvest hardly changes: it is kept a day, read ahead every night (warm_past_harvests) and forgotten
#: when a Harvesting entry of that day is submitted or cancelled (forget_harvest).
PAST_HARVEST_SECONDS = 26 * 3600
#: The last days still get late entries, and today is still being cut: kept 15 minutes.
RECENT_HARVEST_SECONDS = 900
RECENT_DAYS = 2
#: Days read ahead: the 4 weeks behind every cutting day of last week, this week and the next.
WARM_DAYS = 42


def _past_key(day):
	return f"packhouse_past_harvest:{getdate(day)}"


def past_harvests(days, again=False):
	"""[(farm, variety, length, stems)] harvested on these days, every farm. Each day is kept on its own, so the days
	of a week's rolling forecast are shared by every farm, variety and cutting day that counts on them."""
	days = sorted({getdate(d) for d in days})
	kept = {d: None if again else frappe.cache.get_value(_past_key(d)) for d in days}
	missing = [d for d in days if kept[d] is None]
	if missing:
		for d in missing:
			kept[d] = []
		for d, farm, variety, length, stems in frappe.db.sql(
			"""SELECT se.posting_date, IFNULL(se.custom_farm, se.farm) AS cut_farm, sed.item_code,
			          COALESCE(NULLIF(sed.custom_stem_length, ''), se.custom_stem_length, '') AS len,
			          SUM(sed.transfer_qty)
			   FROM `tabStock Entry` se FORCE INDEX (stock_entry_type_docstatus_posting_date_index)
			   INNER JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
			   WHERE se.stock_entry_type = 'Harvesting' AND se.docstatus = 1 AND se.posting_date IN %(d)s
			   GROUP BY se.posting_date, cut_farm, sed.item_code, len""",
			{"d": tuple(missing)},
		):
			kept[getdate(d)].append((farm, variety, length, float(stems or 0)))
		recent = getdate(add_days(today(), -RECENT_DAYS))
		for d in missing:
			frappe.cache.set_value(
				_past_key(d),
				kept[d],
				expires_in_sec=RECENT_HARVEST_SECONDS if d >= recent else PAST_HARVEST_SECONDS,
			)
	return [r for d in days for r in kept[d]]


def warm_past_harvests():
	"""Daily job: the past harvests read ahead, so no planner waits for them."""
	for back in range(1, WARM_DAYS + 1):
		past_harvests([add_days(today(), -back)], again=True)


def forget_harvest(doc, method=None):
	"""Stock Entry submitted or cancelled: a Harvesting entry's day is read again (now, and once it is committed)."""
	if doc.stock_entry_type != "Harvesting" or not doc.posting_date:
		return
	key = _past_key(doc.posting_date)
	frappe.cache.delete_value(key)
	frappe.db.after_commit.add(lambda: frappe.cache.delete_value(key))
