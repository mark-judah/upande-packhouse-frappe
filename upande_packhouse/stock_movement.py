"""Physical stock movement for the packhouse flow.

Everything between Receiving and Packing used to be metadata only: shelving,
allocation, picking and issuing wrote to `Shelf Item` / `Pick List Item` /
`Bucket Allocation Status` and never touched the ledger, so stems piled up in
the farm receiving cold stores forever.

This module is the single place where flowers actually move. Routing is driven
by the `SO Warehouse Mapping` doctype, keyed on business unit, e.g. Roses. Each
leg posts as its own named Stock Entry Type (all sharing
`purpose = "Material Transfer"`), named for the operator's own vocabulary
rather than this module's internal stage labels:

    source_warehouse -> transfer_to -> delivery_warehouse -> packhouse
                        -> dispatch_cold_store -> delivery_truck
  stage: (Arrival)         (Sold)                (Packing)
                        (Dispatch)              (Loading)
   type: Remote Transfers   Move To Graded Sold  Issuing From Cold Store
                          Packing               Dispatch

Each mapping row spells out the whole pipeline for one source warehouse; a blank
column simply has no leg for that stage. For Roses that reads:

    Simotwo/Torongo/Chepsito/Kaptumbo Receiving --Remote Transfers--> Kapkolia Receiving
    Kapkolia Receiving --Move To Graded Sold--> Kapkolia Graded Sold
                       --Issuing From Cold Store--> Kapkolia Packhouse Store
                       --Packing--> Kapkolia Dispatch Coldroom
                       --Dispatch--> Delivery Truck
    Karen Receiving --Move To Graded Sold--> Karen Graded Sold -> Karen Packhouse Store -> ...

The **Sold** leg is the sale: it is stamped with the Sales Order Item, allocation
stops there, and every later leg belongs to that same order. The Arrival leg is
order-agnostic — the truck brings the whole bucket before anyone has bought it.

**One Stock Entry per variety per stem length.** Moving three buckets of
Snowflake 62cm for one order is one entry with three lines, not three entries.
The bucket lives on the line (`Stock Entry Detail.custom_bucket_id`); on a site
where that field has not been created yet the module falls back to one entry
per bucket, so nothing breaks before the patch runs.

Quantities are tracked **per bucket**, never off the shared `Bin`: a cold store
holds thousands of buckets, so "has this bucket already moved?" can only be
answered from the bucket's own Stock Entry history.
"""

from collections import OrderedDict

import frappe
from frappe import _
from frappe.utils import flt, nowdate, nowtime

from upande_packhouse.permissions import STAFF, guard

MAPPING_DT = "SO Warehouse Mapping"

# Every leg posts with `purpose = "Material Transfer"` (set on each Stock Entry
# Type master below), but each STAGE gets its own named Stock Entry Type so a
# report/list view can tell legs apart without reading warehouses or remarks.
# What a leg physically means is still carried by its stage + warehouses and
# (from the sale onwards) the Sales Order Item on `custom_issued_to` -- the
# type name is a label for humans, not something code branches on.
#
# NOTE: the internal stage name (2nd tuple element, used everywhere else in
# this module as SALE_STAGE / ARRIVAL_STAGE / LAST_STAGE / stage= kwargs) and
# the Stock Entry Type name (3rd element) are deliberately NOT the same string
# past the first two rows -- the type names follow the operator's own
# vocabulary for each leg, not this module's stage labels:
#   stage "Sold"     (source        -> Graded Sold)      -> type "Move To Graded Sold"
#   stage "Packing"  (Graded Sold   -> Packhouse)         -> type "Issuing From Cold Store"
#   stage "Dispatch" (Packhouse     -> Dispatch Cold Rm)  -> type "Packing"
#   stage "Loading"  (Dispatch Cold Rm -> Delivery Truck) -> type "Dispatch"
TYPE_REMOTE_TRANSFER = "Remote Transfers"
#: The Sold leg's type. This REVIVES the original name (it briefly lived as
#: "Graded Sold" during the rename, then reverted) -- it is the live type for
#: every new Sold-leg entry, not just a legacy one recognised on old history.
TYPE_TO_SOLD = "Move To Graded Sold"
TYPE_ISSUING = "Issuing From Cold Store"
TYPE_PACKING = "Packing"
TYPE_DISPATCH = "Dispatch"

#: Legacy: the shared generic type these five named ones replaced. Still
#: recognised when reading history back, never used for new entries.
TYPE_HOP = "Material Transfer"

RECEIVING_TYPES = ("Receiving", "Late Receipt")

MAX_HOPS = 5  # cycle / runaway guard
QTY_TOLERANCE = 0.001


# ============================================================
# MAPPING
# ============================================================
#: The pipeline a bucket walks, in order. Each entry is
#: (SO Warehouse Mapping Item fieldname, stage name, Stock Entry Type).
#: A row that leaves a column blank simply has no leg for that stage.
STAGES = (
	("transfer_to", "Arrival", TYPE_REMOTE_TRANSFER),
	("delivery_warehouse", "Sold", TYPE_TO_SOLD),
	("packhouse", "Packing", TYPE_ISSUING),
	("dispatch_cold_store", "Dispatch", TYPE_PACKING),
	("delivery_truck", "Loading", TYPE_DISPATCH),
)

STAGE_NAMES = tuple(stage for _f, stage, _t in STAGES)
ARRIVAL_STAGE = "Arrival"
SALE_STAGE = "Sold"  # allocation stops here — this leg is the sale
LAST_STAGE = STAGE_NAMES[-1]


def lock_bucket(bucket_id):
	"""Hold one bucket for this transaction: a second scan of it (a resend, a second scanner) waits here until this
	one commits, then reads what this one did. Locks the bucket's first stock entry row -- the same row for every
	caller -- so issuing, shelving and releasing a bucket never run side by side."""
	if bucket_id:
		frappe.db.sql(
			"""SELECT name FROM `tabStock Entry` WHERE custom_bucket_id = %s
			ORDER BY name LIMIT 1 FOR UPDATE""",
			bucket_id,
		)


def load_mapping(business_unit):
	"""{source_warehouse: <SO Warehouse Mapping Item row as a dict>}, read once per request or job: a
	release walks the route of every bucket of every order, hundreds of times."""
	memo = frappe.flags.setdefault("so_warehouse_mapping", {})
	if business_unit not in memo:
		memo[business_unit] = _load_mapping(business_unit)
	return memo[business_unit]


def _load_mapping(business_unit):
	"""{source_warehouse: <SO Warehouse Mapping Item row as a dict>}.

	Duplicate rows for the same source are tolerated: the first row wins, and
	any column it leaves blank is filled from a later row for the same source.
	"""
	if not business_unit:
		frappe.throw(_("Business Unit is required to resolve warehouse routing"))

	name = frappe.db.get_value(MAPPING_DT, {"business_unit": business_unit})
	if not name:
		frappe.throw(f"No {MAPPING_DT} configured for business unit {business_unit}")

	columns = [field for field, _stage, _type in STAGES]
	table = {}
	for row in frappe.get_doc(MAPPING_DT, name).items:
		if not row.source_warehouse:
			continue
		entry = table.setdefault(row.source_warehouse, {})
		for column in columns:
			# Several of these are newer fields; `.get()` keeps the module
			# working against a mapping that predates them.
			if not entry.get(column) and row.get(column):
				entry[column] = row.get(column)
	# A farm's Grade B warehouse (Quality B stems, moved there by an approved discard) goes on the same route as
	# the farm's own store, unless the mapping gives it a row of its own.
	farms = _warehouse_farms(list(table))
	for wh, farm in frappe.db.sql(
		"SELECT name, custom_farm FROM `tabWarehouse` WHERE name LIKE %s AND IFNULL(custom_farm, '') != ''",
		"% Grade B - %",
	):
		if wh in table:
			continue
		own = next((src for src in table if (farms.get(src) or "").lower() == farm.lower()), None)
		if own:
			table[wh] = dict(table[own])
	return table


def _warehouse_farms(warehouses):
	"""{warehouse: its farm}, cached for the request (resolve_route asks per mapping row)."""
	cached = getattr(frappe.local, "_sm_warehouse_farms", None)
	if cached is None:
		cached = frappe.local._sm_warehouse_farms = {}
	missing = [w for w in warehouses if w not in cached]
	if missing:
		cached.update(dict.fromkeys(missing))
		for name, farm in frappe.db.sql(
			"SELECT name, custom_farm FROM `tabWarehouse` WHERE name IN %(w)s", {"w": tuple(missing)}
		):
			cached[name] = farm
	return cached


def _farm_home_source(table, farm):
	"""The mapping source warehouse a sales farm packs from: its own row, the one with no
	transfer (its Receiving Cold Store), else None."""
	if not farm:
		return None
	farms = _warehouse_farms(list(table))
	for src, row in table.items():
		if row.get("transfer_to"):
			continue
		wh_farm = farms.get(src) or src.split(" ", 1)[0]
		if (wh_farm or "").lower() == farm.lower():
			return src
	return None


