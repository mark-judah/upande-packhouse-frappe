# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Bucket Replacement — the record of a requested bucket swapped for another one
# (sales_allocation._replace_requested_bucket). It says which bucket was replaced,
# why, by whom, where it should have been, the order and truck it was meant for and
# the stock entries that traded the two. The replaced bucket stays "Open" (missing)
# until it is shelved again or issued (Found), or someone marks it Discarded / Written Off.

from datetime import timedelta

import frappe
from frappe import _

REASONS = ("Missing", "Damaged", "Wrong variety", "Issued offline", "Quality issue", "Other")
RESOLUTIONS = ("Found", "Discarded", "Written Off")


def record(
	old_bucket,
	new_bucket,
	anchor,
	rows,
	farm,
	opl_name,
	new_shelf,
	stems,
	stock_entries,
	reason=None,
	notes=None,
	extra=None,
):
	"""Create the replacement record (inside the swap's transaction). `extra` sets
	further fields -- the quality-issue section (packing_quality). `farm` finds the trip bringing the replacement;
	the record's farm is where the old bucket was missed when the swap says so (frappe.flags.replacement_missed_at)."""
	missed_at = frappe.flags.get("replacement_missed_at") or farm
	opl = frappe.db.get_value("Order Pick List", opl_name, ["order_name", "sales_order"], as_dict=True) or {}
	trip = frappe.db.sql(
		"""SELECT t.name, t.vehicle FROM `tabBucket Request Trip` t
		JOIN `tabBucket Request Trip Order` o ON o.parent = t.name
		WHERE o.order_pick_list = %s AND IFNULL(o.farm, '') = %s
		  AND t.status IN ('Draft', 'Requested', 'Scheduled', 'Dispatched')
		ORDER BY t.creation DESC LIMIT 1""",
		(opl_name, farm or ""),
		as_dict=True,
	)
	doc = frappe.get_doc(
		{
			"doctype": "Bucket Replacement",
			"old_bucket": old_bucket,
			"new_bucket": new_bucket,
			"status": "Open",
			"reason": reason if reason in REASONS else "Missing",
			"notes": notes or "",
			"order_pick_list": opl_name,
			"order_name": opl.get("order_name") or opl_name,
			"sales_order": opl.get("sales_order"),
			"farm": missed_at if missed_at and frappe.db.exists("Farm", missed_at) else None,
			"item_code": anchor.item_code,
			"stem_length": anchor.get("stem_length") or "",
			"stems": stems,
			"expected_shelf": anchor.get("shelf") or "",
			"new_shelf": new_shelf or "",
			"trip": trip[0].name if trip else None,
			"vehicle": trip[0].vehicle if trip and trip[0].vehicle else None,
			"reported_by": frappe.session.user,
			"reported_at": frappe.utils.now(),
			"stock_entries": ", ".join(e for e in stock_entries if e),
			**(extra or {}),
		}
	)
	# reported from the app (missing, damaged, wrong variety, issued offline): the shelf scanned and its photo
	from upande_packhouse.api import not_found_report

	doc.update(not_found_report.for_replacement())
	if doc.reason == "Missing":
		hit = already_issued(
			[
				{
					"name": "_",
					"old_bucket": old_bucket,
					"reported_at": doc.reported_at,
					"order_pick_list": opl_name,
				}
			]
		).get("_")
		if hit:
			doc.status = "Found"
			doc.resolved_at = doc.reported_at
			doc.resolution = issued_text(hit)
	doc.insert(ignore_permissions=True)
	not_found_report.attach_photo(doc.get("shelf_photo"), "Bucket Replacement", doc.name, "shelf_photo")
	return doc.name


ISSUED_LOOKBACK_DAYS = 2


