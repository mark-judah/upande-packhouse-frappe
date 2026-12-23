"""What is left of a bucket's current fill to shelve, per variety and stem length.

A spray bucket is received with its bunches' own lengths (one Receiving row per variety and length), and a bucket
is often shelved again after part of it was issued (a split, a pick that took some stems, a move to another shelf).
Shelving must put back exactly what is still in the bucket: each variety at each length it was received at, less
every stem that has left the bucket since that receipt (issued, discarded, rejected). Rebuilding the shelf from the
receipt alone put issued stems back on the shelf, where they were allocated and issued again.
"""

import frappe
from frappe.utils import flt

#: stock entries whose stems physically left the bucket
LEFT_THE_BUCKET = (
	"Issuing From Cold Store",
	"Issue From The Cold Store",
	"Offline Issuing",
	"Discard",
	"Coldroom Rejects",
	"Quarantine Rejects",
)

TOLERANCE = 0.001


def fill_rows(bucket_id, receiving_doc, default_length=None):
	"""[{item_code, stem_length, qty, received, s_warehouse, t_warehouse}] of `receiving_doc`'s fill of `bucket_id`
	still in the bucket: one row per variety and stem length (a receiving row's own length, else the receipt's,
	else `default_length`), in receiving order, less what left the bucket since the receipt. Rows with nothing left
	are kept with qty 0, so a caller can say what went."""
	rows = {}
	for ri in receiving_doc.items or []:
		length = (
			ri.get("custom_stem_length") or receiving_doc.get("custom_stem_length") or default_length or ""
		)
		key = (ri.item_code, length)
		row = rows.get(key)
		if not row:
			row = rows[key] = {
				"item_code": ri.item_code,
				"stem_length": length,
				"qty": 0.0,
				"received": 0.0,
				"s_warehouse": ri.s_warehouse,
				"t_warehouse": ri.t_warehouse,
			}
		row["qty"] += flt(ri.qty)
		row["received"] += flt(ri.qty)
	for item_code, length, qty in left_since(bucket_id, receiving_doc.creation):
		_take(rows, item_code, length, flt(qty))
	for row in rows.values():
		row["qty"] = max(round(row["qty"]), 0)
		row["received"] = round(row["received"])
	return list(rows.values())


_LEFT_SINCE = """SELECT sed.item_code,
	COALESCE(NULLIF(sed.custom_stem_length, ''), NULLIF(se.custom_stem_length, ''), soi.custom_length, ''),
	SUM(sed.qty)
FROM `tabStock Entry` se
JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
LEFT JOIN `tabSales Order Item` soi ON soi.name = se.custom_issued_to
WHERE se.docstatus = 1
  AND se.stock_entry_type IN %(types)s
  AND se.creation >= %(since)s
  AND (sed.custom_bucket_id = %(b)s
       OR (IFNULL(sed.custom_bucket_id, '') = '' AND se.custom_bucket_id = %(b)s))
GROUP BY 1, 2"""

# a site whose Stock Entry rows carry no length of their own (its custom field is not installed)
_LEFT_SINCE_NO_ROW_LENGTH = """SELECT sed.item_code,
	COALESCE(NULLIF(se.custom_stem_length, ''), soi.custom_length, ''),
	SUM(sed.qty)
FROM `tabStock Entry` se
JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
LEFT JOIN `tabSales Order Item` soi ON soi.name = se.custom_issued_to
WHERE se.docstatus = 1
  AND se.stock_entry_type IN %(types)s
  AND se.creation >= %(since)s
  AND (sed.custom_bucket_id = %(b)s
       OR (IFNULL(sed.custom_bucket_id, '') = '' AND se.custom_bucket_id = %(b)s))
GROUP BY 1, 2"""


def left_since(bucket_id, since):
	"""[(item_code, stem_length, stems)] that left `bucket_id` since `since`: a row's own length, else its order
	line's length, else blank (unknown)."""
	needed = (
		("Stock Entry", "custom_bucket_id"),
		("Stock Entry", "custom_stem_length"),
		("Stock Entry", "custom_issued_to"),
		("Stock Entry Detail", "custom_bucket_id"),
		("Sales Order Item", "custom_length"),
	)
	if not all(frappe.db.has_column(dt, col) for dt, col in needed):
		return []  # a site without the bucket fields records nothing leaving a bucket
	query = (
		_LEFT_SINCE
		if frappe.db.has_column("Stock Entry Detail", "custom_stem_length")
		else _LEFT_SINCE_NO_ROW_LENGTH
	)
	return frappe.db.sql(query, {"b": bucket_id, "since": since, "types": LEFT_THE_BUCKET})