def resolve_route(source, business_unit, upto=SALE_STAGE, to_farm=None):
	"""The legs from `source` up to and including stage `upto`.

	Returns [{"from", "to", "stage", "type", "terminal"}, ...] — empty when the
	mapping has no row for `source`. `terminal` marks the sale leg, the one
	stamped with the Sales Order Item.

	to_farm: the sales farm a bucket goes to (its order's -- Production Settings > Remote
	Transfer Sales Farms). A bucket at another farm -- a remote farm, or another sales farm --
	gets an Arrival leg into that farm's own store, and the rest follows that farm's row,
	whatever farm the mapping row transfers to.
	"""
	if upto not in STAGE_NAMES:
		frappe.throw(f"Unknown stage '{upto}' — expected one of {', '.join(STAGE_NAMES)}")

	table = load_mapping(business_unit)
	row = table.get(source)
	if not row:
		return []

	home = _farm_home_source(table, to_farm) if to_farm else None
	# a farm's Grade B warehouse at the sales farm itself is already there: no arrival leg
	same_farm_grade_b = (
		" Grade B - " in source
		and to_farm
		and (_warehouse_farms([source]).get(source) or "").lower() == to_farm.lower()
	)
	if home and home != source and home != row.get("transfer_to") and not same_farm_grade_b:
		hops = [
			{
				"from": source,
				"to": home,
				"stage": ARRIVAL_STAGE,
				"type": TYPE_REMOTE_TRANSFER,
				"terminal": False,
			}
		]
		if upto == ARRIVAL_STAGE:
			return hops
		current, row = home, table[home]
		for field, stage, entry_type in STAGES:
			if stage == ARRIVAL_STAGE:
				continue
			target = row.get(field)
			if target and target != current:
				hops.append(
					{
						"from": current,
						"to": target,
						"stage": stage,
						"type": entry_type,
						"terminal": stage == SALE_STAGE,
					}
				)
				current = target
			if stage == upto:
				break
		return hops

	# Legacy shape: before `transfer_to` existed, an outlying farm's row pointed
	# its delivery_warehouse at the packhouse cold store, which was itself a
	# source row. Follow that chain so old mappings keep working.
	hops, seen = [], {source}
	while not row.get("transfer_to") and row.get("delivery_warehouse") in table:
		nxt = row["delivery_warehouse"]
		if nxt in seen or len(hops) >= MAX_HOPS:
			frappe.throw(f"Warehouse mapping loops at {nxt} ({business_unit})")
		seen.add(nxt)
		hops.append(
			{
				"from": source,
				"to": nxt,
				"stage": ARRIVAL_STAGE,
				"type": TYPE_REMOTE_TRANSFER,
				"terminal": False,
			}
		)
		source, row = nxt, table[nxt]

	if hops and upto == ARRIVAL_STAGE:
		return hops

	current = source
	for field, stage, entry_type in STAGES:
		if hops and stage == ARRIVAL_STAGE:
			continue  # already walked above by the legacy chain
		target = row.get(field)
		if target and target != current:
			hops.append(
				{
					"from": current,
					"to": target,
					"stage": stage,
					"type": entry_type,
					"terminal": stage == SALE_STAGE,
				}
			)
			current = target
		if stage == upto:
			break

	return hops


def sale_targets(business_unit):
	"""Every warehouse the sale leg can land in for this business unit."""
	targets = set()
	for row in load_mapping(business_unit).values():
		if row.get("delivery_warehouse"):
			targets.add(row["delivery_warehouse"])
	return targets


def stage_warehouse(source, business_unit, stage=SALE_STAGE):
	"""Where `source` is supposed to have landed by the end of `stage`."""
	route = resolve_route(source, business_unit, upto=stage)
	return route[-1]["to"] if route else source


def terminal_warehouse(source, business_unit):
	"""Where the sale leg puts the stems — the Sold warehouse."""
	return stage_warehouse(source, business_unit, stage=SALE_STAGE)


# ============================================================
# LEDGER HELPERS — per bucket before packing, per box after
# ============================================================
def line_has_bucket():
	"""Is `Stock Entry Detail.custom_bucket_id` available on this site?

	Grouping several buckets into one entry is only safe once it is: without
	it, a grouped entry cannot say which bucket moved which stems.
	"""
	return frappe.db.has_column("Stock Entry Detail", "custom_bucket_id")


def _bucket_expr():
	"""Line bucket where present, else the parent's — old entries stamp only the
	parent, grouped entries stamp only the line."""
	if line_has_bucket():
		return "COALESCE(sed.custom_bucket_id, se.custom_bucket_id)"
	return "se.custom_bucket_id"


def _bucket_lines(param="bucket"):
	"""FROM clause over the Stock Entry lines of bucket %(param)s, as `se` / `sed`.

	Matching on the COALESCE alone cannot use an index, so on a site with
	millions of Stock Entry Detail rows every balance check scanned the whole
	item's ledger (~17s each). The entries that mention the bucket are found
	first through the parent and line bucket indexes, as a derived table —
	written as `se.name IN (... UNION ...)` MariaDB runs it as a dependent
	subquery over the same rows. The COALESCE then keeps the exact line/parent
	precedence."""
	if not line_has_bucket():
		return f"""FROM `tabStock Entry` se
            JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
            WHERE se.custom_bucket_id = %({param})s"""
	return f"""FROM (
                SELECT parent AS name FROM `tabStock Entry Detail` WHERE custom_bucket_id = %({param})s
                UNION
                SELECT name FROM `tabStock Entry` WHERE custom_bucket_id = %({param})s
            ) m
            JOIN `tabStock Entry` se ON se.name = m.name
            JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
            WHERE {_bucket_expr()} = %({param})s"""


def ensure_line_bucket_field():
	"""Create `Stock Entry Detail.custom_bucket_id` on a site without it (it comes with upande_harvest's
	fixtures elsewhere). Without it every bucket of a release is its own Stock Entry (post_plans): a 16-order
	release posted 199 one-row entries, about three times the entries -- and the time -- grouping needs."""
	if line_has_bucket():
		return
	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	linked = frappe.db.exists("DocType", "Bucket QR Code")
	create_custom_field(
		"Stock Entry Detail",
		{
			"fieldname": "custom_bucket_id",
			"label": "Bucket",
			"fieldtype": "Link" if linked else "Data",
			"options": "Bucket QR Code" if linked else None,
			"insert_after": "custom_stem_length"
			if frappe.db.has_column("Stock Entry Detail", "custom_stem_length")
			else "uom",
			"in_list_view": 1,
			"search_index": 1,
			"module": "Upande Packhouse",
		},
	)


def ensure_line_bucket_index():
	"""Index `Stock Entry Detail.custom_bucket_id`, which `_bucket_lines` relies on.

	The field belongs to another app's fixtures, so its search_index is set
	with a Property Setter: without it frappe drops the index again on the
	next schema sync of Stock Entry Detail."""
	if not line_has_bucket():
		return
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	if not frappe.db.get_value(
		"Property Setter",
		{"doc_type": "Stock Entry Detail", "field_name": "custom_bucket_id", "property": "search_index"},
	):
		make_property_setter(
			"Stock Entry Detail",
			"custom_bucket_id",
			"search_index",
			"1",
			"Check",
			for_doctype=False,
			validate_fields_for_doctype=False,
		)
	if not frappe.db.get_column_index("tabStock Entry Detail", "custom_bucket_id", unique=False):
		# DDL commits implicitly on MariaDB; commit first so it does not carry half a transaction.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		frappe.db.sql_ddl(
			"ALTER TABLE `tabStock Entry Detail` ADD INDEX IF NOT EXISTS `custom_bucket_id_index` (`custom_bucket_id`)"
		)


def entry_has_box():
	"""Is `Stock Entry.custom_box_label` available on this site?

	Packing merges several buckets into one box, so from Stage onwards the box
	is the only handle on the stems. The field is not created by this app —
	where a site has not had it added, the box legs simply cannot answer "has
	this box already moved?" and fall back to the warehouse-wide Bin.
	"""
	return frappe.db.has_column("Stock Entry", "custom_box_label")