def already_issued(reports):
	"""{report name: the pick list the bucket was already issued to} for missing reports whose bucket had been
	issued to another order before it was reported (in the same journey: not harvested again in between) -- the
	bucket was not missing, the order that reported it was simply too late for it.

	`reports`: dicts with name, old_bucket (or bucket), reported_at, order_pick_list."""
	reps = [
		r
		for r in reports
		if (r.get("old_bucket") or r.get("bucket")) and r.get("reported_at") and r.get("name")
	]
	if not reps:
		return {}
	ats = [frappe.utils.get_datetime(r["reported_at"]) for r in reps]
	lo = min(ats) - timedelta(days=ISSUED_LOOKBACK_DAYS)
	hi = max(ats)
	buckets = sorted({(r.get("old_bucket") or r.get("bucket")).upper() for r in reps})
	issues, harvests = {}, {}
	for i in range(0, len(buckets), 1000):
		chunk = tuple(buckets[i : i + 1000])
		for x in frappe.db.sql(
			"""SELECT UPPER(pli.bucket) AS bucket, pli.parent AS opl, MAX(pli.issued_at) AS issued_at,
			       MAX(pli.team) AS team, SUM(pli.stock_qty) AS stems, opl.order_name, opl.sales_order
			FROM `tabPick List Item` pli
			JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
			WHERE pli.bucket IN %(b)s AND pli.issued = 1 AND pli.issued_at BETWEEN %(lo)s AND %(hi)s
			GROUP BY UPPER(pli.bucket), pli.parent, opl.order_name, opl.sales_order""",
			{"b": chunk, "lo": lo, "hi": hi},
			as_dict=True,
		):
			issues.setdefault(x.bucket, []).append(x)
		for x in frappe.db.sql(
			"""SELECT UPPER(custom_bucket_id) AS bucket, TIMESTAMP(posting_date, posting_time) AS at
			FROM `tabStock Entry`
			WHERE docstatus = 1 AND stock_entry_type = 'Harvesting' AND custom_bucket_id IN %(b)s
			  AND posting_date BETWEEN %(lo)s AND %(hi)s""",
			{"b": chunk, "lo": lo.date(), "hi": hi.date()},
			as_dict=True,
		):
			harvests.setdefault(x.bucket, []).append(x.at)
	out = {}
	for r, at in zip(reps, ats, strict=True):
		b = (r.get("old_bucket") or r.get("bucket")).upper()
		hit = None
		for x in issues.get(b, []):
			t = frappe.utils.get_datetime(x.issued_at)
			if x.opl == r.get("order_pick_list") or not (
				at - timedelta(days=ISSUED_LOOKBACK_DAYS) <= t <= at
			):
				continue
			if any(t < h <= at for h in harvests.get(b, [])):
				continue  # harvested again since: that issue was an earlier journey
			if not hit or t > frappe.utils.get_datetime(hit.issued_at):
				hit = x
		if hit:
			out[r["name"]] = {
				"opl": hit.opl,
				"order": hit.order_name or hit.sales_order or hit.opl,
				"issued_at": str(hit.issued_at),
				"team": hit.team or "",
				"stems": int(hit.stems or 0),
			}
	return out


#: stock entries that discard a bucket's stems
#: how far before a missing report a discard of the bucket is looked for (a bucket can wait on a request for days)
DISCARD_LOOKBACK_DAYS = 14
#: and how far after it: found later in a discard, it was there to discard
DISCARD_AFTER_DAYS = 3
DISCARD_ENTRIES = ("Discard", "Coldroom Rejects", "Grade B Transfer")


def already_discarded(reports):
	"""{report name: how the bucket was discarded} for missing reports whose bucket was discarded in the same
	journey -- the same variety, no harvest of it between the discard and the report (bucket ids are reused): on a
	submitted Discard Request, scanned out as discarded, or a discard stock entry -- up to DISCARD_LOOKBACK_DAYS
	before the report or DISCARD_AFTER_DAYS after it. It was not missing: it went to discard.

	`reports`: dicts with name, old_bucket (or bucket), item_code (or variety), reported_at."""
	reps = [
		r
		for r in reports
		if (r.get("old_bucket") or r.get("bucket")) and r.get("reported_at") and r.get("name")
	]
	if not reps:
		return {}
	ats = [frappe.utils.get_datetime(r["reported_at"]) for r in reps]
	lo = min(ats) - timedelta(days=DISCARD_LOOKBACK_DAYS)
	buckets = sorted({(r.get("old_bucket") or r.get("bucket")).upper() for r in reps})
	discards, harvests = {}, {}
	for i in range(0, len(buckets), 1000):
		chunk = tuple(buckets[i : i + 1000])
		for x in frappe.db.sql(
			"""SELECT UPPER(b.bucket_id) AS bucket, b.variety, d.name AS ref, d.creation AS at,
			       IF(b.discarded = 1, 'Discarded', 'On discard request') AS how
			FROM `tabDiscard Request Bucket` b
			JOIN `tabDiscard Request` d ON d.name = b.parent
			WHERE b.bucket_id IN %(b)s AND (d.docstatus = 1 OR b.discarded = 1) AND d.creation >= %(lo)s""",
			{"b": chunk, "lo": lo},
			as_dict=True,
		):
			discards.setdefault(x.bucket, []).append(x)
		for x in frappe.db.sql(
			"""SELECT UPPER(e.custom_bucket_id) AS bucket, d.item_code AS variety, e.name AS ref,
			       TIMESTAMP(e.posting_date, e.posting_time) AS at, e.stock_entry_type AS how
			FROM `tabStock Entry` e
			JOIN `tabStock Entry Detail` d ON d.parent = e.name
			WHERE e.docstatus = 1 AND e.stock_entry_type IN %(t)s AND e.custom_bucket_id IN %(b)s
			  AND e.posting_date >= %(lo)s
			GROUP BY e.name, d.item_code""",
			{"b": chunk, "t": DISCARD_ENTRIES, "lo": lo.date()},
			as_dict=True,
		):
			discards.setdefault(x.bucket, []).append(x)
		for x in frappe.db.sql(
			"""SELECT UPPER(custom_bucket_id) AS bucket, TIMESTAMP(posting_date, posting_time) AS at
			FROM `tabStock Entry`
			WHERE docstatus = 1 AND stock_entry_type = 'Harvesting' AND custom_bucket_id IN %(b)s
			  AND posting_date >= %(lo)s""",
			{"b": chunk, "lo": lo.date()},
			as_dict=True,
		):
			harvests.setdefault(x.bucket, []).append(frappe.utils.get_datetime(x.at))
	out = {}
	for r, at in zip(reps, ats, strict=True):
		b = (r.get("old_bucket") or r.get("bucket")).upper()
		variety = r.get("item_code") or r.get("variety")
		best = None
		for x in discards.get(b, []):
			t = frappe.utils.get_datetime(x.at)
			if variety and x.variety and x.variety != variety:
				continue
			if not (
				at - timedelta(days=DISCARD_LOOKBACK_DAYS) <= t <= at + timedelta(days=DISCARD_AFTER_DAYS)
			):
				continue
			lo_t, hi_t = min(t, at), max(t, at)
			if any(lo_t < h <= hi_t for h in harvests.get(b, [])):
				continue  # harvested in between: another journey of the bucket id
			if not best or abs((t - at).total_seconds()) < abs(
				(frappe.utils.get_datetime(best.at) - at).total_seconds()
			):
				best = x
		if best:
			out[r["name"]] = _("{0} ({1}, {2})").format(
				best.how, best.ref, frappe.utils.format_datetime(best.at, "dd-MM HH:mm")
			)
	return out