def _take(rows, item_code, length, qty):
	"""Takes `qty` of `item_code` off its rows: its own length first, then the fullest of the others."""
	own = [r for (item, ln), r in rows.items() if item == item_code and ln == length]
	others = sorted(
		(r for (item, ln), r in rows.items() if item == item_code and ln != length),
		key=lambda r: -r["qty"],
	)
	for row in own + others:
		if qty <= TOLERANCE:
			return
		take = min(row["qty"], qty)
		row["qty"] -= take
		qty -= take


def nothing_left_message(bucket_id, receiving_doc):
	return (
		"Nothing of bucket {0}'s receipt on {1} is left to shelve: all its stems were issued or discarded. "
		"A refilled bucket must be harvested and received again."
	).format(bucket_id, receiving_doc.posting_date)


RECEIVING_TYPES = ("Receiving", "Late Receipt")


def fill_left(bucket_ids):
	"""{(bucket_id, variety): stems} still in each bucket's current fill: received since its latest harvest, less
	what left it since (issued, discarded, rejected). Only a bucket-variety something has left is judged; a bucket
	harvested again and not yet received, or never received, is not. Read once per request for each bucket."""
	memo = frappe.local.request_cache["shelving_fill_left"]
	ask = tuple({b for b in bucket_ids or () if b and b not in memo})
	if ask:
		asked = {}  # a bucket id is typed in either case, and the entries' may differ from the shelf's
		for b in ask:
			memo[b] = {}
			asked.setdefault(str(b).strip().upper(), []).append(b)
		for bucket, variety, received, gone in frappe.db.sql(
			"""SELECT h.b, sed.item_code,
				SUM(CASE WHEN se.stock_entry_type IN %(recv)s THEN sed.qty ELSE 0 END),
				SUM(CASE WHEN se.stock_entry_type IN %(gone)s THEN sed.qty ELSE 0 END)
			FROM (SELECT custom_bucket_id AS b, MAX(creation) AS at FROM `tabStock Entry`
			      WHERE docstatus = 1 AND stock_entry_type = 'Harvesting' AND custom_bucket_id IN %(b)s
			      GROUP BY custom_bucket_id) h
			JOIN `tabStock Entry` se ON se.custom_bucket_id = h.b AND se.docstatus = 1 AND se.creation >= h.at
			JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
			GROUP BY h.b, sed.item_code""",
			{"b": ask, "recv": RECEIVING_TYPES, "gone": LEFT_THE_BUCKET},
		):
			if flt(received) > TOLERANCE and flt(gone) > TOLERANCE:
				for b in asked.get(str(bucket).strip().upper(), ()):
					memo[b][variety] = max(flt(received) - flt(gone), 0.0)
	return {(b, v): q for b in bucket_ids or () if b in memo for v, q in memo[b].items()}


def cap_to_fill(rows, bucket="bucket_id", variety="variety", qty="stems"):
	"""Caps each row's `qty` to what its bucket's current fill still holds of the variety (fill_left), fullest
	row first; returns {id(row): stems taken off}. A stale shelf row (its stems issued already) keeps its place on
	the shelf, but its stems are not there to allocate."""
	left = fill_left({r[bucket] for r in rows})
	off = {}
	for r in sorted(rows, key=lambda r: -flt(r[qty])):
		key = (r[bucket], r[variety])
		if key not in left:
			continue
		keep = min(flt(r[qty]), left[key])
		left[key] -= keep
		if flt(r[qty]) - keep > TOLERANCE:
			off[id(r)] = flt(r[qty]) - keep
	return off


def over_issue(bucket_id, wanted):
	"""Why issuing `wanted` ({item_code: stems}) from `bucket_id` would take stems its current fill no longer holds
	(they were issued or discarded already), or None. Judged per variety against the bucket's latest receipt; a
	bucket harvested again since (its new fill not received yet), a variety not on that receipt or a bucket never
	received is not judged."""
	recv = frappe.get_all(
		"Stock Entry",
		filters={"custom_bucket_id": bucket_id, "docstatus": 1, "stock_entry_type": ["in", RECEIVING_TYPES]},
		fields=["name", "creation"],
		order_by="creation desc",
		limit=1,
	)
	if not recv or frappe.db.exists(
		"Stock Entry",
		{
			"custom_bucket_id": bucket_id,
			"docstatus": 1,
			"stock_entry_type": "Harvesting",
			"creation": [">", recv[0].creation],
		},
	):
		return None
	doc = frappe.get_doc("Stock Entry", recv[0].name)
	left = {}
	for row in fill_rows(bucket_id, doc):
		left[row["item_code"]] = left.get(row["item_code"], 0) + row["qty"]
	for item_code, qty in wanted.items():
		if item_code in left and flt(qty) > left[item_code] + TOLERANCE:
			return (
				"Bucket {0} holds {1} stems of {2} from its receipt on {3}; this pick needs {4}. "
				"The rest were issued or discarded already."
			).format(bucket_id, left[item_code], item_code, doc.posting_date, int(flt(qty)))
	return None