def _ledger_balance(item_code, warehouse, bucket_id=None, since=None):
	"""How many stems of `item_code` this BUCKET still has in `warehouse`.

	Bin is useless for the question: a receiving cold store holds thousands of
	buckets, so a non-zero Bin says nothing about whether this particular
	bucket has already moved on.

	Deliberately bucket-only. There is no box equivalent: a box's stems sit in
	a warehouse under the BUCKETS they were packed from, so a box balance reads
	zero whether or not the box has been staged — `box_leg_posted()` is what
	answers that question. Without a bucket, fall back to the warehouse-wide
	balance rather than returning 0.0, which would silently skip a real leg.
	"""
	if not (item_code and warehouse):
		return 0.0
	if not bucket_id:
		return on_hand(item_code, warehouse)

	conditions = [
		"sed.item_code = %(item)s",
		"se.docstatus = 1",
	]
	params = {"wh": warehouse, "item": item_code, "bucket": bucket_id}
	if since:
		conditions.append("se.posting_date >= %(since)s")
		params["since"] = since

	return flt(
		# nosemgrep: frappe-sql-format-injection -- the f-string carries no request-derived value
		frappe.db.sql(
			f"""
            SELECT COALESCE(
                       SUM(CASE WHEN sed.t_warehouse = %(wh)s THEN sed.qty ELSE 0 END)
                     - SUM(CASE WHEN sed.s_warehouse = %(wh)s THEN sed.qty ELSE 0 END),
                   0)
            {_bucket_lines()}
              AND {" AND ".join(conditions)}
            """,
			params,
		)[0][0]
	)


def bucket_balance(bucket_id, item_code, warehouse, current_cycle=False):
	"""How many of THIS bucket's stems the ledger still has in `warehouse`.

	`current_cycle`: only from the bucket's latest harvest day on. A bucket ID is
	reused every harvest, and an earlier cycle moved twice (e.g. Remote Transfers
	and Offline Issuing) leaves a negative balance behind that would otherwise
	eat into the new harvest."""
	if not bucket_id:
		return 0.0
	if not current_cycle:
		return _ledger_balance(item_code, warehouse, bucket_id=bucket_id)
	since = cycle_start(bucket_id)
	here = _ledger_balance(item_code, warehouse, bucket_id=bucket_id, since=since)
	if here > QTY_TOLERANCE:
		return here
	# Re-harvested while the stems of an earlier harvest still wait here (the ID was
	# reused before they moved): this harvest has nothing here, the bucket's history does.
	# Only while this harvest has not reached here at all: once it came in and moved on,
	# a balance from an earlier harvest is not this bucket's to move again (a re-run
	# arrival or issue would carry the old harvest's stems along).
	if since and _ledger_in(item_code, warehouse, bucket_id, since) > QTY_TOLERANCE:
		return here
	full = _ledger_balance(item_code, warehouse, bucket_id=bucket_id)
	return full if full > QTY_TOLERANCE else here


def _ledger_in(item_code, warehouse, bucket_id, since):
	"""Stems of this bucket's harvest since `since` that came INTO `warehouse` (gross, before anything left)."""
	return flt(
		# nosemgrep: frappe-sql-format-injection -- the f-string carries no request-derived value
		frappe.db.sql(
			f"""
            SELECT COALESCE(SUM(sed.qty), 0)
            {_bucket_lines()}
              AND sed.item_code = %(item)s AND se.docstatus = 1 AND se.posting_date >= %(since)s
              AND sed.t_warehouse = %(wh)s
            """,
			{"wh": warehouse, "item": item_code, "bucket": bucket_id, "since": since},
		)[0][0]
	)


def cycle_start(bucket_id):
	"""The day of the bucket's latest Harvesting (any variety): where its current use starts."""
	# nosemgrep: frappe-sql-format-injection -- the f-string carries no request-derived value
	return frappe.db.sql(
		f"""SELECT MAX(se.posting_date) {_bucket_lines()}
		  AND se.docstatus = 1 AND se.stock_entry_type = 'Harvesting'""",
		{"bucket": bucket_id},
	)[0][0]


def sold_qty(bucket_id, item_code, so_item, target):
	"""This order's **net** balance of this bucket's stems in `target`.

	In minus out, restricted to entries stamped with `so_item`, so it answers
	"how many of this bucket's stems does this order have sitting here right
	now?" at any warehouse in the pipeline. Three things rely on that:

	  * the sale leg moves `qty - sold_qty(at the Sold warehouse)`, so a top-up
	    allocation moves only the increment;
	  * Packing / Dispatch / Loading move at most `sold_qty(at their source)`,
	    so one order can never carry off another order's stems from a shared
	    warehouse, and re-running a stage moves nothing;
	  * unallocation posts a reversing transfer (it cannot cancel a grouped
	    entry other buckets depend on) and the pair nets to zero here.
	"""
	if not (bucket_id and so_item and target):
		return 0.0
	return flt(
		# nosemgrep: frappe-sql-format-injection -- the f-string carries no request-derived value
		frappe.db.sql(
			f"""
            SELECT COALESCE(
                       SUM(CASE WHEN sed.t_warehouse = %(wh)s THEN sed.qty ELSE 0 END)
                     - SUM(CASE WHEN sed.s_warehouse = %(wh)s THEN sed.qty ELSE 0 END),
                   0)
            {_bucket_lines()}
              AND se.custom_issued_to = %(so_item)s
              AND sed.item_code = %(item)s
              AND se.docstatus = 1
            """,
			{"wh": target, "bucket": bucket_id, "item": item_code, "so_item": so_item},
		)[0][0]
	)


def sold_in_qty(bucket_id, item_code, so_item, target):
	"""Stems this line has EVER been sold into `target`, ignoring later outflow.

	`sold_qty` is net, which is what planning and unallocation need; but once
	packing moves stems out of the Sold warehouse the net drops to zero, and an
	OPL that has been packed must not read as un-allocated.
	"""
	if not (bucket_id and so_item and target):
		return 0.0
	return flt(
		# nosemgrep: frappe-sql-format-injection -- the f-string carries no request-derived value
		frappe.db.sql(
			f"""
            SELECT COALESCE(SUM(sed.qty), 0)
            {_bucket_lines()}
              AND se.custom_issued_to = %(so_item)s
              AND sed.item_code = %(item)s
              AND sed.t_warehouse = %(wh)s
              AND se.docstatus = 1
            """,
			{"wh": target, "bucket": bucket_id, "item": item_code, "so_item": so_item},
		)[0][0]
	)


def default_cost_center(company):
	"""A cost center for the stock lines.

	Sites with perpetual inventory reject a Stock Entry whose lines have none,
	and `Company.cost_center` is not always filled in. Where upande_packhouse
	is installed its own `apply_greenhouse_cost_center` hook overrides this on
	validate; this is only the floor.
	"""
	cost_center = frappe.db.get_value("Company", company, "cost_center")
	if cost_center:
		return cost_center
	abbr = frappe.db.get_value("Company", company, "abbr")
	for candidate in (f"Main - {abbr}", f"{company} - {abbr}"):
		if frappe.db.exists("Cost Center", candidate):
			return candidate
	return frappe.db.get_value("Cost Center", {"company": company, "is_group": 0}, "name")


def on_hand(item_code, warehouse):
	"""Warehouse-wide balance — the backstop against posting negative stock."""
	return flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"))


def receiving_warehouse(bucket_id, item_code):
	"""Where the Receiving entry put this bucket's stems."""
	row = frappe.db.sql(
		"""
        SELECT sed.t_warehouse
        FROM `tabStock Entry` se
        JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
        WHERE se.custom_bucket_id = %s
          AND sed.item_code = %s
          AND se.stock_entry_type IN %s
          AND se.docstatus = 1
        ORDER BY se.posting_date DESC, se.posting_time DESC
        LIMIT 1
        """,
		(bucket_id, item_code, RECEIVING_TYPES),
		as_dict=True,
	)
	return row[0].t_warehouse if row else None