def issued_text(hit):
	when = frappe.utils.format_datetime(hit["issued_at"], "dd-MM HH:mm")
	if hit.get("stems"):
		return _("Issued {0} stems to {1} at {2}").format(hit["stems"], hit["order"], when)
	return _("Issued to {0} at {1}").format(hit["order"], when)


def mark_found(bucket_id, shelf=None, farm=None, resolution=None, since=None, status="Found"):
	"""The replaced bucket turned up (shelved again, issued on another pick list, discarded): close its open
	records as `status` (Found, or Discarded). `resolution` says where; default the shelf. `since`: only records
	made after it (the receiving of the flowers in hand -- a bucket id is reused, an older report is another fill's)."""
	found = []
	filters = {"old_bucket": bucket_id, "status": "Open"}
	if since:
		filters["creation"] = (">=", since)
	for name in frappe.get_all("Bucket Replacement", filters=filters, pluck="name"):
		frappe.db.set_value(
			"Bucket Replacement",
			name,
			{
				"status": status if status in RESOLUTIONS else "Found",
				"resolved_by": frappe.session.user,
				"resolved_at": frappe.utils.now(),
				"resolution": resolution
				or _("Shelved on {0}{1}").format(shelf or "?", f" ({farm})" if farm else ""),
			},
		)
		found.append(name)
	return found


@frappe.whitelist(methods=["POST"])
def resolveBucketReplacement(
	name: str | None = None, status: str | None = None, resolution: str | None = None
):
	"""Close an open replacement by hand: Found, Discarded or Written Off."""
	if not name or not frappe.db.exists("Bucket Replacement", name):
		frappe.throw(_("Replacement not found."))
	if status not in RESOLUTIONS:
		frappe.throw(_("Status must be one of {0}.").format(", ".join(RESOLUTIONS)))
	frappe.db.set_value(
		"Bucket Replacement",
		name,
		{
			"status": status,
			"resolved_by": frappe.session.user,
			"resolved_at": frappe.utils.now(),
			"resolution": resolution or status,
		},
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	return {"name": name, "status": status}


def for_bucket(bucket_id):
	"""Every replacement the bucket took part in (as the replaced or the replacement one)."""
	return frappe.get_all(
		"Bucket Replacement",
		or_filters=[["old_bucket", "=", bucket_id], ["new_bucket", "=", bucket_id]],
		fields=[
			"name",
			"old_bucket",
			"new_bucket",
			"status",
			"reason",
			"notes",
			"order_pick_list",
			"order_name",
			"farm",
			"item_code",
			"stem_length",
			"stems",
			"expected_shelf",
			"new_shelf",
			"trip",
			"vehicle",
			"reported_by",
			"reported_at",
			"resolved_at",
			"resolution",
			"scanned_shelf",
			"shelf_photo",
			"replacement_source",
			"transfer_priority",
			"defect",
		],
		order_by="reported_at desc",
	)


def open_replacements():
	"""Replaced buckets still unaccounted for (status Open), newest first."""
	return frappe.get_all(
		"Bucket Replacement",
		filters={"status": "Open"},
		fields=[
			"name",
			"old_bucket",
			"new_bucket",
			"reason",
			"order_name",
			"order_pick_list",
			"farm",
			"item_code",
			"stem_length",
			"stems",
			"expected_shelf",
			"reported_by",
			"reported_at",
			"vehicle",
		],
		order_by="reported_at desc",
		limit_page_length=500,
	)