# ============================================================
# THE ONE PRIMITIVE EVERY CALLER USES
# ============================================================
def post_transfer(
	*,
	entry_type,
	source,
	target,
	item_code,
	lines,
	farm=None,
	business_unit=None,
	stem_length=None,
	so_item=None,
	opl=None,
	box_label=None,
	remarks=None,
):
	"""Submit ONE Material Transfer for one variety at one stem length.

	`lines` is [{"bucket_id": ..., "qty": ...}, ...] — one row per contributing
	bucket. The parent carries the bucket only when the entry is single-bucket,
	so existing per-bucket reports keep working.
	"""
	lines = [dict(line) for line in lines if flt(line.get("qty")) > 0]
	if not lines or not source or not target or source == target:
		return None

	total = sum(flt(line["qty"]) for line in lines)
	available = on_hand(item_code, source)
	if available < total - QTY_TOLERANCE:
		buckets = ", ".join(str(line.get("bucket_id")) for line in lines)
		frappe.throw(
			f"{item_code} {stem_length or ''}: {total} needed in {source}, "
			f"{available} on hand (buckets {buckets})"
		)

	company = frappe.db.get_value("Warehouse", source, "company")
	purpose = frappe.db.get_value("Stock Entry Type", entry_type, "purpose") or "Material Transfer"
	buckets = {line.get("bucket_id") for line in lines}

	# Post-harvest stock entries have no greenhouse to derive a cost centre
	# from (see stock_entry_cost_center.py) -- the SOURCE warehouse carries
	# its own custom_cost_center instead. Set it directly here rather than
	# adding TYPE_HOP ("Material Transfer") to that module's doctype-wide
	# hook: "Material Transfer" is ERPNext's own generic type, reused all
	# over the system for unrelated transfers, so forcing every such entry
	# everywhere to require a warehouse-level cost centre would be a much
	# bigger, unrelated blast radius than this one route walker.
	#
	# Post-harvest warehouses (receiving cold stores, *Sold, packhouse stores,
	# dispatch coldrooms, the truck) mostly have no custom_cost_center — only
	# the greenhouses do — so falling back to the company default is the
	# difference between the pipeline running and every leg from Receiving
	# onwards throwing. Only a company with no cost centre at all is a real
	# configuration error worth stopping for.
	cost_center = frappe.db.get_value("Warehouse", source, "custom_cost_center") or default_cost_center(
		company
	)
	if not cost_center:
		frappe.throw(f"Please contact your IT administrator to add the cost center for warehouse {source}")

	se = frappe.new_doc("Stock Entry")
	se.update(
		{
			"stock_entry_type": entry_type,
			"purpose": purpose,
			"company": company,
			"posting_date": nowdate(),
			"posting_time": nowtime(),
			"set_posting_time": 1,
			"from_warehouse": source,
			"to_warehouse": target,
			"custom_bucket_id": lines[0]["bucket_id"] if len(buckets) == 1 else None,
			"farm": farm,
			"business_unit": business_unit,
			"custom_stem_length": stem_length,
			"custom_issued_to": so_item,
			"custom_opl_scanned": opl,
			"remarks": remarks,
			"cost_center": cost_center,
		}
	)
	# From Stage onwards the box, not the bucket, is what identifies the stems.
	# Stamped only where the site has the field.
	if box_label and entry_has_box():
		se.custom_box_label = box_label
	for line in lines:
		se.append(
			"items",
			{
				"item_code": item_code,
				"qty": flt(line["qty"]),
				"s_warehouse": source,
				"t_warehouse": target,
				"farm": line.get("farm") or farm,
				"business_unit": business_unit,
				"custom_stem_length": stem_length,
				"custom_bucket_id": line.get("bucket_id"),
				"cost_center": cost_center,
				"allow_zero_valuation_rate": 1,  # harvest stock is valued at 0
			},
		)
	se.insert(ignore_permissions=True)
	se.submit()
	return se.name


# ============================================================
# PLAN / POST
# ============================================================
def plan_moves(rows, business_unit, upto=SALE_STAGE, only_stage=None):
	"""Work out every leg each row needs, without posting anything.

	A row is {bucket_id, item_code, qty, source, stem_length, farm, so_item,
	opl, remarks}. `upto` is the last pipeline stage to walk;
	`only_stage` narrows it to that single leg. Returns (plans, skipped);
	`plans` are posted in hop order by `post_plans`.
	"""
	plans, skipped = [], []

	for row in rows:
		qty = flt(row.get("qty"))
		bucket_id = row.get("bucket_id")
		item_code = row.get("item_code")
		if qty <= 0 or not bucket_id or not item_code:
			continue

		for depth, hop in enumerate(
			resolve_route(row["source"], business_unit, upto=upto, to_farm=row.get("to_farm"))
		):
			if only_stage and hop["stage"] != only_stage:
				continue

			so_item = row.get("so_item")

			if hop["terminal"]:
				# The sale: move what this line has not been sold yet.
				move = qty - sold_qty(bucket_id, item_code, so_item, hop["to"])
				if move <= QTY_TOLERANCE:
					skipped.append({**hop, "bucket_id": bucket_id, "reason": "already sold"})
					continue
			elif hop["stage"] == ARRIVAL_STAGE:
				# Pre-sale: the truck moves the bucket, not an order's share of
				# it, so the bucket's own balance -- this harvest's -- is the cap:
				# the whole bucket goes, whatever part of it the orders asked for.
				here = bucket_balance(bucket_id, item_code, hop["from"], current_cycle=True)
				if here <= QTY_TOLERANCE:
					skipped.append({**hop, "bucket_id": bucket_id, "reason": "bucket already moved"})
					continue
				move = min(qty, here)
			else:
				# Packing / Dispatch / Loading: only this ORDER's stems may move
				# on. A Sold warehouse can hold the same bucket for two orders,
				# and the bucket-wide balance would let one order pack the
				# other's stems. It is also what makes these stages idempotent:
				# once moved, this order's balance at the source is zero.
				here = sold_qty(bucket_id, item_code, so_item, hop["from"])
				if here <= QTY_TOLERANCE:
					skipped.append(
						{**hop, "bucket_id": bucket_id, "reason": f"nothing of this order at {hop['from']}"}
					)
					continue
				move = min(qty, here)

			plans.append(
				{
					**hop,
					"depth": depth,
					"stage": hop["stage"],
					"bucket_id": bucket_id,
					"item_code": item_code,
					"qty": move,
					"stem_length": row.get("stem_length"),
					"farm": row.get("farm"),
					# Every leg from the sale onwards belongs to one order; the
					# pre-sale Arrival leg is order-agnostic (the truck brings the
					# whole bucket, nobody has bought it yet).
					"so_item": None if hop["stage"] == ARRIVAL_STAGE else row.get("so_item"),
					"opl": row.get("opl"),
					"remarks": row.get("remarks"),
				}
			)

	return plans, skipped


def post_plans(plans, business_unit):
	"""Post the planned legs, one Stock Entry per variety per stem length.

	Legs are grouped on (hop, variety, stem length, SO item) and posted
	shallowest-hop-first, so the consolidation leg lands before the sale leg
	that depends on it.
	"""
	group_buckets = line_has_bucket()
	groups = OrderedDict()

	for plan in plans:
		key = (
			plan["depth"],
			plan["from"],
			plan["to"],
			plan["type"],
			plan["item_code"],
			plan["stem_length"],
			plan["so_item"],
			plan["opl"],
			plan["remarks"],
			# Without a bucket field on the line, keep entries per bucket so
			# traceability survives.
			None if group_buckets else plan["bucket_id"],
		)
		groups.setdefault(key, []).append(plan)

	posted = []
	for key in sorted(groups, key=lambda k: k[0]):
		members = groups[key]
		head = members[0]
		entry = post_transfer(
			entry_type=head["type"],
			source=head["from"],
			target=head["to"],
			item_code=head["item_code"],
			lines=[{"bucket_id": m["bucket_id"], "qty": m["qty"], "farm": m["farm"]} for m in members],
			farm=head["farm"],
			business_unit=business_unit,
			stem_length=head["stem_length"],
			so_item=head["so_item"],
			opl=head["opl"],
			remarks=head["remarks"],
		)
		posted.append(
			{
				"entry": entry,
				"from": head["from"],
				"to": head["to"],
				"type": head["type"],
				"item_code": head["item_code"],
				"stem_length": head["stem_length"],
				"so_item": head["so_item"],
				"qty": sum(m["qty"] for m in members),
				"buckets": [m["bucket_id"] for m in members],
			}
		)
	return posted


# ============================================================
# EVENT 1 — BUCKET ARRIVES AT THE PACKHOUSE (SHELVING)
# ============================================================
@frappe.whitelist()
def post_arrival(
	bucket_id: str | None,
	item_code: str | None,
	qty: str | int | float | None,
	source_warehouse: str | None,
	business_unit: str | None,
	farm: str | None = None,
	stem_length: str | None = None,
):
	"""Move a freshly shelved bucket onto its packhouse cold store.

	Called from the `Shelving Entry` server script once per received item row.
	Returns the warehouse the stems now sit in, which is what belongs on the
	`Shelf Item` row — so `Shelf.farm` and `Shelf Item.warehouse` stop drifting.
	"""
	if not frappe.has_permission("Stock Entry", "submit"):
		frappe.throw(_("Not permitted to move stock between warehouses"), frappe.PermissionError)

	result = _post_arrival_route(
		bucket_id, item_code, qty, source_warehouse, business_unit, farm=farm, stem_length=stem_length
	)
	return _follow_to_shelf_farm(result, bucket_id, item_code, qty, business_unit, farm, stem_length)


def _post_arrival_route(
	bucket_id, item_code, qty, source_warehouse, business_unit, farm=None, stem_length=None
):
	# Shelved at a sales farm: the bucket arrives in that farm's own store (a bucket goes to
	# its order's sales farm -- Production Settings > Remote Transfer Sales Farms).
	to_farm = farm if farm and _farm_home_source(load_mapping(business_unit), farm) else None
	route = resolve_route(source_warehouse, business_unit, upto=ARRIVAL_STAGE, to_farm=to_farm)
	# Shelving at the remote farm itself (Chepsito shelving its own harvest) is not
	# an arrival: the stems stay in that farm's cold store until the truck brings
	# them and they are shelved at the farm the route lands on (Kapkolia).
	if route and not shelved_at_arrival(route, farm):
		return {
			"warehouse": source_warehouse,
			"posted": [],
			"skipped": [],
			"moved": False,
			"at_arrival": False,
		}
	row = {
		"bucket_id": bucket_id,
		"item_code": item_code,
		"qty": flt(qty),
		"source": source_warehouse,
		"stem_length": stem_length,
		"farm": farm,
		"to_farm": to_farm,
		"remarks": f"Arrived {farm} packhouse" if farm else "Arrived packhouse",
	}
	plans, skipped = plan_moves([row], business_unit, upto=ARRIVAL_STAGE)
	posted = post_plans(plans, business_unit)

	return {
		"warehouse": route[-1]["to"] if route else source_warehouse,
		"posted": posted,
		"skipped": skipped,
		"moved": bool(posted),
		# Shelved where the route lands (or no transfer at all): the deferred sale can post.
		"at_arrival": True,
	}


def farm_cold_store(farm):
	"""The farm's own receiving cold store, where a bucket shelved there keeps its stems."""
	if not farm:
		return None
	rows = frappe.db.sql(
		"""SELECT name FROM `tabWarehouse` WHERE IFNULL(is_group, 0) = 0 AND IFNULL(disabled, 0) = 0
		AND name LIKE %(like)s AND (custom_farm = %(farm)s OR name LIKE %(prefix)s)
		ORDER BY (custom_farm = %(farm)s) DESC, name LIMIT 1""",
		{"farm": farm, "like": "% Receiving Cold Store%", "prefix": farm + " Receiving Cold Store%"},
	)
	return rows[0][0] if rows else None


def _farm_grade_b(farm, like_warehouse):
	"""The farm's Grade B warehouse, of the same company as `like_warehouse`, when it has one."""
	abbr = like_warehouse.rsplit(" - ", 1)[-1]
	name = f"{farm} Grade B - {abbr}"
	return name if frappe.db.exists("Warehouse", name) else None


def _farm_of(warehouse):
	if not warehouse:
		return None
	return _warehouse_farms([warehouse]).get(warehouse) or warehouse.split(" ", 1)[0]


def _follow_to_shelf_farm(result, bucket_id, item_code, qty, business_unit, farm, stem_length):
	"""Shelved at another farm than the one holding its stems, with no route there (received at Kapkolia, carried to
	Chepsito and shelved there): the stems move to that farm's cold store, so its stock is where its shelf is."""
	held = result["warehouse"]
	if not farm or not held or (_farm_of(held) or "").lower() == farm.lower():
		return result
	target = (_farm_grade_b(farm, held) if " Grade B - " in held else None) or farm_cold_store(farm)
	grade_b = " Grade B - " in (target or "")
	if not target or target == held:
		return result
	hop = post_single_hop(
		item_code=item_code,
		qty=qty,
		source=held,
		target=target,
		business_unit=business_unit,
		entry_type=TYPE_REMOTE_TRANSFER,
		bucket_id=bucket_id,
		farm=farm,
		stem_length=stem_length,
		remarks=f"Shelved at {farm}",
	)
	if not hop.get("entry"):
		if _ledger_balance(item_code, target, bucket_id=bucket_id) > QTY_TOLERANCE:
			# moved there by an earlier shelving: that is where its stems are
			return {**result, "warehouse": target}
		result.setdefault("skipped", []).append(hop.get("reason"))
		return result
	if grade_b:
		# its Grade B record follows its stems: Quality B takes them from there
		frappe.db.sql(
			"""UPDATE `tabDiscard Request Bucket` SET grade_b_warehouse = %(to)s
			WHERE bucket_id = %(b)s AND variety = %(item)s AND parenttype = 'Discard Request'
			  AND IFNULL(grade_b_entry, '') != '' AND IFNULL(discarded, 0) = 0 AND grade_b_warehouse = %(from)s""",
			{"to": target, "b": bucket_id, "item": item_code, "from": held},
		)
	return {
		**result,
		"warehouse": target,
		"posted": [
			*(result.get("posted") or []),
			{
				"entry": hop["entry"],
				"from": held,
				"to": target,
				"type": TYPE_REMOTE_TRANSFER,
				"item_code": item_code,
				"stem_length": stem_length,
				"so_item": None,
				"qty": hop.get("qty"),
				"buckets": [bucket_id],
			},
		],
		"moved": True,
	}


def shelved_at_arrival(route, farm):
	"""Is a bucket shelved at `farm` at the end of its Arrival leg(s)? True when the
	farm is unknown (callers that never sent one keep moving as before)."""
	if not farm:
		return True
	arrival = [hop for hop in route if hop["stage"] == ARRIVAL_STAGE]
	if not arrival:
		return True
	dest_farm = frappe.db.get_value("Warehouse", arrival[-1]["to"], "custom_farm")
	return not dest_farm or dest_farm.lower() == farm.lower()


def needs_transfer(source, business_unit, to_farm=None):
	"""The source warehouse is a remote farm's -- or another sales farm's than `to_farm`, the
	one the bucket goes to: its route starts with an Arrival leg."""
	route = resolve_route(source, business_unit, upto=SALE_STAGE, to_farm=to_farm) if source else []
	return bool(route) and route[0]["stage"] == ARRIVAL_STAGE


def holding_warehouse(warehouse, farm, business_unit, to_farm=None):
	"""Where an allocated bucket's stems wait until it is shelved at the sales farm.

	A bucket on a remote farm (Chepsito, Torongo...) stays in that farm's receiving
	cold store until the truck brings it and it is shelved at the hub; only then do
	its stems move to the hub and is the sale posted (post_sale_on_arrival). A shelf
	or pick row naming the hub for such a bucket -- left by an older transfer leg, or
	a pick row already flipped to the hub on shelving -- would sell the stems from a
	store they never reached, or skip the sale on arrival, so the farm's own store
	wins then. Buckets shelved at the sales farm keep their warehouse. `to_farm`: the sales farm
	the bucket goes to -- another sales farm's bucket waits in its own store too.
	"""
	if warehouse and needs_transfer(warehouse, business_unit, to_farm):
		return warehouse
	row = mapping_row_for_farm(farm, business_unit) if farm else None
	home = row.source_warehouse if row else None
	if home and needs_transfer(home, business_unit, to_farm):
		return home
	return warehouse or home


def ensure_arrival(bucket_id: str | None, business_unit: str | None = None, names=None):
	"""Bring a remote bucket that was never shelved at the hub over now: its whole
	current harvest moves from its farm's store to the arrival store, exactly the leg
	shelving at the hub posts (post_arrival). For the issuing scan -- a bucket issued
	without being shelved there would otherwise leave its stems at the farm and its
	sale (post_sale_on_arrival) would find nothing to sell. Idempotent: once moved,
	the farm store holds none of this harvest."""
	if not bucket_id:
		return []
	from upande_packhouse.api.remote_transfer.transfer_scheduling import opl_hubs

	posted, done = [], set()
	# `names`: only these pick rows (the line being issued) -- never another order's
	# rows of a reused bucket ID, whose new harvest may still be at its farm.
	filters = {"bucket": bucket_id, "parenttype": "Order Pick List", "issued": 0}
	if names is not None:
		if not names:
			return []
		filters["name"] = ["in", list(names)]
	rows = frappe.get_all(
		"Pick List Item",
		filters=filters,
		fields=[
			"parent",
			"item_code",
			"farm",
			"origin_warehouse",
			"source_warehouse",
			"warehouse",
			"stem_length",
		],
	)
	hubs = opl_hubs([row.parent for row in rows])
	for row in rows:
		if frappe.db.get_value("Order Pick List", row.parent, "docstatus") == 2:
			continue
		hub = hubs.get(row.parent)
		bu = business_unit or opl_business_unit(frappe.get_doc("Order Pick List", row.parent))
		source = holding_warehouse(
			row.origin_warehouse
			or row.source_warehouse
			or row.warehouse
			or receiving_warehouse(bucket_id, row.item_code),
			row.farm,
			bu,
			hub,
		)
		if not source or not needs_transfer(source, bu, hub) or (row.item_code, source) in done:
			continue
		done.add((row.item_code, source))
		here = bucket_balance(bucket_id, row.item_code, source, current_cycle=True)
		if here <= QTY_TOLERANCE:
			continue
		posted += post_arrival(
			bucket_id=bucket_id,
			item_code=row.item_code,
			qty=here,
			source_warehouse=source,
			business_unit=bu,
			farm=hub,
			stem_length=row.stem_length,
		).get("posted", [])
	return posted


@frappe.whitelist()
@guard(roles=STAFF)
def post_sale_on_arrival(bucket_id: str | None, business_unit: str | None = None):
	"""Post the sale leg for a remote bucket's allocations once it has arrived.

	Allocation leaves a remote bucket's stems in its farm's cold store (the sale is
	deferred — see move_allocation_to_sold). When the bucket is shelved at the sales
	farm, the Arrival leg brings the stems over and this lands every open pick row of
	it in the *Sold warehouse. Safe to call again and again:
	  * a row counts as sold once its stems were EVER sold in (sold_in_qty), so an
	    order packed in an earlier harvest of a reused bucket ID is never re-sold;
	  * issued rows and local (no transfer) buckets are skipped;
	  * it never moves more than this bucket's own stems at the arrival warehouse,
	    so a skipped arrival can't sell other buckets' stems.
	"""
	if not bucket_id:
		return {"posted": [], "skipped": []}
	names = frappe.get_all(
		"Pick List Item",
		filters={"bucket": bucket_id, "parenttype": "Order Pick List"},
		pluck="parent",
		distinct=True,
	)
	from upande_packhouse.api.remote_transfer.transfer_scheduling import opl_hubs

	hubs = opl_hubs(names)
	plans_by_bu, skipped = {}, []
	left = {}  # (item, warehouse) -> this bucket's stems still there to sell
	# (item, line, sold warehouse) -> stems already sold in for the line, not yet matched to a row: two rows of
	# one line share what was sold once, so a capped first arrival leaves only the unsold rest to sell later
	already = {}
	for opl_name in names:
		opl = frappe.get_doc("Order Pick List", opl_name)
		if opl.docstatus == 2:
			continue
		bu = business_unit or opl_business_unit(opl)
		for row in opl_rows(opl):
			if (_row_bucket(row) or "").lower() != bucket_id.lower() or row.get("issued"):
				continue
			# The bucket's farm store, not the row's current source: shelving at the hub
			# may already have pointed that at the hub's store.
			source = holding_warehouse(
				row.get("origin_warehouse")
				or _row_warehouse(row)
				or receiving_warehouse(bucket_id, row.item_code),
				row.get("farm"),
				bu,
				hubs.get(opl_name),
			)
			if not source or not needs_transfer(source, bu, hubs.get(opl_name)):
				continue  # local bucket: sold at allocation
			sale = next(
				(
					h
					for h in resolve_route(source, bu, upto=SALE_STAGE, to_farm=hubs.get(opl_name))
					if h["terminal"]
				),
				None,
			)
			if not sale:
				continue
			so_item = _row_so_item(row)
			qty = flt(row.stock_qty) or flt(row.qty)
			sold_key = (row.item_code, so_item, sale["to"])
			if sold_key not in already:
				already[sold_key] = sold_in_qty(bucket_id, row.item_code, so_item, sale["to"])
			covered = min(qty, already[sold_key])
			already[sold_key] -= covered
			move = qty - covered
			if move <= QTY_TOLERANCE:
				skipped.append({"bucket_id": bucket_id, "opl": opl_name, "reason": "already sold"})
				continue
			key = (row.item_code, sale["from"])
			if key not in left:
				left[key] = bucket_balance(bucket_id, row.item_code, sale["from"], current_cycle=True)
			move = min(move, left[key])
			if move <= QTY_TOLERANCE:
				skipped.append(
					{"bucket_id": bucket_id, "opl": opl_name, "reason": f"bucket not in {sale['from']} yet"}
				)
				continue
			left[key] -= move
			plans_by_bu.setdefault(bu, []).append(
				{
					**sale,
					"depth": 0,
					"bucket_id": bucket_id,
					"item_code": row.item_code,
					"qty": move,
					"stem_length": row.get("stem_length"),
					"farm": row.get("farm"),
					"so_item": so_item,
					"opl": opl_name,
					"remarks": f"Allocated to {opl.sales_order} (arrived)"
					if opl.sales_order
					else "Allocated (arrived)",
				}
			)
	posted = []
	for bu, plans in plans_by_bu.items():
		posted += post_plans(plans, bu)
	return {"posted": posted, "skipped": skipped}


# ============================================================
# EVENT 2 — ALLOCATION (TERMINAL HOP: THE SALE)
# ============================================================
def move_allocation_to_sold(allocations, business_unit, sales_order=None, opl=None):
	"""Land allocated stems in a *Sold warehouse, grouped per variety per length.

	`allocations` rows carry: bucket_id, item_code, qty, sales_order_item and
	(set by the allocation page) `_shelf_farm`. Raises on the first failure —
	the caller allocates inside a transaction, so a sale we cannot back with
	stock must roll the whole allocation back.
	"""
	from upande_packhouse.api.remote_transfer.transfer_scheduling import opl_hub, order_hub

	# The same sales farm post_sale_on_arrival lands the deferred buckets at (opl_hubs).
	hub = opl_hub(opl) if opl else (order_hub(sales_order) if sales_order else None)
	rows, deferred = [], []
	for a in allocations:
		bucket_id = a.get("bucket_id")
		item_code = a.get("item_code")
		qty = flt(a.get("qty"))
		if not (bucket_id and item_code and qty > 0):
			continue

		source = holding_warehouse(
			a.get("warehouse") or receiving_warehouse(bucket_id, item_code),
			a.get("_shelf_farm") or a.get("shelf_farm"),
			business_unit,
			hub,
		)
		if not source:
			frappe.throw(
				f"Bucket {bucket_id} ({item_code}) has no receiving entry — "
				"its stems were never booked into a cold store."
			)

		# A remote farm's bucket is sold where it is, but its stems only move when it
		# is shelved at the sales farm (post_sale_on_arrival) — not now, while it is
		# still in the farm's cold store waiting for the truck.
		if needs_transfer(source, business_unit, hub):
			deferred.append({"bucket_id": bucket_id, "item_code": item_code, "source": source})
			continue

		rows.append(
			{
				"bucket_id": bucket_id,
				"item_code": item_code,
				"qty": qty,
				"source": source,
				"stem_length": a.get("stem_length"),
				"farm": a.get("_shelf_farm") or a.get("shelf_farm"),
				# the farm that packs the order: its own Graded Sold, not the bucket's farm's mapping row
				"to_farm": hub,
				"so_item": a.get("sales_order_item"),
				"opl": a.get("_opl") or opl,
				"remarks": f"Allocated to {sales_order}" if sales_order else "Allocated",
			}
		)

	plans, skipped = plan_moves(rows, business_unit)
	skipped += [{**d, "reason": "awaiting transfer: sold on arrival"} for d in deferred]
	posted = post_plans(plans, business_unit)
	return {"posted": posted, "skipped": skipped}


# ============================================================
# EVENTS 3..5 — PACKING, DISPATCH, LOADING
# ============================================================
@frappe.whitelist()
def advance_opl(opl_name: str | None, stage: str | None):
	"""Move an OPL's stems one stage further down the pipeline.

	Stage is "Packing" (Sold -> packhouse), "Dispatch" (packhouse -> dispatch
	cold store) or "Loading" (dispatch -> delivery truck); the targets come from
	the order's `SO Warehouse Mapping` row, so each business unit routes itself.

	A leg only moves stems the previous stage actually delivered — the planner
	reads each bucket's own balance in the source warehouse — so packing an OPL
	whose allocation never posted moves nothing instead of inventing stock.
	"""
	if stage not in STAGE_NAMES or stage in (ARRIVAL_STAGE, SALE_STAGE):
		frappe.throw(
			f"'{stage}' is not a post-sale stage — expected one of "
			+ ", ".join(s for s in STAGE_NAMES if s not in (ARRIVAL_STAGE, SALE_STAGE))
		)
	if not frappe.has_permission("Stock Entry", "submit"):
		frappe.throw(_("Not permitted to move stock between warehouses"), frappe.PermissionError)

	opl = frappe.get_doc("Order Pick List", opl_name)
	business_unit = opl_business_unit(opl)
	hub = packing_farm(opl_name)

	rows = []
	for row in opl_rows(opl):
		bucket = _row_bucket(row)
		source = _row_warehouse(row) or receiving_warehouse(bucket, row.item_code)
		if not (bucket and source):
			continue
		rows.append(
			{
				"bucket_id": bucket,
				"item_code": row.item_code,
				"qty": flt(row.stock_qty),
				"source": source,
				"stem_length": row.get("stem_length") or row.get("custom_stem_length"),
				"farm": row.get("farm") or opl.get("farm"),
				"to_farm": hub,
				"so_item": _row_so_item(row),
				"opl": opl_name,
				"remarks": f"{stage} — {opl_name}",
			}
		)

	plans, skipped = plan_moves(rows, business_unit, upto=stage, only_stage=stage)
	return {"stage": stage, "posted": post_plans(plans, business_unit), "skipped": skipped}


def reverse_allocation_movement(sales_order_item, bucket_id=None, item_code=None, business_unit=None):
	"""Send unallocated stems back out of the Sold warehouse.

	A grouped entry carries several buckets, so cancelling it would reverse
	other buckets' sales too. Instead post a reversing transfer for exactly the
	stems this line still holds; `sold_qty()` is net, so the pair cancels out.
	"""
	if not business_unit:
		parent = frappe.db.get_value("Sales Order Item", sales_order_item, "parent")
		business_unit = frappe.db.get_value("Sales Order", parent, "business_unit") if parent else None

	# Every leg from the sale onwards carries the SO Item, so the sale leg is
	# identified by where it LANDED -- a Sold warehouse -- not solely by the
	# entry type; matching on `stock_entry_type == TYPE_TO_SOLD` too catches
	# entries whose `to_warehouse` isn't (or is no longer) one of the current
	# mapping's own Sold targets, e.g. after a farm's Roses-MAP row changes.
	targets = sale_targets(business_unit) if business_unit else set()
	entries = [
		e
		for e in frappe.get_all(
			"Stock Entry",
			filters={"custom_issued_to": sales_order_item, "docstatus": 1},
			fields=[
				"name",
				"stock_entry_type",
				"from_warehouse",
				"to_warehouse",
				"business_unit",
				"custom_stem_length",
				"farm",
			],
		)
		if e.to_warehouse in targets or e.stock_entry_type == TYPE_TO_SOLD
	]
	if not entries:
		return []

	reversed_moves = []
	for entry in entries:
		doc = frappe.get_doc("Stock Entry", entry.name)
		for line in doc.items:
			line_bucket = line.get("custom_bucket_id") or doc.get("custom_bucket_id")
			if bucket_id and line_bucket != bucket_id:
				continue
			if item_code and line.item_code != item_code:
				continue

			outstanding = sold_qty(line_bucket, line.item_code, sales_order_item, entry.to_warehouse)
			if outstanding <= QTY_TOLERANCE:
				continue  # already sent back

			reversed_moves.append(
				{
					# Deliberately the generic type, not TYPE_TO_SOLD: this
					# is a correction/un-allocation, not the forward "Sold" leg
					# it undoes -- keeping the two visually distinct in a
					# report matters more here than symmetry.
					"entry": post_transfer(
						entry_type=TYPE_HOP,
						source=entry.to_warehouse,
						target=entry.from_warehouse,
						item_code=line.item_code,
						lines=[{"bucket_id": line_bucket, "qty": outstanding}],
						farm=entry.farm,
						business_unit=entry.business_unit or business_unit,
						stem_length=entry.custom_stem_length,
						so_item=sales_order_item,
						remarks=f"Unallocated from {sales_order_item}",
					),
					"bucket": line_bucket,
					"item_code": line.item_code,
					"qty": outstanding,
					"reverses": entry.name,
				}
			)
	return reversed_moves


# ============================================================
# EVENTS 3-5 — ISSUE, STAGE, LOAD (downstream of the sale)
# ============================================================
# Graded Sold isn't the end of the chain: `SO Warehouse Mapping` also carries
# `packhouse`, `dispatch_cold_store` and `delivery_truck` per farm, but until
# now nothing ever read them -- Issue/Stage/Load only ever flipped metadata
# flags (Shelf Item removed, Box Label.staged/loaded) with no ledger move
# behind any of it. Unlike the arrival/terminal hops above, each of these is
# a single, already-known leg driven by one real scan event, not a route to
# walk -- so they share one small primitive (post_single_hop) instead of
# move_along_route's multi-hop logic.
#
# Issue is still per BUCKET (custom_bucket_id) -- packing hasn't happened
# yet. Stage and Load are per BOX (custom_box_label): by then several
# buckets' stems have been combined into one box and a bucket_id no longer
# identifies anything on its own.
def packing_farm(opl_name):
	"""The sales farm that packs a pick list (its team's sales farm, else its order's): its stems are sold into,
	issued from and packed in that farm's stores (SO Warehouse Mapping), whatever farm the buckets came from."""
	if not opl_name:
		return None
	from upande_packhouse.api.remote_transfer.transfer_scheduling import opl_hubs

	return opl_hubs([opl_name]).get(opl_name)


def mapping_row_for_farm(farm, business_unit):
	"""Full Roses-MAP row for a FARM directly (matches farm_pack_list.py's
	own established convention for "packing is already past individual
	bucket provenance") -- used here because by Issue/Stage/Load time we
	already know which farm's chain a bucket/box belongs to, and only the
	downstream fields (packhouse, dispatch_cold_store, delivery_truck) are
	needed, not a route walked from a specific source warehouse.
	"""
	if not farm:
		return None
	memo = frappe.flags.setdefault("so_warehouse_farm_row", {})
	if (farm, business_unit) not in memo:
		memo[(farm, business_unit)] = _mapping_row_for_farm(farm, business_unit)
	return memo[(farm, business_unit)]


def _mapping_row_for_farm(farm, business_unit):
	name = frappe.db.get_value(MAPPING_DT, {"business_unit": business_unit})
	if not name:
		return None
	for row in frappe.get_doc(MAPPING_DT, name).items:
		if (
			row.source_warehouse
			and frappe.get_cached_value("Warehouse", row.source_warehouse, "custom_farm") == farm
		):
			return row
	return None


def box_leg_posted(box_label, item_code, source, target):
	"""Has this exact leg already been posted for this box?

	A box cannot be asked for its ledger balance the way a bucket can. Packing
	pools several buckets' stems into one box, and nothing stamps the box until
	a box leg posts — so a box's balance in the packhouse store is zero both
	before it has been staged and after, and using it as the guard means the
	leg can never move anything at all. What makes a re-scan safe is instead
	whether this source -> target leg has already been posted for this box.
	"""
	if not (box_label and entry_has_box()):
		# No box column on this site: a re-scan cannot be told apart from a
		# first scan, so the caller falls back to the warehouse balance.
		return False
	return bool(
		frappe.db.sql(
			"""
            SELECT 1
            FROM `tabStock Entry` se
            JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
            WHERE se.custom_box_label = %(box)s
              AND sed.item_code = %(item)s
              AND sed.s_warehouse = %(src)s
              AND sed.t_warehouse = %(tgt)s
              AND se.docstatus = 1
            LIMIT 1
            """,
			{"box": box_label, "item": item_code, "src": source, "tgt": target},
		)
	)


def post_single_hop(
	*,
	item_code,
	qty,
	source,
	target,
	business_unit,
	entry_type=TYPE_HOP,
	bucket_id=None,
	box_label=None,
	farm=None,
	stem_length=None,
	so_item=None,
	remarks=None,
):
	"""One deliberate, already-known leg -- not a route walk.

	Returns {"entry", "qty", "reason"}: `entry` is None when nothing moved and
	`reason` says why, so the caller can log a stalled scan instead of silently
	reporting success.

	Idempotent, but keyed differently per stage. Issue is still per BUCKET, so
	the bucket's own balance at `source` answers "has it already moved?". Stage
	and Load are per BOX, and a box has no balance of its own until a box leg
	posts (see `box_leg_posted`) — there the guard is whether this leg has
	already run for this box, and the cap is the warehouse balance, because the
	box's stems genuinely are pooled in `source` under their buckets.
	"""
	qty = flt(qty)
	if qty <= 0 or not source or not target or source == target:
		return {"entry": None, "qty": 0, "reason": f"nothing to move {source} -> {target}"}

	if box_label:
		if box_leg_posted(box_label, item_code, source, target):
			return {"entry": None, "qty": 0, "reason": f"box {box_label} already moved {source} -> {target}"}
		have = on_hand(item_code, source)
	else:
		have = _ledger_balance(item_code, source, bucket_id=bucket_id)

	if have <= QTY_TOLERANCE:
		return {
			"entry": None,
			"qty": 0,
			"reason": f"{item_code}: nothing of {bucket_id or box_label} left in {source}",
		}

	moved = min(qty, have)
	entry = post_transfer(
		entry_type=entry_type,
		source=source,
		target=target,
		item_code=item_code,
		# post_transfer posts one entry per variety per length, so quantities
		# always arrive as per-bucket lines — a single hop is simply the
		# one-line case.
		lines=[{"bucket_id": bucket_id, "qty": moved}],
		box_label=box_label,
		farm=farm,
		business_unit=business_unit,
		stem_length=stem_length,
		so_item=so_item,
		remarks=remarks,
	)
	return {"entry": entry, "qty": moved, "reason": None}


def _hop_reply(hop, source, target):
	"""What the three scan endpoints return to the mobile app.

	`warehouse` is where the stems now are — the target when the leg moved,
	the source when it did not — and `reason` is filled on every no-op so a
	stalled scan is logged instead of reported as a silent success.
	"""
	moved = bool(hop.get("entry"))
	return {
		"moved": moved,
		"entry": hop.get("entry"),
		"qty": hop.get("qty"),
		"from": source,
		"to": target,
		"warehouse": target if moved else source,
		"reason": hop.get("reason"),
	}


@frappe.whitelist()
@guard(roles=STAFF)
def post_issue_to_packhouse(
	bucket_id: str | None,
	item_code: str | None,
	qty: str | int | float | None,
	business_unit: str | None,
	farm: str | None,
	stem_length: str | None = None,
	so_item: str | None = None,
):
	"""EVENT 3 — a packer scans the bucket off the shelf to start packing it.
	Graded Sold -> Packhouse. Still per-bucket."""
	row = mapping_row_for_farm(farm, business_unit)
	if not row or not row.packhouse:
		return {"moved": False, "reason": f"no packhouse mapped for farm {farm}"}
	source = row.delivery_warehouse
	hop = post_single_hop(
		item_code=item_code,
		qty=qty,
		source=source,
		target=row.packhouse,
		business_unit=business_unit,
		entry_type=TYPE_ISSUING,
		bucket_id=bucket_id,
		farm=farm,
		stem_length=stem_length,
		so_item=so_item,
		remarks=f"Issued to {so_item}" if so_item else "Issued",
	)
	return _hop_reply(hop, source, row.packhouse)


def post_leftover_to_packhouse(
	bucket_id, item_code, qty, business_unit, farm, stem_length=None, so_item=None
):
	"""A bucket issued with fewer stems left than one bunch leaves the shelf whole: the leftover goes to the
	packhouse with the issue, out of whichever cold store still holds the bucket's stems, for the
	packhouse's end-of-day rejects and balances."""
	row = mapping_row_for_farm(farm, business_unit)
	if not row or not row.packhouse:
		return {"moved": False, "reason": f"no packhouse mapped for farm {farm}"}
	for source in dict.fromkeys(
		w for w in (row.source_warehouse, receiving_warehouse(bucket_id, item_code)) if w
	):
		if _ledger_balance(item_code, source, bucket_id=bucket_id) <= QTY_TOLERANCE:
			continue
		hop = post_single_hop(
			item_code=item_code,
			qty=qty,
			source=source,
			target=row.packhouse,
			business_unit=business_unit,
			entry_type=TYPE_ISSUING,
			bucket_id=bucket_id,
			farm=farm,
			stem_length=stem_length,
			so_item=so_item,
			remarks=f"Bucket {bucket_id}: {flt(qty):g} stems left, less than a bunch, issued with it",
		)
		return _hop_reply(hop, source, row.packhouse)
	return {"moved": False, "reason": f"{item_code}: nothing of {bucket_id} left in a cold store"}


@frappe.whitelist()
@guard(roles=STAFF)
def post_stage_to_dispatch(
	box_label: str | None,
	item_code: str | None,
	qty: str | int | float | None,
	business_unit: str | None,
	farm: str | None,
	remarks: str | None = None,
):
	"""EVENT 4 — a Box Label is scanned staged in the dispatch coldroom.
	Packhouse -> Dispatch Cold Store. Per-box from here on."""
	row = mapping_row_for_farm(farm, business_unit)
	if not row or not row.dispatch_cold_store:
		return {"moved": False, "reason": f"no dispatch cold store mapped for farm {farm}"}
	source = row.packhouse
	hop = post_single_hop(
		item_code=item_code,
		qty=qty,
		source=source,
		target=row.dispatch_cold_store,
		business_unit=business_unit,
		entry_type=TYPE_PACKING,
		box_label=box_label,
		farm=farm,
		remarks=remarks or f"Staged {box_label}",
	)
	return _hop_reply(hop, source, row.dispatch_cold_store)


@frappe.whitelist()
@guard(roles=STAFF)
def post_load_to_truck(
	box_label: str | None,
	item_code: str | None,
	qty: str | int | float | None,
	business_unit: str | None,
	farm: str | None,
	remarks: str | None = None,
):
	"""EVENT 5 — a Box Label is scanned loaded onto the delivery truck.
	Dispatch Cold Store -> Delivery Truck."""
	row = mapping_row_for_farm(farm, business_unit)
	if not row or not row.delivery_truck:
		return {"moved": False, "reason": f"no delivery truck mapped for farm {farm}"}
	source = row.dispatch_cold_store
	hop = post_single_hop(
		item_code=item_code,
		qty=qty,
		source=source,
		target=row.delivery_truck,
		business_unit=business_unit,
		entry_type=TYPE_DISPATCH,
		box_label=box_label,
		farm=farm,
		remarks=remarks or f"Loaded {box_label}",
	)
	return _hop_reply(hop, source, row.delivery_truck)


# ============================================================
# COMPLETENESS GATE
# ============================================================
def opl_rows(opl):
	"""Pick rows of an Order Pick List.

	The table fieldname is `table_ytkc` on the doctype, but parts of this app
	still address the child table as `locations`, so accept either.
	"""
	return opl.get("table_ytkc") or opl.get("locations") or []


def _row_bucket(row):
	return row.get("custom_bucket") or row.get("bucket")


def _row_so_item(row):
	return row.get("custom_sale_order_item") or row.get("sales_order_item")


def _row_warehouse(row):
	return row.get("warehouse") or row.get("source_warehouse")


def business_unit_of(doc):
	"""`business_unit` is this app's field; `custom_business_unit` is the legacy
	mirror still populated on older Sales Orders."""
	return doc.get("business_unit") or doc.get("custom_business_unit")


def opl_business_unit(opl):
	"""An Order Pick List does not always carry the business unit — some sites
	have neither field on the doctype — so fall back to its Sales Order."""
	business_unit = business_unit_of(opl)
	if business_unit or not opl.get("sales_order"):
		return business_unit
	for field in ("business_unit", "custom_business_unit"):
		if frappe.db.has_column("Sales Order", field):
			business_unit = frappe.db.get_value("Sales Order", opl.sales_order, field)
			if business_unit:
				return business_unit
	return None


def allocation_complete(opl_name):
	"""An OPL is packable only once every row's stems sit in a Sold warehouse."""
	opl = frappe.get_doc("Order Pick List", opl_name)
	business_unit = opl_business_unit(opl)
	pending = []

	for row in opl_rows(opl):
		bucket = _row_bucket(row)
		source = _row_warehouse(row) or receiving_warehouse(bucket, row.item_code)
		if not source:
			pending.append(
				{
					"bucket": bucket,
					"item": row.item_code,
					"need": flt(row.stock_qty),
					"landed": 0,
					"terminal": None,
				}
			)
			continue

		target = terminal_warehouse(source, business_unit)
		landed = sold_in_qty(bucket, row.item_code, _row_so_item(row), target)
		if landed < flt(row.stock_qty) - QTY_TOLERANCE:
			pending.append(
				{
					"bucket": bucket,
					"item": row.item_code,
					"need": flt(row.stock_qty),
					"landed": landed,
					"terminal": target,
				}
			)

	return {"complete": not pending, "pending": pending}


# ============================================================
# BACKFILL — bench execute
# ============================================================
def backfill_shelf_arrivals(business_unit="Roses", dry_run=True, limit=None):
	"""Post the arrival hop for every bucket currently sitting on a shelf.

    Squares the ledger with the shelves before the hooks go live:
        bench --site <site> execute \
            upande_packhouse.stock_movement.backfill_shelf_arrivals \
            --kwargs "{'business_unit': 'Roses', 'dry_run': False}"

    Each row is committed on its own so a mid-run failure leaves the rows
    already posted intact and reports the rest.
    """
	rows = frappe.db.sql(
		"""
        SELECT si.name, si.bucket_id, si.variety AS item_code, si.stem_qty,
               si.warehouse, si.stem_length, s.farm
        FROM `tabShelf Item` si
        JOIN `tabShelf` s ON s.name = si.parent
        WHERE COALESCE(si.stem_qty, 0) > 0 AND si.warehouse IS NOT NULL
        ORDER BY si.date_added ASC
        """
		+ (f" LIMIT {int(limit)}" if limit else ""),
		as_dict=True,
	)

	planned, posted, failed = [], [], []
	for r in rows:
		plan = {
			"shelf_item": r.name,
			"bucket": r.bucket_id,
			"item": r.item_code,
			"qty": flt(r.stem_qty),
			"from": r.warehouse,
		}
		try:
			route = resolve_route(r.warehouse, business_unit, upto=ARRIVAL_STAGE)
			if not route:
				continue  # already at a packhouse cold store
			plan["to"] = route[-1]["to"]
			planned.append(plan)
			if dry_run:
				continue

			result = post_arrival(
				bucket_id=r.bucket_id,
				item_code=r.item_code,
				qty=r.stem_qty,
				source_warehouse=r.warehouse,
				business_unit=business_unit,
				farm=r.farm,
				stem_length=r.stem_length,
			)
			# Stamp only the row we just moved, not every historical row for
			# this bucket.
			frappe.db.set_value(
				"Shelf Item",
				r.name,
				"warehouse",
				result["warehouse"],
				update_modified=False,
			)
			posted.append({**plan, "entries": result["posted"]})
			frappe.db.commit()
		except Exception as e:
			frappe.db.rollback()
			failed.append({**plan, "error": str(e)})

	summary = {
		"dry_run": dry_run,
		"candidates": len(planned),
		"posted": len(posted),
		"failed": len(failed),
		"sample": planned[:10],
		"errors": failed[:10],
	}
	print(frappe.as_json(summary))
	return summary
