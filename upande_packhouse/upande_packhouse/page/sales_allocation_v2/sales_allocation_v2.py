import json
import math
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, now_datetime, nowdate

from upande_packhouse import allocation_plan, availability, bundles, quality_b, stock_movement
from upande_packhouse.box_groups import box_keys
from upande_packhouse.packing_guide import resync_submitted_guide
from upande_packhouse.permissions import ALLOCATORS, guard
from upande_packhouse.shelving_fill import cap_to_fill


def _origin_warehouse(farm, fallback=None):
	"""Where a bucket's stems start: its own farm's Receiving Cold Store, from the
	warehouse mapping. Not the Shelf Item's warehouse -- an early transfer leg could
	leave a remote bucket's shelf row pointing at the hub, and a pick row copied from
	it then sent the transfer's stock move to the wrong store. A pick row keeps this
	as `origin_warehouse` for good; `source_warehouse` starts here and moves to the
	sales farm's store only once the bucket is shelved there (createShelvingEntry)."""
	from upande_packhouse.roses_warehouse_map import source_warehouse_for_farm

	return (source_warehouse_for_farm(farm) if farm else None) or fallback or ""


# Buckets reported missing (an Open Bucket Replacement newer than their shelf row: not shelved again since)
# and buckets locked by an open (non-Rejected) Discard Request must never count as
# available or be allocated -- unless that row is already discarded, so a reused
# bucket's fresh harvest does not inherit its previous life's hold. Injected into
# the shelf-availability read paths so the allocation page agrees with the SO
# spec-autofill popup (single rule, see availability.reserved_bucket_ids).
DISCARD_EXCLUSION = """
          AND si.bucket_id NOT IN (
              SELECT drb.bucket_id
              FROM `tabDiscard Request Bucket` drb
              INNER JOIN `tabDiscard Request` dr ON dr.name = drb.parent
              WHERE COALESCE(dr.workflow_state, '') != 'Rejected'
                AND COALESCE(drb.discarded, 0) = 0
                AND COALESCE(drb.bucket_id, '') != ''
          )
          AND NOT EXISTS (
              SELECT 1 FROM `tabBucket Replacement` brx
              WHERE brx.old_bucket = si.bucket_id AND brx.status = 'Open' AND brx.creation >= si.date_added
          )"""


def _cut_stage_applies(item_code) -> bool:
	"""A line's cut stage is enforced only on Standard Roses (the variety's group is Standard Roses or
	under it): sprays and the other crops are graded without a cut stage on their buckets."""
	memo = frappe.flags.setdefault("sa2_cut_stage_applies", {})
	if item_code not in memo:
		group = frappe.get_cached_value("Item", item_code, "item_group") if item_code else None
		root = frappe.get_cached_value("Item Group", "Standard Roses", ["lft", "rgt"]) if group else None
		at = frappe.get_cached_value("Item Group", group, ["lft", "rgt"]) if group and root else None
		memo[item_code] = bool(at and root and root[0] <= at[0] and at[1] <= root[1])
	return memo[item_code]


def _norm_cut_stage(value) -> str:
	"""Cut stage as a comparable key: "1.5-2.0" and "1.5-2" are the same stage,
	as are "1.0" and "1". Each number loses its trailing ".0"; spaces go."""
	parts = str(value or "").replace(" ", "").split("-")
	out = []
	for part in parts:
		try:
			out.append(f"{float(part):g}")
		except ValueError:
			out.append(part.lower())
	return "-".join(out)


def _cut_stage_range(value):
	"""(low, high) of a cut stage written as numbers ("2-2.5", "3"), else None."""
	try:
		nums = [float(p) for p in str(value or "").replace(" ", "").split("-") if p != ""]
	except ValueError:
		return None
	if not nums or len(nums) > 2:
		return None
	return min(nums), max(nums)


def _cut_stage_fits(bucket_stage, wanted) -> bool:
	"""A bucket's cut stage meets a wanted one when it is the same, or its range lies inside the wanted range:
	"2-2.5" fits "2.0-3.0"."""
	if _norm_cut_stage(bucket_stage) == _norm_cut_stage(wanted):
		return True
	have, want = _cut_stage_range(bucket_stage), _cut_stage_range(wanted)
	return bool(have and want and want[0] - 1e-9 <= have[0] and have[1] <= want[1] + 1e-9)


# ============================================================
# HELPER: Load Production Settings config once
# Returns: { discard_age, amber_time, farms_by_location, farm_config }
# farm_config: { farm_name: { sales_shelf, max_allocation_age, cooling_hours } }
# farms_by_location: { location_name: [farm_name, ...] }
# cooling_hours: minimum hours since a bucket was shelved (Shelf Item.date_added)
# before it counts as available -- 0 (the default) means no cooling gate.
# ============================================================
def _planning_switches():
	"""Production Settings > Packhouse: whether Sales Allocation follows Allocation
	Planning's order sequence and team. Both on by default and off once hidden; the
	sequence never on while the Sales Order lacks its field. `unplanned`: the sales farms whose
	Sales Allocation also lists orders Allocation Planning has not planned (Production Settings >
	Allocation Planning > Show Unplanned Orders in Sales Allocation, a row per sales farm); every
	other sales farm lists only planned orders."""
	ps = frappe.get_cached_doc("Production Settings")
	return {
		# Allocation Planning's team sequence: shown on the order cards (#n) and followed by Allocate all
		"sequence": not cint(ps.get("hide_allocation_planning_sequence"))
		and frappe.db.has_column("Sales Order", "custom_allocation_sequence"),
		"team": not cint(ps.get("hide_allocation_planning_team")),
		# Show Mixes per Bunch: the order lines list a mix as a card per mixed bunch (and one for its mono
		# bunches) instead of a card per box; boxes are still allocated and released whole
		"per_bunch": cint(ps.get("show_mixes_per_bunch")),
		"unplanned": {
			r.sales_farm
			for r in ps.get("unplanned_orders_by_sales_farm") or []
			if r.sales_farm and cint(r.show_unplanned_orders)
		},
	}


def _get_production_config():
	"""Production Settings as allocation reads it, once per request: Allocate all's steps asked for it
	hundreds of times, each reading the farms again."""
	cached = getattr(frappe.local, "sa_production_config", None)
	if cached is None:
		cached = frappe.local.sa_production_config = _read_production_config()
	return cached


def _read_production_config():
	# Production Settings belongs to upande_quality: without it, allocation runs on defaults
	try:
		ps = frappe.get_cached_doc("Production Settings")
	except (ImportError, frappe.DoesNotExistError):
		ps = frappe._dict(shelf_locations=[])

	discard_age = flt(ps.discard_age)
	# exactly as set in Production Settings: 0 means every longer bucket may be downgraded without approval
	amber_time = flt(ps.amber_time)

	farm_config = {}  # farm -> { sales_shelf, max_allocation_age }
	farms_by_location = {}  # location -> [farm, ...]

	if not ps.shelf_locations:
		return {
			"discard_age": discard_age,
			"amber_time": amber_time,
			"farm_config": {},
			"farms_by_location": {},
		}

	enabled_farms = [row.farm for row in ps.shelf_locations if row.enabled]

	if not enabled_farms:
		return {
			"discard_age": discard_age,
			"amber_time": amber_time,
			"farm_config": {},
			"farms_by_location": {},
		}

	# Build farm_config from shelf_locations
	for row in ps.shelf_locations:
		if row.enabled:
			farm_config[row.farm] = {
				"sales_shelf": int(row.sales_shelf or 0),
				"max_allocation_age": flt(row.max_allocation_age),
				# .get(): `Shelf Locations` is an orphan doctype -- no app in the
				# bench ships it (the directory is empty), so its columns vary by
				# site and `cooling_hours` is simply absent on some. Attribute
				# access raised AttributeError and took the whole allocation page
				# down with it.
				"cooling_hours": float(row.get("cooling_hours") or 0),
			}

	# Single query to get location for all enabled farms.
	# NOTE: this reads `farm_location` (Link -> Location, "Farm Location" on the
	# Farm doctype) — NOT `location`, which is a Geolocation field labeled
	# "Farm Boundary" for the farm's map polygon. Reading `location` here used
	# to accidentally "work" wherever it was misused to hold a plain hub name
	# instead of real boundary data; the moment a farm has genuine boundary
	# GeoJSON in that field, it leaked straight into the location picker.
	placeholders = ", ".join(["%s"] * len(enabled_farms))
	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	farm_rows = frappe.db.sql(
		f"""
        SELECT name AS farm, farm_location AS location
        FROM `tabFarm`
        WHERE name IN ({placeholders})
          AND farm_location IS NOT NULL
          AND farm_location != ''
    """,
		enabled_farms,
		as_dict=True,
	)

	# One allocation location per Sales Shelf farm (Production Settings > Shelf Locations), in the
	# table's order: the sales farm, then the remote (not sales-shelf) farms of its Farm Location.
	# Ticking Sales Shelf on a farm gives it its own location; unticking takes it away.
	by_farm_location = {}
	loc_of = {}
	for f in farm_rows:
		by_farm_location.setdefault(f.location, []).append(f.farm)
		loc_of[f.farm] = f.location
	is_sales = lambda f: farm_config.get(f, {}).get("sales_shelf")  # noqa: E731
	sales_shelf_farms = [f for f in enabled_farms if is_sales(f)]
	own_by_location = {}
	# Orders listed under each location: its sales farm's, and those of its remote farms --
	# under the first sales farm of their Farm Location only, so no order is listed twice.
	order_farms_by_location = {}
	# Every other farm of a Farm Location (one not in Shelf Locations, or disabled there) lists under
	# the first sales farm of that Farm Location: {farm location: sales farm}.
	location_by_farm_location = {}
	claimed = set()
	for sf in sales_shelf_farms:
		remotes = [f for f in by_farm_location.get(loc_of.get(sf), []) if not is_sales(f)]
		own_by_location[sf] = [sf, *remotes]
		order_farms_by_location[sf] = [sf] + [f for f in remotes if f not in claimed]
		claimed.update(remotes)
		if loc_of.get(sf):
			location_by_farm_location.setdefault(loc_of[sf], sf)
	farms_by_location = {loc: list(farms) for loc, farms in own_by_location.items()}

	# Remote Transfer Sales Farms share their farms: a sales farm in that list gets, after its own
	# farms, the other listed sales farms and their remote farms -- Chepsito orders draw on
	# Kapkolia, Simotwo, Torongo and Kaptumbo, trucked to Chepsito, as Kapkolia's do on Chepsito.
	# In another location a sales farm is a remote farm (_config_for).
	hubs = {r.farm for r in ps.get("sales_farms") or [] if r.farm and is_sales(r.farm)}
	# A remote farm (enabled, not a sales shelf) whose Farm Location has no sales farm -- e.g. after a
	# sales farm's own Farm Location was changed -- still sends its buckets: it is drawn on by the Remote
	# Transfer Sales Farms (else by the first sales farm), so its stock never drops out of allocation.
	orphans = [f for f in enabled_farms if not is_sales(f) and f not in claimed]
	if orphans and not hubs and sales_shelf_farms:
		farms_by_location[sales_shelf_farms[0]] += orphans
	pool = [f for hub in hubs for f in own_by_location.get(hub, [])] + orphans
	for hub in hubs:
		if hub in farms_by_location:
			farms_by_location[hub] = farms_by_location[hub] + [
				f for f in dict.fromkeys(pool) if f not in farms_by_location[hub]
			]

	return {
		"discard_age": discard_age,
		"amber_time": amber_time,
		"farm_config": farm_config,
		"farms_by_location": farms_by_location,
		"own_by_location": own_by_location,
		"order_farms_by_location": order_farms_by_location,
		"location_by_farm_location": location_by_farm_location,
	}


def _order_farm_location(farm):
	"""The allocation location (sales farm) an order of `farm` is listed under, as get_pending_sales_orders
	lists it: the location whose order farms hold it, else the first sales farm of its Farm Location;
	"" when it has none (such an order can be allocated anywhere)."""
	if not farm:
		return ""
	config = _get_production_config()
	for loc, farms in (config.get("order_farms_by_location") or {}).items():
		if farm in farms:
			return loc
	farm_location = frappe.db.get_value("Farm", farm, "farm_location")
	return (config.get("location_by_farm_location") or {}).get(farm_location) or ""


def _config_for(location):
	"""_get_production_config as `location` sees it: a sales farm of another location that it
	draws on (Remote Transfer Sales Farms) is a remote farm here -- its buckets are trucked over."""
	config = _get_production_config()
	own = set(config.get("own_by_location", {}).get(location) or [])
	if not location or not own:
		return config
	farm_config = {
		f: ({**c, "sales_shelf": 0} if f not in own else c) for f, c in config["farm_config"].items()
	}
	return {**config, "farm_config": farm_config}


def _order_sales_farm(opl):
	"""The sales farm an Order Pick List is packed at, which sets where replacements
	may come from (it and _remote_farms_of it): its Sales Order's farm when that is a
	sales-shelf farm -- an OPL's own farm can name another location (Karen orders
	carried Kapkolia), and Karen must never be offered Ravine buckets -- else the
	OPL's farm, else the transfer hub. `opl`: a name or the document."""
	from upande_packhouse.api.transfer_control import transfer_hub

	if isinstance(opl, str):
		opl = (
			frappe.db.get_value("Order Pick List", opl, ["farm", "sales_order"], as_dict=True)
			or frappe._dict()
		)
	so_farm = (
		frappe.db.get_value("Sales Order", opl.get("sales_order"), "farm") if opl.get("sales_order") else None
	)
	if so_farm and _get_production_config()["farm_config"].get(so_farm, {}).get("sales_shelf"):
		return so_farm
	return opl.get("farm") or transfer_hub(required=False)


def _remote_farms_of(farm):
	"""The remote farms trucked to `farm`: same location, not a sales-shelf farm.
	Another location's farms are never offered -- a line allocated across
	locations fails every later allocation's location check."""
	base = _get_production_config()
	for loc, own in (base.get("own_by_location") or {}).items():
		if farm in own:
			config = _config_for(loc)
			return [
				f
				for f in config["farms_by_location"].get(loc, [])
				if f != farm and not config["farm_config"].get(f, {}).get("sales_shelf")
			]
	return []


# ============================================================
# HELPER: Default delivery day
# ============================================================
@frappe.whitelist()
def downgrade_reasons() -> list:
	return frappe.get_all("Downgrade Reason", pluck="name", order_by="reason asc")


@frappe.whitelist()
def default_delivery_date() -> str:
	"""Tomorrow on the server's clock, in the site's time zone (EAT), not the
	browser's -- orders are allocated the day before they ship."""
	return add_days(nowdate(), 1)


# ============================================================
# HELPER: Location Configuration (for UI location buttons)
# ============================================================
@frappe.whitelist()
def get_location_config():
	farms_by_location = _get_production_config()["farms_by_location"]
	# Production Settings > Sales Farms That Open With All Their Farms: those open with every farm ticked
	open_all = {
		r.farm
		for r in (frappe.get_cached_doc("Production Settings").get("allocation_open_all_farms") or [])
		if r.farm
	}

	locations = []
	for loc_name, farms in farms_by_location.items():
		farm_config = _config_for(loc_name)["farm_config"]
		# The sales shelf farm for this location
		sales_farms = [f for f in farms if farm_config.get(f, {}).get("sales_shelf")]
		remote_farms = [f for f in farms if not farm_config.get(f, {}).get("sales_shelf")]
		# A location sells only through a Sales Shelf farm: with none (unticked or disabled in
		# Production Settings > Shelf Locations) it is not offered.
		if not sales_farms:
			continue

		locations.append(
			{
				"name": loc_name,
				"farms": farms,
				"sales_farms": sales_farms,
				"remote_farms": remote_farms,
				"open_all": 1 if loc_name in open_all or open_all & set(sales_farms) else 0,
				# farm details for the frontend filter checkboxes
				"farm_details": [
					{
						"farm": f,
						"sales_shelf": farm_config.get(f, {}).get("sales_shelf", 0),
						"max_allocation_age": farm_config.get(f, {}).get(
							"max_allocation_age", _get_production_config()["discard_age"]
						),
					}
					for f in farms
				],
			}
		)

	# Production Settings > Show Shortages in Sales Allocation: the Shortages tab shows only when ticked
	ps = frappe.get_cached_doc("Production Settings")
	show_shortages = cint(ps.get("show_allocation_shortages"))
	return {
		"locations": locations,
		"show_shortages": show_shortages,
		"bypass_cut_stage": bypass_cut_stage_default(),
	}


def bypass_cut_stage_default():
	"""Production Settings > Bypass Cut Stage by Default (off until ticked): every order takes buckets of any
	cut stage, on the page and in Allocate."""
	return cint(frappe.get_cached_doc("Production Settings").get("bypass_cut_stage_by_default"))


# ============================================================
# HELPER: Get confirmed stems for SO items scoped to specific farms
# Returns: { so_item_name: confirmed_stems_total }
# ============================================================
def _get_confirmed_stems_for_farms(sales_order, farm_names):
	"""
	Fetch confirmed stems from the Sales Order's custom_confirmed_stems_table
	and return totals per SO item, filtered to only the specified farms.

	Returns: dict { sales_order_item_name: total_confirmed_stems }
	"""
	if not farm_names:
		return {}, {}
	rows = _confirmed_rows(sales_order)
	if _order_hub(sales_order) in set(farm_names):
		farm_names = list({*farm_names, *(farm for _soi, farm, _stems in rows if farm)})
	farms = set(farm_names)

	# Sum stems per SO item (multiple farms at the same location may have confirmed)
	confirmed_by_item = {}
	confirmed_detail = {}  # item -> [{farm, stems}]
	for item_name, farm, stems in rows:
		if farm not in farms or not stems > 0:
			continue
		confirmed_by_item[item_name] = confirmed_by_item.get(item_name, 0) + (stems or 0)
		confirmed_detail.setdefault(item_name, []).append({"farm": farm, "stems": stems})

	return confirmed_by_item, confirmed_detail


def _read_confirmed_rows(sales_orders):
	"""{sales order: [(line, farm, stems)]}: its Confirmed Stems rows."""
	out = {so: [] for so in sales_orders}
	for parent, soi, farm, stems in frappe.db.sql(
		"""SELECT parent, sales_order_item, IFNULL(farm, ''), stems FROM `tabConfirmed Stems`
		   WHERE parent IN %(so)s AND parenttype = 'Sales Order' AND parentfield = 'custom_confirmed_stems_table'""",
		{"so": tuple(sales_orders)},
	):
		out[parent].append((soi, farm, flt(stems)))
	return out


def _confirmed_rows(sales_order):
	memo = planning_memo("confirmed_rows")
	if memo is None or sales_order not in memo:
		rows = _read_confirmed_rows([sales_order])[sales_order]
		if memo is not None:
			memo[sales_order] = rows
		return rows
	return memo[sales_order]


def _order_hub(sales_order):
	"""The order's sales farm (transfer_scheduling.order_hub), once per order in a planning pass."""
	from upande_packhouse.api.remote_transfer.transfer_scheduling import order_hub

	memo = planning_memo("order_hub")
	if memo is None:
		return order_hub(sales_order)
	if sales_order not in memo:
		memo[sales_order] = order_hub(sales_order)
	return memo[sales_order]


def _read_ac_rows(sois):
	"""{line: [Allocation Confirmation rows]} oldest change first: variety, length, team, status, release_reason."""
	out = {x: [] for x in sois}
	for r in frappe.db.sql(
		"""SELECT sales_order_item, variety, length, IFNULL(team, '') AS team, status, release_reason
		   FROM `tabAllocation Confirmation` WHERE sales_order_item IN %(s)s ORDER BY modified ASC""",
		{"s": tuple(sois)},
		as_dict=True,
	):
		out[r.sales_order_item].append(r)
	return out


def _ac_rows(sois):
	"""_read_ac_rows, in a planning pass from what prefetch_orders read for every line."""
	memo = planning_memo("ac_rows")
	if memo is None:
		return _read_ac_rows(sois)
	ask = [x for x in sois if x not in memo]
	if ask:
		memo.update(_read_ac_rows(ask))
	return {x: memo[x] for x in sois}


def _kept_confirmation(r):
	return r.status in (*allocation_plan.LIVE, "Fulfilled") or (
		r.status == "Released" and r.release_reason == "Allocated"
	)


def _confirmed_lines_only(items):
	"""The order's lines Allocation Planning confirmed (a confirmation still held, or released once allocated),
	or that have stems allocated already -- a straight line on its own, a mixed bunch or mixed box as one: any
	of its lines confirmed lists every line of it."""
	sois = [i["sales_order_item"] for i in items]
	kept = {soi for soi, rows in _ac_rows(sois).items() if any(_kept_confirmation(r) for r in rows)}
	kept |= set(
		frappe.db.sql_list(
			"""SELECT DISTINCT sales_order_item FROM `tabBucket Allocations`
			   WHERE sales_order_item IN %(s)s AND IFNULL(cancelled, 0) = 0""",
			{"s": tuple(sois)},
		)
	)
	keys = box_keys(items)
	kept_boxes = {keys.get(soi) for soi in kept} - {None}
	return [
		i for i in items if i["sales_order_item"] in kept or keys.get(i["sales_order_item"]) in kept_boxes
	]


def _planned_teams(sois):
	"""allocation_plan.planned_teams, from _ac_rows: {line: the team the plan gave it} (the latest)."""
	if planning_memo("ac_rows") is None:
		return allocation_plan.planned_teams(sois)
	out = {}
	for soi, rows in _ac_rows(sois).items():
		for r in rows:
			if r.team and _kept_confirmation(r):
				out[soi] = r.team
	return out


def _get_all_confirmed_stems(sales_order):
	"""
	Get ALL confirmed stems for a Sales Order (across all farms).
	Returns: { so_item_name: total_confirmed_stems_all_farms }
	"""
	out = {}
	for soi, _farm, stems in _confirmed_rows(sales_order):
		if stems > 0:
			out[soi] = out.get(soi, 0) + stems
	return out


# ============================================================
# PENDING SALES ORDERS
# ============================================================
PLANNED_STATUSES = ("Planned", "Reserved", "Partly Fulfilled", "Broken", "Fulfilled")


@frappe.whitelist()
def order_is_planned(sales_order: str, location: str | None = None):
	"""Whether a Sales Order opened from a link (Sales Order, Order Pick List, Orders & Workflow, Stock Visibility)
	can be allocated here: Allocation Planning confirmed it for a team, or the location lists unplanned orders.
	{"planned", "delivery_date"}; an order not planned yet goes to Confirmation & Planning instead."""
	so = frappe.db.get_value("Sales Order", sales_order, ["delivery_date", "docstatus"], as_dict=True)
	if not so:
		return {"planned": False, "delivery_date": None}
	planned = (location and location in _planning_switches()["unplanned"]) or bool(
		frappe.db.sql(
			"""SELECT 1 FROM `tabAllocation Confirmation`
			   WHERE sales_order = %(so)s AND IFNULL(team, '') != ''
			     AND (status IN %(live)s OR (status = 'Released' AND release_reason = 'Allocated')) LIMIT 1""",
			{"so": sales_order, "live": PLANNED_STATUSES},
		)
	)
	return {"planned": bool(planned), "delivery_date": str(so.delivery_date) if so.delivery_date else None}


@frappe.whitelist()
def get_pending_sales_orders(
	start_date: str | None = None,
	end_date: str | None = None,
	delivery_start: str | None = None,
	delivery_end: str | None = None,
	sales_order: str | None = None,
	location: str | None = None,
):
	# `sales_order` is the order a deep-link (Sales Order / Order Pick List
	# "Sales Allocation" button) is opening: it is listed whatever the date
	# window says, so the page can always select it.
	#
	# Bound parameters, not interpolation: every one of these four values comes
	# straight off the request, and this endpoint is whitelisted. They used to be
	# f-stringed into the WHERE clause inside quotes, so `start_date=" OR 1=1 --`
	# rewrote the query for any logged-in user.
	# Quality B (webstore, order type Shopping Cart) orders are never allocated here: their pick lists are made
	# from Grade B buckets when they are submitted (upande_packhouse.quality_b)
	date_conditions = [
		"so.docstatus = 1",
		"so.status NOT IN ('Completed', 'Closed', 'Cancelled')",
		"IFNULL(so.order_type, '') != 'Shopping Cart'",
	]
	# Sea freight orders are harvested for the order and planned by greenhouse (api/v2/sea_freight_plan), never
	# allocated from the shelf
	if frappe.db.has_column("Sales Order", "custom_mode_of_transport"):
		date_conditions.append("IFNULL(so.custom_mode_of_transport, '') != 'Sea Freight'")
	params: dict = {}

	if start_date and end_date:
		date_conditions.append("so.transaction_date BETWEEN %(start_date)s AND %(end_date)s")
		params["start_date"], params["end_date"] = start_date, end_date
	elif start_date:
		date_conditions.append("so.transaction_date >= %(start_date)s")
		params["start_date"] = start_date
	elif end_date:
		date_conditions.append("so.transaction_date <= %(end_date)s")
		params["end_date"] = end_date
	elif not (delivery_start or delivery_end):
		# No window at all: fall back to the last week's orders rather than
		# every open order ever. A delivery window alone is enough -- an order
		# posted weeks ahead for tomorrow must still show for tomorrow.
		date_conditions.append("so.transaction_date >= DATE_SUB(CURDATE(), INTERVAL 7 DAY)")

	if delivery_start and delivery_end:
		date_conditions.append("so.delivery_date BETWEEN %(delivery_start)s AND %(delivery_end)s")
		params["delivery_start"], params["delivery_end"] = delivery_start, delivery_end
	elif delivery_start:
		date_conditions.append("so.delivery_date >= %(delivery_start)s")
		params["delivery_start"] = delivery_start
	elif delivery_end:
		date_conditions.append("so.delivery_date <= %(delivery_end)s")
		params["delivery_end"] = delivery_end

	status_conditions = date_conditions[:3]
	window_clause = " AND ".join(date_conditions)
	if sales_order:
		params["sales_order"] = sales_order
		where_clause = "({0}) OR (so.name = %(sales_order)s AND {1})".format(
			window_clause, " AND ".join(status_conditions)
		)
	else:
		where_clause = window_clause

	# By delivery, and within a day in Allocation Planning's sequence (orders it has not sequenced after).
	planning = _planning_switches()
	order_by = "so.delivery_date ASC, so.transaction_date DESC"
	seq_col, team_col = "0", "NULL"
	if planning["sequence"]:
		seq_col = "IFNULL(so.custom_allocation_sequence, 0)"
		order_by = "so.delivery_date ASC, {0} = 0, {0} ASC, so.transaction_date DESC".format(seq_col)
	if planning["team"]:
		team_col = """(SELECT GROUP_CONCAT(DISTINCT ac.team ORDER BY ac.team SEPARATOR ', ')
			FROM `tabAllocation Confirmation` ac
			WHERE ac.sales_order = so.name AND ac.team != ''
			AND (ac.status IN %(planned_confirmations)s
				OR (ac.status = 'Released' AND ac.release_reason = 'Allocated')))"""
		params["planned_confirmations"] = (*allocation_plan.LIVE, "Fulfilled")

	# Only orders Allocation Planning planned (a team confirmed for them), unless the location's sales farm
	# lists the unplanned ones too -- an order opened from its own button too (order_is_planned sends it to planning).
	planned_clause = "1 = 1"
	if location not in planning["unplanned"]:
		planned_clause = """(EXISTS (
                SELECT 1 FROM `tabAllocation Confirmation` _pac
                WHERE _pac.sales_order = so.name AND IFNULL(_pac.team, '') != ''
                  AND (_pac.status IN ('Planned', 'Reserved', 'Partly Fulfilled', 'Broken', 'Fulfilled')
                       OR (_pac.status = 'Released' AND _pac.release_reason = 'Allocated')))"""
		planned_clause += ")"

	# Locations stand alone: an order whose farm belongs to a location is allocated there and nowhere
	# else. An order with no such farm goes by Allocation Planning: one confirmed only against another
	# location's farms has nothing to allocate here; one not confirmed anywhere can be allocated anywhere.
	location_clause = "1 = 1"
	location_farms = _get_production_config()["farms_by_location"].get(location) if location else None
	if location:
		params["order_location"] = location
		params["location_farms"] = tuple(location_farms or ["\x00"])
		config = _get_production_config()
		params["order_farms"] = tuple(config.get("order_farms_by_location", {}).get(location) or ["\x00"])
		# a farm not in Shelf Locations (or disabled there) lists under the first sales farm of its Farm Location
		params["listed_farms"] = tuple(
			{f for farms in (config.get("order_farms_by_location") or {}).values() for f in farms} or ["\x00"]
		)
		params["order_farm_locations"] = tuple(
			[fl for fl, sf in (config.get("location_by_farm_location") or {}).items() if sf == location]
			or ["\x00"]
		)
		from upande_packhouse.api.remote_transfer.transfer_scheduling import _so_farm_expr

		so_farm = _so_farm_expr("so")
		location_clause = """({so_farm} IN %(order_farms)s
            OR EXISTS (
                SELECT 1 FROM `tabAllocation Confirmation` _lac
                JOIN `tabPacking Teams` _lpt ON _lpt.name = _lac.team
                WHERE _lac.sales_order = so.name
                  AND (_lac.status IN ('Planned', 'Reserved', 'Partly Fulfilled', 'Broken', 'Fulfilled')
                       OR (_lac.status = 'Released' AND _lac.release_reason = 'Allocated'))
                  AND COALESCE(NULLIF(_lpt.sales_farm, ''), NULLIF(_lpt.location, '')) = %(order_location)s)
            OR ({so_farm} NOT IN %(listed_farms)s AND EXISTS (
                SELECT 1 FROM `tabFarm` f WHERE f.name = {so_farm} AND f.farm_location IN %(order_farm_locations)s))
            OR (NOT EXISTS (
                SELECT 1 FROM `tabFarm` f WHERE f.name = {so_farm} AND IFNULL(f.farm_location, '') != '')
              AND (NOT EXISTS (
                SELECT 1 FROM `tabConfirmed Stems` cs
                WHERE cs.parent = so.name AND cs.parenttype = 'Sales Order'
                  AND cs.parentfield = 'custom_confirmed_stems_table' AND cs.stems > 0)
              OR EXISTS (
                SELECT 1 FROM `tabConfirmed Stems` cs
                WHERE cs.parent = so.name AND cs.parenttype = 'Sales Order'
                  AND cs.parentfield = 'custom_confirmed_stems_table' AND cs.stems > 0
                  AND cs.farm IN %(location_farms)s))))""".replace("{so_farm}", so_farm)

	# nosemgrep: frappe-sql-format-injection -- interpolates a module-level constant, never request data
	sql = f"""
        WITH so_stats AS (
            SELECT
                so.name AS so_name,
                COUNT(soi.name) AS total_items,
                COUNT(CASE WHEN opl.docstatus = 1 THEN 1 END) AS submitted_items,
                SUM(soi.stock_qty) AS ordered_stems,
                GROUP_CONCAT(soi.item_code ORDER BY soi.idx SEPARATOR ', ') AS item_codes,
                GROUP_CONCAT(DISTINCT NULLIF(TRIM(soi.custom_length), '') ORDER BY soi.custom_length SEPARATOR ', ') AS lengths,
                GROUP_CONCAT(DISTINCT NULLIF(TRIM(
                    CASE WHEN IFNULL(ig.parent_item_group, '') IN ('', 'All Item Groups')
                        THEN it.item_group ELSE ig.parent_item_group END
                ), '') SEPARATOR ', ') AS item_groups,
                MAX(CASE WHEN soi.custom_mixed_box = 1 THEN 1 ELSE 0 END) AS has_mixed,
                MAX(CASE WHEN (soi.custom_mixed_box = 0 OR soi.custom_mixed_box IS NULL) THEN 1 ELSE 0 END) AS has_straight
            FROM `tabSales Order` so
            INNER JOIN `tabSales Order Item` soi ON so.name = soi.parent
            LEFT JOIN `tabOrder Pick List` opl ON soi.custom_opl = opl.name
            LEFT JOIN `tabItem` it ON it.name = soi.item_code
            LEFT JOIN `tabItem Group` ig ON ig.name = it.item_group
            WHERE {where_clause}
            GROUP BY so.name
        )
        SELECT
            so.name, so.customer, so.transaction_date, so.delivery_date,
            so.custom_order_name, so.grand_total AS total, so.currency,
            so.status, so.custom_priority,
            ss.total_items, ss.submitted_items, ss.ordered_stems, ss.item_codes,
            ss.lengths, ss.item_groups, ss.has_mixed, ss.has_straight,
            {seq_col} AS planning_sequence, {team_col} AS planning_team
        FROM `tabSales Order` so
        INNER JOIN so_stats ss ON so.name = ss.so_name
        WHERE {location_clause} AND {planned_clause}
        ORDER BY {order_by}
    """

	try:
		# nosemgrep: frappe-sql-format-injection -- the only f-string holes are
		# `where_clause`, built above from fixed SQL fragments; all request values
		# travel in `params` as bound parameters.
		rows = frappe.db.sql(sql, params, as_dict=True)
	except Exception as e:
		frappe.log_error("Pending SOs Error", frappe.get_traceback())
		frappe.throw(_("Error loading sales orders: {0}").format(str(e)))
	_attach_allocation_percentage(rows)
	_attach_boxes(rows)
	return _first_of_every_team(rows) if planning["sequence"] else rows


def _attach_allocation_percentage(rows):
	"""How far each order is allocated, by STEMS (allocated / ordered) -- stem-based, not submitted pick lists, so
	remote-farm allocations still in transit register. Read for these orders only: summed inside the order list's
	query it went over every allocation ever made, for every order, each time the page loaded."""
	if not rows:
		return
	allocated = dict(
		frappe.db.sql(
			"""SELECT soi.parent, SUM(ba.quantity_allocated)
			   FROM `tabSales Order Item` soi
			   JOIN `tabBucket Allocations` ba ON ba.sales_order_item = soi.name AND ba.cancelled = 0
			   WHERE soi.parent IN %(so)s
			   GROUP BY soi.parent""",
			{"so": tuple(r.name for r in rows)},
		)
	)
	for r in rows:
		ordered = flt(r.get("ordered_stems"))
		r.allocation_percentage = (
			round(min(100.0, flt(allocated.get(r.name)) * 100.0 / ordered), 1) if ordered else None
		)


def _attach_boxes(rows):
	"""Each order's boxes: `boxes_required` (a straight line's own boxes, a mixed box or bunch once) and
	`boxes_full`, the whole boxes its allocated stems fill (a mix only as many as its scarcest line fills)."""
	if not rows:
		return
	lines = frappe.db.sql(
		"""
		SELECT soi.parent, soi.name, soi.stock_qty, soi.custom_number_of_boxes, soi.custom_packrate,
			soi.custom_packrate_mixed_box, soi.custom_mixed_box, soi.custom_mix_group,
			soi.custom_mixed_bunch, soi.custom_bunch_group, soi.custom_mix_name,
			soi.custom_line, soi.custom_length,
			(SELECT COALESCE(SUM(ba.quantity_allocated), 0) FROM `tabBucket Allocations` ba
			 WHERE ba.sales_order_item = soi.name AND ba.cancelled = 0) AS allocated
		FROM `tabSales Order Item` soi
		WHERE soi.parent IN %(so)s
		""",
		{"so": tuple(r.name for r in rows)},
		as_dict=True,
	)
	# a spec's mono and mixed bunches are one box (box_groups); and a spec's mixed lines at one length are one
	# set of boxes, as the order counts them (box_math / _set_order_summary): a mix split by boxes (a variety
	# substituted in its later boxes) is the same boxes, not more of them
	from upande_packhouse.box_groups import spec_of

	keys = box_keys(lines)
	groups = defaultdict(list)
	for ln in lines:
		mixed = cint(ln.custom_mixed_box) or cint(ln.custom_mixed_bunch)
		key = ("spec", spec_of(ln)) if mixed and spec_of(ln) else keys[ln.name]
		groups[(ln.parent, key)].append(ln)
	required, full = defaultdict(int), defaultdict(int)
	for (so, _key), members in groups.items():
		boxes = max(cint(m.custom_number_of_boxes) or 1 for m in members)
		filled = boxes
		for m in members:
			mixed = cint(m.custom_mixed_box) or cint(m.custom_mixed_bunch)
			rate = flt(m.custom_packrate_mixed_box if mixed else m.custom_packrate)
			own = cint(m.custom_number_of_boxes) or 1
			per_box = rate or flt(m.stock_qty) / own
			if per_box > 0:
				# a line in fewer of the boxes is complete once its own boxes are
				filled = min(filled, int(boxes * min(1.0, flt(m.allocated) / per_box / own) + 1e-9))
		required[so] += boxes
		full[so] += filled
	for r in rows:
		r.boxes_required = required.get(r.name, 0)
		r.boxes_full = full.get(r.name, 0)


def _first_of_every_team(rows):
	"""Within a delivery day, Allocation Planning's sequence from the first to the last: allocation (and Allocate
	all) works down it in that order. `planning_position` is the order's place in the day's sequence;
	`team_positions` its place in each of its teams' queues (its lines show their team's)."""
	planned = [r.name for r in rows if cint(r.planning_sequence)]
	if not planned:
		return rows
	teams_of = defaultdict(list)
	for so, team, _stems in frappe.db.sql(
		"""SELECT sales_order, team, SUM(stems) AS stems FROM `tabAllocation Confirmation`
		   WHERE sales_order IN %(s)s AND IFNULL(team, '') != ''
		     AND (status != 'Released' OR release_reason = 'Allocated')
		   GROUP BY sales_order, team ORDER BY stems DESC, team""",
		{"s": tuple(planned)},
	):
		teams_of[so].append(team)
	queue = defaultdict(int)
	team_queue = defaultdict(int)
	for r in sorted(
		(r for r in rows if cint(r.planning_sequence)), key=lambda r: (r.delivery_date, r.planning_sequence)
	):
		queue[r.delivery_date] += 1
		r.planning_position = queue[r.delivery_date]
		# an order shared by several teams has a place in each of their queues: its lines show their team's
		r.team_positions = {}
		for team in teams_of.get(r.name) or []:
			team_queue[(r.delivery_date, team)] += 1
			r.team_positions[team] = team_queue[(r.delivery_date, team)]
	# stable: orders not in the plan keep the query's order, after the planned ones of their day
	return sorted(
		rows,
		key=lambda r: (
			r.delivery_date,
			not cint(r.planning_sequence),
			r.get("planning_position") or 0,
			cint(r.planning_sequence),
		),
	)


@frappe.whitelist()
def get_order_allocation_status(sales_order: str | None):
	"""How far ONE order is allocated, by stems -- same allocated/ordered ratio
	get_pending_sales_orders computes for the whole list, scoped to a single
	order so the Sales Order form's Actions button can label itself without
	pulling the entire pending-orders list. Used to pick "Allocate" /
	"Continue Allocating" / "View Allocation"."""
	if not sales_order:
		frappe.throw(_("Sales Order is required"))

	row = frappe.db.sql(
		"""
        SELECT
            SUM(soi.stock_qty) AS ordered_stems,
            COALESCE(MAX(alloc.allocated), 0) AS allocated_stems
        FROM `tabSales Order Item` soi
        LEFT JOIN (
            SELECT soi2.parent AS so_name, SUM(ba.quantity_allocated) AS allocated
            FROM `tabBucket Allocations` ba
            INNER JOIN `tabSales Order Item` soi2 ON soi2.name = ba.sales_order_item
            WHERE ba.cancelled = 0
            GROUP BY soi2.parent
        ) alloc ON alloc.so_name = soi.parent
        WHERE soi.parent = %s
    """,
		sales_order,
		as_dict=True,
	)

	ordered = float((row[0].ordered_stems if row else 0) or 0)
	allocated = float((row[0].allocated_stems if row else 0) or 0)
	pct = round(min(100, allocated * 100.0 / ordered), 1) if ordered > 0 else 0

	if pct <= 0:
		status = "none"
	elif pct >= 100:
		status = "full"
	else:
		status = "partial"

	return {"ordered_stems": ordered, "allocated_stems": allocated, "percentage": pct, "status": status}


@frappe.whitelist()
def get_order_filter_options():
	"""Complete option lists for the order-list Length and Item-group filters.

	Fetched from the masters (Stem Length, and the item groups ever ordered) rather
	than from whatever orders are on screen — so every value is selectable even when
	no currently-loaded order uses it.
	"""
	# All stem lengths from the master, sorted by their numeric (cm) value.
	lengths = [
		r["name"]
		for r in frappe.db.sql(
			"""
        SELECT name FROM `tabStem Length`
        ORDER BY CAST(REGEXP_REPLACE(name, '[^0-9]', '') AS UNSIGNED), name
    """,
			as_dict=True,
		)
	]

	# Parent item groups of every item that has ever been ordered (keeps the list complete
	# but relevant — no Consumable / Chemical-Mix noise from unrelated groups).
	item_groups = [
		r["item_group"]
		for r in frappe.db.sql(
			"""
        SELECT DISTINCT CASE WHEN IFNULL(ig.parent_item_group, '') IN ('', 'All Item Groups')
            THEN it.item_group ELSE ig.parent_item_group END AS item_group
        FROM `tabItem` it
        INNER JOIN `tabSales Order Item` soi ON soi.item_code = it.name
        LEFT JOIN `tabItem Group` ig ON ig.name = it.item_group
        WHERE it.item_group IS NOT NULL AND TRIM(it.item_group) <> ''
        ORDER BY 1
    """,
			as_dict=True,
		)
	]

	# Real Packing Teams, bundled into this SAME call rather than fetched
	# independently -- this page already waits on this call before an
	# operator can do anything useful, so putting teams here (instead of a
	# separate frappe.call racing against the operator's first click) makes
	# it structurally impossible for a team <select> to render before the
	# real list has arrived.
	from upande_packhouse.quality_b import quality_b_teams

	# export teams only: a Quality B team packs webstore orders
	qb_teams = quality_b_teams()
	rows = [
		r
		for r in frappe.get_all(
			"Packing Teams", fields=["name", "sales_farm", "location"], order_by="name asc"
		)
		if r.name not in qb_teams
	]
	teams = [r.name for r in rows]

	return {
		"lengths": lengths,
		"item_groups": item_groups,
		"teams": teams,
		# where each team packs: the board offers a location only its own teams
		"team_locations": {r.name: r.sales_farm or r.location or "" for r in rows},
	}


# ============================================================
# GET SO ITEMS + AVAILABLE BUCKETS
# UPDATED: Exclude in_transit buckets from availability
# ============================================================
# A Bucket Allocations row (alias ba, its status bas2) still holds stems: its order is not cancelled, and the
# order's pick list has not issued that bucket before the stems now on the shelf were shelved -- a bucket label
# reused for a new harvest after an issue that left its old hold outstanding (a downgraded line was settled on
# the picked length's status only). Shelved before the issue, the stems on the shelf are the ones issued: the
# hold stays.
LIVE_HOLD_SQL = """NOT EXISTS (
	SELECT 1 FROM `tabPick List Item` lh_p
	JOIN `tabOrder Pick List` lh_o ON lh_o.name = lh_p.parent AND lh_o.docstatus < 2
	WHERE lh_p.sales_order_item = ba.sales_order_item AND lh_p.bucket = bas2.bucket_id
	  AND (IFNULL(lh_p.issued, 0) = 1 OR IFNULL(lh_p.issued_offline, 0) = 1)
	  AND COALESCE(lh_p.issued_at, lh_p.modified) < (
		SELECT MAX(lh_s.date_added) FROM `tabShelf Item` lh_s
		WHERE lh_s.bucket_id = bas2.bucket_id AND lh_s.variety = bas2.item_code
	  )
) AND NOT EXISTS (SELECT 1 FROM `tabSales Order` lh_so WHERE lh_so.name = ba.sales_order AND lh_so.docstatus = 2)"""


def _settle_issued_rows(bas):
	"""Mark issued the outstanding rows of `bas` that LIVE_HOLD_SQL does not count as held: their pick list
	issued the bucket before it was shelved again, but the issue did not settle the row (a downgraded pick,
	or a save that lost a race)."""
	if bas.is_new():
		return
	# nosemgrep: frappe-sql-format-injection -- LIVE_HOLD_SQL is a constant; every value is bound
	held = set(
		frappe.db.sql_list(
			f"""SELECT ba.name FROM `tabBucket Allocations` ba
			    JOIN `tabBucket Allocation Status` bas2 ON bas2.name = ba.parent
			    WHERE ba.parent = %(p)s AND ba.cancelled = 0 AND IFNULL(ba.issued, 0) = 0 AND {LIVE_HOLD_SQL}""",
			{"p": bas.name},
		)
	)
	for row in bas.bucket_allocations:
		if not row.cancelled and not row.issued and row.name not in held:
			row.issued = 1


def planning_memo(name):
	"""A dict kept for the length of one planning pass (frappe.flags.sa2_planning: Allocate all, its steps), for
	reads that do not change while it runs -- each order of the pass asks for the same buckets again. None outside
	a pass: a release writes as it goes, so it always reads afresh."""
	if not frappe.flags.sa2_planning:
		return None
	memo = getattr(frappe.local, "sa2_planning_memo", None)
	if memo is None:
		memo = frappe.local.sa2_planning_memo = {}
	return memo.setdefault(name, {})


def end_planning_memo():
	frappe.local.sa2_planning_memo = None


def released_holders(bucket_ids):
	"""(bucket, variety, length) -> [{sales_order, order_name, customer, qty}]: the orders whose outstanding
	allocation holds stems of the bucket."""
	bucket_ids = [b for b in bucket_ids or [] if b]
	if not bucket_ids:
		return {}
	memo = planning_memo("released_holders")
	if memo is not None:
		ask = [b for b in set(bucket_ids) if b not in memo]
		if ask:
			fresh = _released_holders(ask)
			for b in ask:
				memo[b] = {k: v for k, v in fresh.items() if k[0] == b}
		out = {}
		for b in set(bucket_ids):
			out.update(memo[b])
		return out
	return _released_holders(bucket_ids)


def _released_holders(bucket_ids):
	out = {}
	# nosemgrep: frappe-sql-format-injection -- LIVE_HOLD_SQL is a constant; every value is bound
	for r in frappe.db.sql(
		f"""SELECT bas2.bucket_id, bas2.item_code, IFNULL(bas2.stem_length, '') AS stem_length,
		           ba.sales_order, ba.sales_order_item, so.custom_order_name AS order_name, so.customer,
		           so.delivery_date, soi.custom_length AS line_length, SUM(ba.quantity_allocated) AS qty
		    FROM `tabBucket Allocations` ba
		    JOIN `tabBucket Allocation Status` bas2 ON bas2.name = ba.parent
		    LEFT JOIN `tabSales Order` so ON so.name = ba.sales_order
		    LEFT JOIN `tabSales Order Item` soi ON soi.name = ba.sales_order_item
		    WHERE ba.parenttype = 'Bucket Allocation Status' AND ba.cancelled = 0 AND IFNULL(ba.issued, 0) = 0
		      AND bas2.bucket_id IN %(b)s AND {LIVE_HOLD_SQL}
		    GROUP BY bas2.bucket_id, bas2.item_code, bas2.stem_length, ba.sales_order, ba.sales_order_item
		    HAVING qty > 0""",
		{"b": tuple(bucket_ids)},
		as_dict=True,
	):
		out.setdefault((r.bucket_id, r.item_code, r.stem_length), []).append(
			{
				"sales_order": r.sales_order,
				"sales_order_item": r.sales_order_item,
				"order_name": r.order_name or r.sales_order,
				"customer": r.customer or "",
				"delivery_date": str(r.delivery_date or ""),
				"variety": r.item_code,
				"length": r.line_length or r.stem_length,
				"qty": flt(r.qty),
				# released: on the order's allocation (and its pick list), not waiting release
				"kind": "released",
			}
		)
	return out


def pending_hold_lines(bucket_ids):
	return _per_bucket_memo("pending_hold_lines", _pending_hold_lines_read, bucket_ids, lambda k: k[0])


def _pending_hold_lines_read(bucket_ids):
	"""{(bucket, variety, length): [{sales_order, sales_order_item, order_name, customer, delivery_date,
	variety, length, qty, kind}]}: the order lines whose allocation waiting release holds stems of the bucket."""
	bucket_ids = [b for b in bucket_ids or [] if b]
	if not bucket_ids or not frappe.db.table_exists("Pending Allocation Row"):
		return {}
	out = {}
	for r in frappe.db.sql(
		"""SELECT r.bucket_id, r.item_code, IFNULL(r.stem_length, '') AS stem_length, p.sales_order,
		          r.sales_order_item, so.custom_order_name AS order_name, so.customer, so.delivery_date,
		          soi.custom_length AS line_length, SUM(r.qty) AS qty
		FROM `tabPending Allocation Row` r
		JOIN `tabPending Allocation` p ON p.name = r.parent AND r.parenttype = 'Pending Allocation'
		LEFT JOIN `tabSales Order` so ON so.name = p.sales_order
		LEFT JOIN `tabSales Order Item` soi ON soi.name = r.sales_order_item
		WHERE p.status = 'Pending' AND r.bucket_id IN %(b)s
		GROUP BY r.bucket_id, r.item_code, IFNULL(r.stem_length, ''), p.sales_order, r.sales_order_item
		HAVING qty > 0""",
		{"b": tuple(bucket_ids)},
		as_dict=True,
	):
		out.setdefault((r.bucket_id, r.item_code, r.stem_length), []).append(
			{
				"sales_order": r.sales_order,
				"sales_order_item": r.sales_order_item,
				"order_name": r.order_name or r.sales_order,
				"customer": r.customer or "",
				"delivery_date": str(r.delivery_date or ""),
				"variety": r.item_code,
				"length": r.line_length or r.stem_length,
				"qty": flt(r.qty),
				# allocated, waiting release
				"kind": "pending",
			}
		)
	return out


# Stems an unissued pick row of a live pick list takes from a bucket while its line holds no outstanding
# allocation there (cancelled, or the row lost): its release already moved them out of the receiving store, so
# they are not free -- offered again, the next release failed "N needed in <store>, 0.0 on hand". A pick row from
# before the bucket's latest harvest belongs to an earlier life of the bucket and holds nothing; nor does one older
# than any stock a shelf still offers.
ORPHAN_PICKS_SQL = """
	SELECT p.bucket, p.item_code, IFNULL(p.stem_length, '') AS stem_length, SUM(p.stock_qty) AS qty
	FROM `tabPick List Item` p
	JOIN `tabOrder Pick List` o ON o.name = p.parent AND p.parenttype = 'Order Pick List' AND o.docstatus < 2
	WHERE p.bucket IN %(buckets)s
	  AND p.creation >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)
	  AND IFNULL(p.issued, 0) = 0 AND IFNULL(p.issued_offline, 0) = 0
	  AND NOT EXISTS (
		SELECT 1 FROM `tabBucket Allocations` oba
		JOIN `tabBucket Allocation Status` obas ON obas.name = oba.parent
		WHERE obas.bucket_id = p.bucket AND obas.item_code = p.item_code
		  AND oba.sales_order_item IN (p.sales_order_item, p.custom_sale_order_item)
		  AND oba.cancelled = 0 AND IFNULL(oba.issued, 0) = 0
	  )
	  AND NOT EXISTS (
		SELECT 1 FROM `tabStock Entry` ose
		WHERE ose.custom_bucket_id = p.bucket AND ose.stock_entry_type = 'Harvesting'
		  AND ose.docstatus != 2 AND ose.creation > p.creation
	  )
	GROUP BY p.bucket, p.item_code, IFNULL(p.stem_length, '')
"""


def variety_discard_ages(item_codes, default):
	"""{variety: its discard age}: its own (Item), its item group's row, else `default` (discard_age_resolver)."""
	try:
		from upande_quality.upande_quality.doctype.production_settings.production_settings import (
			discard_age_resolver,
		)

		age_for = discard_age_resolver()
	except ImportError:
		return {v: flt(default) for v in item_codes}
	return {v: flt(age_for(v)) or flt(default) for v in item_codes}


def longest_discard_age(default=None):
	"""The longest discard age Production Settings sets anywhere (a variety's own, an item group's row, the
	default): how far back a read of stock still under its discard age has to look."""
	ps = frappe.get_cached_doc("Production Settings")
	ages = [flt(default if default is not None else ps.discard_age)]
	ages += [flt(r.discard_age) for r in ps.get("discard_age_by_item_group") or []]
	if frappe.db.has_column("Item", "custom_discard_age"):
		ages.append(flt(frappe.db.sql("SELECT MAX(custom_discard_age) FROM `tabItem`")[0][0]))
	return max(ages)


def _query_shelf_buckets(item_codes, active_farms, discard_age):
	"""Shelf stock of these varieties at these farms, one row per (bucket, variety, length, shelf), with its
	outstanding allocation and whether it is in transit; younger than each variety's discard age (its own, its
	group's, else `discard_age`), off discard requests."""
	ages = variety_discard_ages(item_codes, discard_age)
	ic_placeholders = ", ".join(["%s"] * len(item_codes))
	farm_placeholders = ", ".join(["%s"] * len(active_farms))
	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	rows = frappe.db.sql(
		f"""
        SELECT
            si.bucket_id,
            si.variety AS item_code,
            si.stem_length,
            COALESCE(si.stem_qty, 0) AS total_qty,
            si.warehouse,
            COALESCE(si.harvest_date, si.date_added) AS harvest_date,
            s.name AS shelf_location,
            s.farm AS shelf_farm,
            DATEDIFF(CURDATE(), COALESCE(si.harvest_date, si.date_added)) AS age_days,
            TIMESTAMPDIFF(HOUR, si.date_added, %s) AS hours_since_shelved,
            si.date_added AS date_added,
            COALESCE(ba_out.qty, 0) AS allocated_qty,
            GREATEST(0, COALESCE(si.stem_qty, 0) - COALESCE(ba_out.qty, 0)) AS available_qty,
            COALESCE(si.cut_stage, '') AS cut_stage,
            COALESCE(bas.in_transit, 0) AS in_transit
        FROM (
            -- One row per (bucket, variety, length, shelf). Shelving can write the
            -- same bucket's stems as several rows (one per receiving row), and a
            -- per-row LEFT JOIN to Bucket Allocation Status would subtract the
            -- whole allocation from EACH row -- which is how the page showed
            -- -40 / -30 for a 70-stem bucket fully allocated.
            SELECT bucket_id, variety, stem_length, parent,
                   SUM(COALESCE(stem_qty, 0)) AS stem_qty,
                   MIN(date_added) AS date_added,
                   MIN(harvest_date) AS harvest_date,
                   MIN(warehouse) AS warehouse,
                   MIN(cut_stage) AS cut_stage
            FROM `tabShelf Item`
            -- only this order's varieties at the farms in view: grouping the whole table for every
            -- order was most of Allocate all's time
            WHERE variety IN ({ic_placeholders})
              AND parent IN (SELECT name FROM `tabShelf` WHERE farm IN ({farm_placeholders}))
            GROUP BY bucket_id, variety, stem_length, parent
        ) si
        INNER JOIN `tabShelf` s ON s.name = si.parent
        LEFT JOIN `tabBucket Allocation Status` bas
            ON bas.bucket_id = si.bucket_id
            AND bas.item_code = si.variety
            AND COALESCE(bas.stem_length, '') = COALESCE(si.stem_length, '')
        -- Allocated = the bucket's OUTSTANDING allocation rows (not cancelled, not issued),
        -- counted here the way allocation counts them (recompute_bas_quantities), not the
        -- stored allocated_quantity: a stale figure offered stems allocation then refused
        -- ("Over-allocation on bucket ...: 0.0 available").
        LEFT JOIN (
            SELECT ba.parent, SUM(ba.quantity_allocated) AS qty
            FROM `tabBucket Allocations` ba
            JOIN `tabBucket Allocation Status` bas2 ON bas2.name = ba.parent
            WHERE ba.parenttype = 'Bucket Allocation Status' AND ba.cancelled = 0 AND IFNULL(ba.issued, 0) = 0
              AND bas2.item_code IN ({ic_placeholders})
              AND {LIVE_HOLD_SQL}
            GROUP BY ba.parent
        ) ba_out ON ba_out.parent = bas.name
        WHERE s.farm IN ({farm_placeholders})
          AND si.variety IN ({ic_placeholders})
          AND DATEDIFF(CURDATE(), COALESCE(si.harvest_date, si.date_added)) < %s
          {DISCARD_EXCLUSION}
    """,
		[
			now_datetime(),
			*item_codes,
			*active_farms,
			*item_codes,
			*active_farms,
			*item_codes,
			max([flt(discard_age), *ages.values()]),
		],
		as_dict=True,
	)
	rows = [r for r in rows if flt(r["age_days"]) < ages.get(r["item_code"], flt(discard_age))]
	_take_off_gone_stems(rows)
	_hold_orphan_picks(rows)
	_hold_bundles(rows)
	return rows


def _take_off_gone_stems(rows):
	"""Take off each shelf row the stems that already left its bucket (issued, discarded or rejected), as allocating
	does before its over-allocation check: a shelf row nobody cleared offered stems allocation then refused."""
	spent = cap_to_fill(rows, variety="item_code", qty="total_qty")
	for r in rows:
		gone = spent.get(id(r), 0)
		if gone:
			r["total_qty"] = flt(r["total_qty"]) - gone
			r["available_qty"] = max(0.0, r["total_qty"] - flt(r["allocated_qty"]))


# each team's unissued stems of a bucket on its pick lists (a bucket that travels is not bundled)
TEAM_PICKS_SQL = """
	SELECT p.bucket, p.item_code, IFNULL(p.stem_length, '') AS stem_length, IFNULL(o.team, '') AS team,
	       SUM(p.stock_qty) AS qty
	FROM `tabPick List Item` p
	JOIN `tabOrder Pick List` o ON o.name = p.parent AND p.parenttype = 'Order Pick List' AND o.docstatus < 2
	WHERE p.bucket IN %(buckets)s
	  AND p.creation >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)
	  AND IFNULL(p.issued, 0) = 0 AND IFNULL(p.issued_offline, 0) = 0
	GROUP BY p.bucket, p.item_code, IFNULL(p.stem_length, ''), IFNULL(o.team, '')
"""


def _hold_bundles(rows):
	"""Keep off each bucket's free stems what its teams' pick lists hold past their stems, to each team's next
	whole bundle (bundles.py): the issuer takes the bundle, so no other team is offered those stems."""
	buckets = tuple(
		{r.get("bucket_id") for r in rows if r.get("bucket_id") and not cint(r.get("in_transit"))}
	)
	if not buckets:
		return
	held = defaultdict(float)
	for bucket, item, length, _team, qty in frappe.db.sql(TEAM_PICKS_SQL, {"buckets": buckets}):
		extra = bundles.over(flt(qty), bundles.bundle_stems(item))
		if extra > 1e-9:
			held[(str(bucket).upper(), item, length or "")] += extra
	for r in rows:
		if cint(r.get("in_transit")):
			continue
		qty = held.pop((str(r.get("bucket_id")).upper(), r.get("item_code"), r.get("stem_length") or ""), 0)
		if qty:
			free_before = flt(r.get("available_qty"))
			r["available_qty"] = max(0.0, free_before - qty)
			r["bundle_held"] = free_before - r["available_qty"]


def _hold_orphan_picks(rows):
	"""Count what unissued pick rows hold of these shelf rows' buckets with no allocation behind them
	(ORPHAN_PICKS_SQL) as allocated: read once for the buckets listed, kept off each row's free stems."""
	buckets = tuple({r.bucket_id for r in rows if r.bucket_id})
	if not buckets:
		return
	held = defaultdict(float)
	for bucket, item, length, qty in frappe.db.sql(ORPHAN_PICKS_SQL, {"buckets": buckets}):
		held[(str(bucket).upper(), item, length or "")] += flt(qty)
	if not held:
		return
	for r in rows:
		key = (str(r.bucket_id).upper(), r.item_code, r.stem_length or "")
		qty = held.pop(key, 0)
		if qty:
			free_before = flt(r.available_qty)
			r.allocated_qty = flt(r.allocated_qty) + qty
			r.available_qty = max(0.0, free_before - qty)
			r.orphan_removed = free_before - flt(r.available_qty)


def _shelf_buckets(item_codes, active_farms, discard_age):
	"""_query_shelf_buckets; in a planning pass each variety is read once for every order (prefetch_orders reads
	them all up front), with what is held of its buckets, and each order gets its own copy of the rows."""
	memo = planning_memo("shelf")
	if memo is None:
		return _query_shelf_buckets(item_codes, active_farms, discard_age)
	store = memo.setdefault((tuple(sorted(active_farms)), discard_age), {})
	missing = [v for v in item_codes if v not in store]
	if missing:
		rows = _query_shelf_buckets(missing, active_farms, discard_age)
		for v in missing:
			store[v] = []
		for r in rows:
			store[r["item_code"]].append(r)
		# what is held of these buckets, for every order of the pass, in one read each
		ids = {r["bucket_id"] for r in rows}
		farm_config = _config_for(None)["farm_config"]
		_attach_hours_cooled(rows)
		pending_holds(ids)
		released_holders(ids)
		pending_hold_lines(ids)
		remote_bucket_owners(
			{r["bucket_id"] for r in rows if not farm_config.get(r["shelf_farm"], {}).get("sales_shelf")}
		)
	return [dict(r) for v in item_codes for r in store.get(v, [])]


def _active_farms(location, selected_farms, config):
	"""The farms an order's buckets are read from: the selected ones of the location, else its sales shelves,
	else all its farms (as get_sales_order_items_with_buckets picks them)."""
	if isinstance(selected_farms, str):
		selected_farms = json.loads(selected_farms or "[]")
	location_farms = config["farms_by_location"].get(location, []) if location else []
	if selected_farms:
		active = [f for f in selected_farms if f in location_farms]
	else:
		active = [f for f in location_farms if config["farm_config"].get(f, {}).get("sales_shelf")]
	return active or location_farms


def prefetch_orders(sales_orders, location, selected_farms=None, stock=True):
	"""In a planning pass: every variety these orders need read from the shelves at once (with what is held of
	the buckets), so reading each order afterwards takes nothing more from the database for its stock."""
	if planning_memo("shelf") is None or not sales_orders or not location:
		return
	config = _config_for(location)
	farms = _active_farms(location, selected_farms, config)
	codes = frappe.db.sql_list(
		"SELECT DISTINCT item_code FROM `tabSales Order Item` WHERE parent IN %(s)s",
		{"s": tuple(sales_orders)},
	)
	if stock and farms and codes:
		_shelf_buckets(codes, farms, config["discard_age"])
	lines = frappe.db.sql_list(
		"SELECT name FROM `tabSales Order Item` WHERE parent IN %(s)s", {"s": tuple(sales_orders)}
	)
	planning_memo("line_allocations").update(_read_line_allocations(lines))
	planning_memo("order_items").update(_read_order_items(list(sales_orders)))
	if codes:
		_item_metadata(codes)
	planned_stems(lines)
	from upande_packhouse.api.remote_transfer.transfer_scheduling import order_hubs

	planning_memo("order_hub").update(order_hubs(list(sales_orders)))
	planning_memo("confirmed_rows").update(_read_confirmed_rows(list(sales_orders)))
	planning_memo("ac_rows").update(_read_ac_rows(lines or [""]))
	# stems waiting release, per line (day_allocation._pending_stems)
	waiting = planning_memo("pending_stems")
	for x in lines:
		waiting[x] = 0.0
	for soi, qty in frappe.db.sql(
		"""SELECT r.sales_order_item, SUM(r.qty) FROM `tabPending Allocation Row` r
		   JOIN `tabPending Allocation` p ON p.name = r.parent AND r.parenttype = 'Pending Allocation'
		   WHERE p.status = 'Pending' AND r.sales_order_item IN %(s)s GROUP BY r.sales_order_item""",
		{"s": tuple(lines) or ("",)},
	):
		waiting[soi] = flt(qty)


def _read_order_items(sales_orders):
	"""{sales order: its lines, in order} as get_sales_order_items_with_buckets reads them."""
	out = {so: [] for so in sales_orders}
	for r in frappe.db.sql(
		"""
        SELECT
            soi.parent AS _parent,
            soi.name AS sales_order_item,
            soi.idx,
            soi.item_code,
            soi.item_name,
            soi.qty,
            soi.conversion_factor,
            soi.uom,
            soi.stock_uom,
            soi.custom_length AS required_length,
            soi.stock_qty AS original_stock_qty,
            soi.custom_ordered_quantity AS original_ordered_qty,
            soi.custom_mixed_box,
            soi.custom_mix_group,
            soi.custom_mix_name,
            soi.custom_mixed_bunch,
            soi.custom_bunch_group,
            soi.custom_line AS specification,
            soi.custom_cut_stage,
            soi.custom_number_of_boxes,
            soi.custom_packrate,
            soi.custom_packrate_mixed_box,
            opl.team AS opl_team,
            soi.custom_opl AS opl_name,
            IF(opl.docstatus = 1, 1, 0) AS opl_submitted
        FROM `tabSales Order Item` soi
        LEFT JOIN `tabOrder Pick List` opl ON opl.name = soi.custom_opl AND opl.docstatus < 2
        WHERE soi.parent IN %(so)s
        ORDER BY soi.parent, soi.idx
    """,
		{"so": tuple(sales_orders)},
		as_dict=True,
	):
		out[r.pop("_parent")].append(r)
	return out


def _order_items(sales_order):
	"""The order's lines; in a planning pass from what prefetch_orders read for every order at once (a copy:
	the caller adds to its rows)."""
	memo = planning_memo("order_items")
	if memo is None or sales_order not in memo:
		rows = _read_order_items([sales_order])[sales_order]
		if memo is not None:
			memo[sales_order] = rows
	else:
		rows = memo[sales_order]
	return [frappe._dict(r) for r in rows]


def _item_metadata(item_codes):
	"""{item: {item_code, headsize, color}}, in a planning pass read once per item."""
	memo = planning_memo("item_metadata")
	ask = [c for c in item_codes if memo is None or c not in memo]
	got = {}
	if ask:
		got = {
			r["item_code"]: r
			for r in frappe.db.sql(
				"""SELECT name AS item_code, custom_headsize_cm AS headsize, custom_color AS color
				   FROM `tabItem` WHERE name IN %(c)s""",
				{"c": tuple(ask)},
				as_dict=True,
			)
		}
		if memo is not None:
			for c in ask:
				memo[c] = got.get(c)
	if memo is None:
		return got
	return {c: memo[c] for c in item_codes if memo.get(c)}


def _read_line_allocations(so_item_names):
	"""{line: [(bucket, variety, length, stems)]}: each line's allocation (not cancelled), per bucket row."""
	out = {soi: [] for soi in so_item_names}
	if not so_item_names:
		return out
	for soi, bucket, variety, length, qty in frappe.db.sql(
		"""SELECT ba.sales_order_item, bas.bucket_id, bas.item_code, COALESCE(bas.stem_length, ''),
		          SUM(ba.quantity_allocated)
		   FROM `tabBucket Allocations` ba
		   INNER JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
		   WHERE ba.sales_order_item IN %(s)s AND ba.cancelled = 0
		   GROUP BY ba.sales_order_item, bas.bucket_id, bas.item_code, COALESCE(bas.stem_length, '')""",
		{"s": tuple(so_item_names)},
	):
		out[soi].append((bucket, variety, length, flt(qty)))
	return out


def _line_allocations(so_item_names, bucket_ids):
	"""({line: stems allocated}, {(bucket, variety, length, line): stems}) for these lines on these buckets -- in
	a planning pass from what prefetch_orders read for every line at once."""
	memo = planning_memo("line_allocations")
	if memo is None or any(soi not in memo for soi in so_item_names):
		got = _read_line_allocations(so_item_names)
		if memo is not None:
			memo.update(got)
	else:
		got = {soi: memo[soi] for soi in so_item_names}
	per_item, per_bucket = {}, {}
	for soi, rows in got.items():
		for bucket, variety, length, qty in rows:
			per_item[soi] = per_item.get(soi, 0) + qty
			if bucket in bucket_ids:
				key = (bucket, variety, length, soi)
				per_bucket[key] = per_bucket.get(key, 0) + qty
	return per_item, per_bucket


def _per_bucket_memo(name, fn, bucket_ids, bucket_of):
	"""fn(bucket_ids) -> {key: value}, in a planning pass read once per bucket (bucket_of(key) is its bucket)."""
	memo = planning_memo(name)
	if memo is None:
		return fn(bucket_ids)
	bucket_ids = {b for b in bucket_ids or () if b}
	ask = [b for b in bucket_ids if b not in memo]
	if ask:
		fresh = fn(ask)
		for b in ask:
			memo[b] = {}
		for k, v in fresh.items():
			memo.setdefault(bucket_of(k), {})[k] = v
	out = {}
	for b in bucket_ids:
		out.update(memo.get(b) or {})
	return out


def _tsnap(buckets):
	"""The shelf rows still in play at one step of the allocator, for explain_available."""
	return {
		(b["bucket_id"], b["stem_length"] or "", b["shelf_location"]): {
			"item": b["item_code"],
			"qty": flt(b["total_qty"]),
			"farm": b["shelf_farm"],
			"age": b["age_days"],
			"hours_cooled": b.get("hours_cooled"),
			"available": flt(b["available_qty"]),
			"orphan_removed": flt(b.get("orphan_removed")),
		}
		for b in buckets
	}


def _tnote(tr, item, b, rule, **kw):
	"""explain_available only: what became of one shelf row on the traced line."""
	if tr is not None and tr.get("line") == item["sales_order_item"]:
		tr["line_rows"].setdefault((b["bucket_id"], b["stem_length"] or "", b["shelf_location"]), {}).update(
			rule=rule, **kw
		)


@frappe.whitelist()
def get_sales_order_items_with_buckets(
	sales_order: str | None,
	location: str | None = None,
	selected_farms: str | list | dict | None = None,
	filter_headsize: str | list | dict | None = None,
	filter_color: str | list | dict | None = None,
	filter_cut_stage: str | list | dict | None = None,
	bypass_cut_stage: str | int | float | None = None,
):
	if not sales_order:
		frappe.throw(_("Sales Order is required"))

	bypass_cut_stage = cint(bypass_cut_stage)
	# set only by explain_available, which asks each rule what it took off
	tr = getattr(frappe.local, "sa2_trace", None)

	if isinstance(selected_farms, str):
		selected_farms = json.loads(selected_farms)

	headsize_list = []
	if filter_headsize:
		if isinstance(filter_headsize, str):
			headsize_list = [h.strip() for h in filter_headsize.split(",") if h.strip()]
		elif isinstance(filter_headsize, list):
			headsize_list = filter_headsize

	color_list = []
	if filter_color:
		if isinstance(filter_color, str):
			color_list = [c.strip() for c in filter_color.split(",") if c.strip()]
		elif isinstance(filter_color, list):
			color_list = filter_color

	cut_stage_list = []
	if filter_cut_stage:
		if isinstance(filter_cut_stage, str):
			cut_stage_list = [s.strip() for s in filter_cut_stage.split(",") if s.strip()]
		elif isinstance(filter_cut_stage, list):
			cut_stage_list = filter_cut_stage

	config = _config_for(location)
	discard_age = config["discard_age"]
	amber_time = config["amber_time"]
	farm_config = config["farm_config"]
	farms_by_location = config["farms_by_location"]

	location_farms = farms_by_location.get(location, []) if location else []

	if not location_farms:
		frappe.throw(_("No enabled farms found for location: {0}").format(location))

	if selected_farms:
		active_farms = [f for f in selected_farms if f in location_farms]
	else:
		active_farms = [f for f in location_farms if farm_config.get(f, {}).get("sales_shelf")]

	if not active_farms:
		active_farms = location_farms

	farm_max_age = {
		f: farm_config.get(f, {}).get("max_allocation_age", _get_production_config()["discard_age"])
		for f in active_farms
	}
	if tr is not None:
		tr.update(
			location_farms=location_farms,
			active_farms=active_farms,
			discard_age=discard_age,
			farm_max_age=farm_max_age,
		)

	# Where an in-transit bucket is heading: this location's sales-shelf farm,
	# the same value _allocate_stock_with_buckets_impl decides `needs_transfer`
	# against. NOT `preferred_farm`, which is merely wherever the most
	# exact-length stock happens to sit and can name the bucket's own origin.
	transit_destination = next((f for f in location_farms if farm_config.get(f, {}).get("sales_shelf")), "")

	confirmed_by_item, confirmed_detail = _get_confirmed_stems_for_farms(sales_order, location_farms)

	items = _order_items(sales_order)

	if not items:
		return []

	# Cut-stage matching is driven entirely by what THIS Sales Order Item
	# itself carries in custom_cut_stage -- not a fresh re-lookup of the
	# spec's own cut_stage, and not a rose-type rule (e.g. "sprays never
	# have one"). custom_cut_stage is populated from the spec at fill time
	# (see spec_autofill._detail_payload) but is the order's own value from
	# then on -- re-deriving it from the spec here could disagree if the
	# spec changed since, or silently apply a filter to a line whose own
	# cut_stage was never set (a mismatch this used to force on Spray Roses
	# lines in particular, since some spray specs do carry a spec cut_stage,
	# but the packhouse's own spray grading step has no cut_stage concept to
	# match it against). No filter at all when custom_cut_stage is blank.

	all_confirmed = _get_all_confirmed_stems(sales_order)
	planned_total = planned_stems([i["sales_order_item"] for i in items])
	line_farm = processing_farms(sales_order, [i["sales_order_item"] for i in items], location)
	from upande_packhouse.api.v2.allocation_teams import sales_farm_for_location

	here_farm = sales_farm_for_location(location) if location else None

	# A line planned in Allocation Planning is allocated up to the stems confirmed for it; one not planned up
	# to what was ordered (less what another location confirmed for itself). A line confirmed only for another
	# location's farms belongs to that location and is left out here.
	filtered_items = []
	for item in items:
		so_item_name = item["sales_order_item"]
		my_confirmed = confirmed_by_item.get(so_item_name, 0)
		total_all_confirmed = all_confirmed.get(so_item_name, 0)
		others_confirmed = total_all_confirmed - my_confirmed
		ordered_qty = item["original_ordered_qty"] or item["original_stock_qty"] or 0
		if flt(item["original_stock_qty"]) <= 0:
			continue  # emptied: its variety was substituted onto the variety's own line in the mix
		if here_farm and line_farm.get(so_item_name) and line_farm[so_item_name] != here_farm:
			continue  # processed at another sales farm: its team's
		if my_confirmed <= 0 and total_all_confirmed > 0 and not here_farm:
			continue
		# planned: what Allocation Planning confirmed for it here; not planned: what was ordered, less what
		# another sales farm confirmed for itself
		# planned here (or planned and already allocated in full, so nothing is left on its confirmations)
		target = planned_total.get(so_item_name, 0) if my_confirmed > 0 or others_confirmed <= 0 else 0
		item["pending_stock_qty"] = target if target > 0 else max(0, ordered_qty - others_confirmed)
		item["planned_stems"] = target
		item["confirmed_stems"] = my_confirmed
		item["confirmed_detail"] = confirmed_detail.get(so_item_name, [])
		item["total_all_confirmed"] = total_all_confirmed
		item["others_confirmed"] = others_confirmed
		item["balance_available"] = max(0, ordered_qty - total_all_confirmed)
		item["not_planned"] = 0 if total_all_confirmed > 0 else 1
		item["plan_blocked"] = 0
		filtered_items.append(item)

	items = filtered_items

	if not items:
		return []

	# Allocation Planning decides what is allocated: a line (a mix, all its lines) Allocation Planning has not
	# confirmed is not listed, nor planned by Allocate all -- unless the sales farm lists unplanned orders.
	if location not in _planning_switches()["unplanned"]:
		items = _confirmed_lines_only(items)
		if not items:
			return []

	# The team Allocation Planning confirmed each line for, for lines not on a pick list yet.
	if _planning_switches()["team"]:
		planned = _planned_teams([i["sales_order_item"] for i in items])
		for item in items:
			item["planning_team"] = planned.get(item["sales_order_item"])

	item_codes = list({i["item_code"] for i in items})

	metadata_map = _item_metadata(item_codes)

	if headsize_list or color_list:
		filtered = []
		for item in items:
			meta = metadata_map.get(item["item_code"], {})
			item_headsize = str(meta.get("headsize", "")).strip()
			item_color = str(meta.get("color", "")).strip()

			headsize_match = not headsize_list or item_headsize in headsize_list
			color_match = not color_list or item_color in color_list

			if headsize_match and color_match:
				filtered.append(item)

		items = filtered

		if not items:
			return []

		item_codes = list({i["item_code"] for i in items})

	# ── In-transit buckets STAY allocatable ──────────────────────────────────
	# A bucket on its way to the sales shelf still physically holds its stems,
	# and they will all be at the destination when it lands, so a second order
	# may legitimately claim from it. It is surfaced with in_transit = 1 so the
	# page can badge it rather than hide it. Availability here is the shelf
	# row's own count minus what is already allocated -- it never reads
	# BucketAllocationStatus.available_quantity -- so nothing else needs to move.
	# Submission is still gated: opl_submit_blockers holds the OPL until the
	# bucket actually arrives.
	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	buckets = _shelf_buckets(item_codes, active_farms, discard_age)
	if tr is not None:
		tr["st_shelf"] = _tsnap(buckets)

	buckets = [
		b
		for b in buckets
		if b["age_days"] <= farm_max_age.get(b["shelf_farm"], _get_production_config()["discard_age"])
	]
	if tr is not None:
		tr["st_age"] = _tsnap(buckets)

	# ── Exclude buckets still cooling: fewer hours in the cold store than this farm's cooling_hours
	# (Shelf Locations, Production Settings), counted from when the bucket was received into a cold store,
	# at whichever farm -- not from its shelving, which for a remote bucket comes after the truck. 0 hours
	# (the default) means this farm has no cooling requirement configured.
	# a planning pass read the cooling with the stock (prefetch_orders): the rows carry it already
	if any("hours_cooled" not in b for b in buckets):
		_attach_hours_cooled(buckets)
	buckets = [
		b
		for b in buckets
		if (b["hours_cooled"] or 0) >= farm_config.get(b["shelf_farm"], {}).get("cooling_hours", 0)
	]
	if tr is not None:
		tr["st_cool"] = _tsnap(buckets)

	# ── Apply cut_stage filter to buckets ──
	if cut_stage_list:
		buckets = [b for b in buckets if any(_cut_stage_fits(b.get("cut_stage"), s) for s in cut_stage_list)]
	if tr is not None:
		tr["st_cutlist"] = _tsnap(buckets)

	so_item_names = [i["sales_order_item"] for i in items]

	allocated_dict, per_bucket_per_item = _line_allocations(so_item_names, {b["bucket_id"] for b in buckets})

	buckets_by_item = {}
	for b in buckets:
		buckets_by_item.setdefault(b["item_code"], []).append(b)

	# Stems other orders have allocated and are waiting to confirm are not free here either.
	pending = pending_holds({b["bucket_id"] for b in buckets})
	# Stems released orders hold: shown with the order that holds them
	released = released_holders({b["bucket_id"] for b in buckets})
	pending_lines = pending_hold_lines({b["bucket_id"] for b in buckets})
	# A remote farm's bucket is requested whole: one order holding it takes the whole bucket off the farm
	owners = remote_bucket_owners(
		{b["bucket_id"] for b in buckets if not farm_config.get(b["shelf_farm"], {}).get("sales_shelf")}
	)

	for item in items:
		meta = metadata_map.get(item["item_code"], {})
		item["headsize"] = meta.get("headsize", "")
		item["color"] = meta.get("color", "")
		# the line's cut stage is enforced on Standard Roses only
		item["spec_cut_stage"] = (
			(item.get("custom_cut_stage") or None) if _cut_stage_applies(item["item_code"]) else None
		)

		item_buckets = buckets_by_item.get(item["item_code"], [])
		req_cm = _parse_cm(item["required_length"])

		exact = []
		downgrade = []

		for b in item_buckets:
			# Spec-driven lines only ever see buckets at the spec's own cut
			# stage — no manual range filter needed or offered for these.
			# Bypassed entirely when the allocator has explicitly checked
			# "bypass cut stage" on the page, so mismatched buckets become
			# selectable instead of being silently hidden.
			if (
				not bypass_cut_stage
				and item["spec_cut_stage"]
				and not _cut_stage_fits(b.get("cut_stage"), item["spec_cut_stage"])
			):
				_tnote(tr, item, b, "spec_cut", cut=b.get("cut_stage"))
				continue

			b_cm = _parse_cm(b["stem_length"])
			is_sales_shelf = farm_config.get(b["shelf_farm"], {}).get("sales_shelf", 0)

			if b_cm == req_cm and b_cm > 0:
				status = "exact"
			elif b_cm > req_cm and b_cm > 0:
				status = "downgrade"
			else:
				_tnote(tr, item, b, "length")
				continue

			allocated_here = per_bucket_per_item.get(
				(b["bucket_id"], b["item_code"], b["stem_length"] or "", item["sales_order_item"]), 0
			)

			held_for = [
				(so, q)
				for so, q in pending.get((b["bucket_id"], b["item_code"], b["stem_length"] or ""), [])
				if so != sales_order
			]
			held_others = sum(q for _so, q in held_for)
			available_here = max(0.0, (b["available_qty"] or 0) - held_others)
			pending_removed = (b["available_qty"] or 0) - available_here
			remote_removed = 0.0
			if not is_sales_shelf and owners.get(b["bucket_id"], set()) - {sales_order}:
				remote_removed = available_here
				available_here = 0.0
			_tnote(
				tr,
				item,
				b,
				"offered",
				status=status,
				pending=pending_removed,
				remote=remote_removed,
				final=available_here,
				mine=allocated_here,
			)

			if available_here <= 1e-9 and not allocated_here:
				continue
			# less free than one bunch of the line: kept off the bucket list, but FIFO takes it first (a bunch takes
			# its stems from as many buckets as it needs) and "Why aren't more buckets showing?" lists it
			remnant = (
				1
				if available_here < (flt(item.get("conversion_factor")) or 1) - 1e-9 and not allocated_here
				else 0
			)

			entry = {
				"bucket_id": b["bucket_id"],
				"stem_length": b["stem_length"],
				"total_qty": b["total_qty"],
				"allocated_qty": b["allocated_qty"],
				"available_qty": available_here,
				"remnant": remnant,
				"held_for_others": held_others,
				"allocated_to_this_item": allocated_here,
				"age_days": b["age_days"],
				"hours_since_shelved": b["hours_since_shelved"],
				"hours_cooled": b.get("hours_cooled"),
				"shelf_location": b["shelf_location"],
				"shelf_farm": b["shelf_farm"],
				"harvest_date": b["harvest_date"],
				"date_added": b.get("date_added"),
				"warehouse": b["warehouse"],
				"cut_stage": b.get("cut_stage", ""),
				"length_status": status,
				"is_sales_shelf": is_sales_shelf,
				"awaiting_transfer": 0 if is_sales_shelf else 1,
				# Already allocated to someone and physically on its way to the
				# sales shelf -- allocatable, but shown as in transit.
				"in_transit": cint(b.get("in_transit")),
				# allocated to other orders, waiting their confirmation: [{"sales_order", "qty"}]
				"held_for": [{"sales_order": so, "qty": q} for so, q in held_for],
				# the same, line by line, for the page to show and take the bucket back from
				"held_for_lines": [
					h
					for h in pending_lines.get((b["bucket_id"], b["item_code"], b["stem_length"] or ""), [])
					if h["sales_order"] != sales_order
				],
				# released orders holding stems of it (already taken off available_qty)
				"held_by": [
					h
					for h in released.get((b["bucket_id"], b["item_code"], b["stem_length"] or ""), [])
					if h["sales_order"] != sales_order
				],
				"transit_to": transit_destination if cint(b.get("in_transit")) else "",
				"downgrade_approval": (
					"amber_expired" if (b["age_days"] or 0) >= amber_time else "requires_approval"
				)
				if status == "downgrade"
				else "",
			}

			if status == "exact":
				exact.append(entry)
			else:
				downgrade.append(entry)

		farm_exact_qty = {}
		for b in exact:
			farm_exact_qty[b["shelf_farm"]] = farm_exact_qty.get(b["shelf_farm"], 0) + (
				b["available_qty"] or 0
			)

		# The sales farm's own shelves first (packed now), then the remote farms (wait for the truck); oldest
		# first within each (FIFO).
		sales_farms = [f for f in farm_exact_qty if farm_config.get(f, {}).get("sales_shelf")]
		preferred_farm = (
			sales_farms[0]
			if sales_farms
			else (max(farm_exact_qty, key=farm_exact_qty.get) if farm_exact_qty else None)
		)

		def full_held(b):
			"""Nothing free here: every stem held by other orders (waiting release or on their pick lists)."""
			return bool(b.get("held_for") or b.get("held_by")) and (b["available_qty"] or 0) <= 0

		def sort_key(b):
			# buckets held for other orders (nothing free here) go after every free one
			held = 1 if full_held(b) else 0
			remote = 0 if farm_config.get(b["shelf_farm"], {}).get("sales_shelf") else 1
			# same harvest day: the bucket this line already takes from, then one already started, before a
			# full one is opened -- a top-up finishes the bucket instead of leaving stems on two
			started = 0 if flt(b["allocated_to_this_item"]) > 0 else 1
			opened = 0 if flt(b["available_qty"]) < flt(b["total_qty"]) - 1e-9 else 1
			return (
				held,
				remote,
				b["age_days"] * -1,
				started,
				opened,
				flt(b["available_qty"]),
				str(b.get("date_added") or ""),
				b["bucket_id"] or "",
			)

		exact.sort(key=sort_key)
		downgrade.sort(key=sort_key)

		compatible = exact + downgrade
		# every free bucket first, then those held for other orders
		compatible = [b for b in compatible if not full_held(b)] + [b for b in compatible if full_held(b)]

		item["batches"] = compatible
		item["total_available_qty"] = sum(b["available_qty"] for b in compatible)
		item["total_allocated_qty"] = allocated_dict.get(item["sales_order_item"], 0)
		item["has_sufficient_stock"] = item["total_available_qty"] >= item["pending_stock_qty"]
		item["preferred_farm"] = preferred_farm
		item["amber_time"] = amber_time

	# Allocate all (frappe.flags.sa2_planning) plans from the shelves only: what is still arriving and whose
	# order a downgrade would short are for the page's own view, not the plan.
	if items and location and active_farms and not frappe.flags.sa2_planning:
		_attach_incoming_stems(items, location, active_farms)
	else:
		for item in items:
			item["incoming_exact_stems"] = 0

	_attach_downgrade_conflicts(items, sales_order)
	# the box each line is packed in: a spec's mixed bunches and its mixed box are one box (box_groups), so the
	# page counts a mix's boxes over all of them, not per card
	keys = box_keys(items)
	per_bunch = _planning_switches()["per_bunch"]
	for item in items:
		item["box_key"] = "|".join(str(k) for k in keys.get(item["sales_order_item"], ()))
		# the card the line is listed on: its box, or with Show Mixes per Bunch its mixed bunch / mono bunches
		if per_bunch and cint(item.get("custom_mixed_bunch")) and item.get("custom_bunch_group"):
			item["card_key"] = "bunch|{0}".format(item["custom_bunch_group"])
		elif per_bunch and cint(item.get("custom_mixed_box")) and item.get("custom_mix_group"):
			item["card_key"] = "mono|{0}".format(item["custom_mix_group"])
		else:
			item["card_key"] = item["box_key"]
	_spec_bunches(items)
	# the slot a line fills, by the rule the release and the packing guide pack by: shared with the variety added
	# beside it (a spec slot, or with no spec the same colour), so the page and Allocate all count them as one
	slots = order_slots(sales_order) if sales_order else {}
	for item in items:
		item["slot_key"] = slots.get(item["sales_order_item"]) or ""
	return items


def order_slots(sales_order):
	"""{line: slot} for the lines of this order that share a slot with another line (_slot_keys); {} when none
	does. The slot as one string, the same on the page and in the planner."""
	lines = frappe.get_all(
		"Sales Order Item",
		filters={"parent": sales_order},
		fields=[
			"name",
			"parent",
			"idx",
			"item_code",
			"stock_qty",
			"conversion_factor",
			"custom_line",
			"custom_length",
			"custom_number_of_boxes",
			"custom_mixed_box",
			"custom_mixed_bunch",
			"custom_bunch_group",
			"custom_mix_group",
			"custom_mix_name",
		],
	)
	if not any(cint(ln.custom_mixed_box) or cint(ln.custom_mixed_bunch) for ln in lines):
		return {}
	keys = _slot_keys(lines)
	count = defaultdict(int)
	for k in keys.values():
		count[k] += 1
	return {n: "|".join(str(x) for x in k) for n, k in keys.items() if count[k] > 1}


def _slot_keys(lines):
	"""{line name: slot} for one order's lines: the lines of a box packed in the same bunches stem for stem -- a
	variety and the one added beside it (Add variety) -- share a slot: the same spec slot, or with no spec the same
	part of the box, colour, crop and stems a bunch. A box counts a slot's stems together. Any other line (a
	straight line, a variety of no colour) is a slot of its own."""
	from upande_packhouse.spec_autofill import _crop_of

	def name(ln):
		return ln.get("sales_order_item") or ln.get("name")

	rows = [
		{
			"sales_order_item": name(ln),
			"idx": ln.get("idx"),
			"item_code": ln.get("item_code"),
			"specification": ln.get("custom_line") or ln.get("specification"),
			"custom_mixed_box": cint(ln.get("custom_mixed_box")),
			"custom_mixed_bunch": cint(ln.get("custom_mixed_bunch")),
			"custom_bunch_group": ln.get("custom_bunch_group"),
			"custom_mix_group": ln.get("custom_mix_group"),
		}
		for ln in lines
	]
	_spec_bunches(rows)
	keys = box_keys(lines)
	codes = list({r["item_code"] for r in rows if r["item_code"]})
	colour = (
		{
			r.name: r.custom_color
			for r in frappe.get_all("Item", filters={"name": ("in", codes)}, fields=["name", "custom_color"])
		}
		if codes
		else {}
	)

	def whole_bunches(ln):
		boxes = cint(ln.get("custom_number_of_boxes")) or 1
		bunch = flt(ln.get("conversion_factor")) or 1
		share = flt(ln.get("stock_qty")) / boxes / bunch
		return abs(share - round(share)) < 1e-6

	out, guess = {}, defaultdict(list)
	for ln, r in zip(lines, rows, strict=True):
		n = r["sales_order_item"]
		box = keys.get(n)
		hue = colour.get(r["item_code"])
		out[n] = ("line", n)
		if not box or box[0] == "line":
			continue
		if r.get("spec_slot"):
			out[n] = (box, "spec", r["spec_slot"])
		elif hue:
			part = r["custom_bunch_group"] if r["custom_mixed_bunch"] else "mono"
			guess[(box, part, hue, _crop_of(r["item_code"]), flt(ln.get("conversion_factor")))].append(ln)
	# no spec: varieties of one colour are separate orders of them (Madam Bombastic 100 + Bombastic 100 a box)
	# unless they share bunches -- a variety added beside another, its stems not whole bunches a box
	for key, members in guess.items():
		if len(members) > 1 and not all(whole_bunches(ln) for ln in members):
			for ln in members:
				out[name(ln)] = key
	return out


def _spec_bunches(items):
	"""Each mixed line's bunch on its specification, the way the box is packed: `spec_bunch` (the spec's bunch
	id), `spec_bunch_pos` (where the spec lists it), `spec_bunch_type`, and its slot's `spec_primary` and
	`spec_alts` (the slot: the varieties of the bunch of one colour and crop), and `spec_slot`."""
	from upande_packhouse.spec_autofill import _crop_of

	mixed = [
		i
		for i in items
		if i.get("specification") and (i.get("custom_mixed_box") or i.get("custom_mixed_bunch"))
	]
	specs = list({i["specification"] for i in mixed})
	if not specs:
		return
	box = frappe.get_all(
		"Spec Box Item",
		filters={"parent": ("in", specs), "parenttype": "Specifications"},
		fields=["parent", "idx", "bunch_id", "bunch_type", "length"],
		order_by="parent, idx",
	)
	var = frappe.get_all(
		"Spec Approved Variety",
		filters={"parent": ("in", specs), "parenttype": "Specifications"},
		fields=["parent", "idx", "bunch_id", "variety", "colour", "is_primary"],
		order_by="parent, idx",
	)
	kind, pos = {}, {}
	for b in box:
		if b.bunch_id:
			key = (b.parent, str(b.bunch_id))
			kind.setdefault(key, b.bunch_type)
			pos.setdefault(key, b.idx)
	colour = {
		r.name: r.custom_color
		for r in frappe.get_all(
			"Item",
			filters={"name": ("in", list({i["item_code"] for i in mixed} | {v.variety for v in var}))},
			fields=["name", "custom_color"],
		)
	}

	def slot(spec, bid, variety):
		rows = [v for v in var if v.parent == spec and str(v.bunch_id or "") == bid]
		mine = next((v for v in rows if v.variety == variety), None)
		hue = (mine.colour if mine else None) or colour.get(variety)
		crop = _crop_of(variety)
		same = [v for v in rows if (v.colour or colour.get(v.variety)) == hue and _crop_of(v.variety) == crop]
		if not same and kind.get((spec, bid)) == "Mono Bunch":
			same = rows
		return same

	def put(item, bid):
		spec = item["specification"]
		item["spec_bunch"] = bid
		item["spec_bunch_pos"] = pos.get((spec, bid))
		item["spec_bunch_type"] = kind.get((spec, bid))
		same = slot(spec, bid, item["item_code"])
		item["spec_primary"] = next((v.variety for v in same if v.is_primary), None)
		item["spec_alts"] = [v.variety for v in same if v.variety != item["item_code"]]
		# the slot: varieties of it are packed in the same bunches, stem for stem
		item["spec_slot"] = "{0}:{1}".format(bid, same[0].variety if same else item["item_code"])

	monos = []
	for item in sorted(mixed, key=lambda i: i.get("idx") or 0):
		spec = item["specification"]
		if item.get("custom_mixed_bunch"):
			group = str(item.get("custom_bunch_group") or "")
			bid = group.rsplit("::", 1)[-1] if "::" in group else ""
			if (spec, bid) in kind:
				put(item, bid)
			continue
		monos.append(item)
	# a mono bunch: the spec's mono bunch approving its variety; a variety the spec does not list sits in the bunch
	# of the line it was added beside (the line before it), else in the mono bunch no line claims
	claimed, unmatched = set(), []
	for item in monos:
		spec = item["specification"]
		bid = next(
			(
				str(v.bunch_id)
				for v in var
				if v.parent == spec
				and v.variety == item["item_code"]
				and kind.get((spec, str(v.bunch_id or ""))) == "Mono Bunch"
				and (spec, str(v.bunch_id)) not in claimed
			),
			None,
		)
		if bid:
			claimed.add((spec, bid))
			put(item, bid)
		else:
			unmatched.append(item)
	by_idx = {(i.get("custom_mix_group"), i.get("idx")): i for i in monos}
	for item in unmatched:
		spec = item["specification"]
		before = by_idx.get((item.get("custom_mix_group"), (item.get("idx") or 0) - 1))
		if before and before.get("spec_bunch"):
			put(item, before["spec_bunch"])
			continue
		free = next(
			(
				b
				for (s, b), t in sorted(kind.items(), key=lambda kv: pos.get(kv[0]) or 0)
				if s == spec and t == "Mono Bunch" and (s, b) not in claimed
			),
			None,
		)
		if free:
			claimed.add((spec, free))
			put(item, free)


AVAILABLE_RULES = [
	(1, "Order's location", "Only the farms of the order's location are searched."),
	(
		2,
		"Farms in view",
		"Only the farms ticked on the page, or the location's sales-shelf farms when none are ticked.",
	),
	(3, "Same variety", "Only stems of this line's variety."),
	(
		4,
		"Line filters",
		"The headsize and colour filters on the page choose which lines are shown. They remove no stems of a line.",
	),
	(5, "Open discard request", "A bucket on an open discard request is excluded whole."),
	(6, "Discard age", "A bucket older than the discard age in Production Settings is excluded."),
	(7, "Farm max age", "A bucket older than its farm's max allocation age is excluded."),
	(8, "Cooling", "A bucket that has not spent its farm's cooling hours in a cold store yet is excluded."),
	(
		9,
		"Cut stage",
		"Standard Roses lines only see buckets at their own cut stage (unless bypassed), and the page's cut stage filter applies.",
	),
	(
		10,
		"Stem length",
		"Only the line's length (exact) or longer (downgrade). Shorter stems are never offered.",
	),
	(
		11,
		"Allocated to orders",
		"Stems still allocated to orders (not cancelled, not issued) are taken off, this line's own included.",
	),
	(
		12,
		"Held by pick rows with no allocation",
		"Stems an unissued pick row has taken from the bucket after its allocation was cancelled or lost are not free.",
	),
	(
		13,
		"Pending allocations",
		"Stems other orders have allocated and are waiting to confirm are taken off.",
	),
	(
		14,
		"Released orders",
		"Stems held by released orders are inside rule 11. Shown against the order that holds them.",
	),
	(
		15,
		"Remote bucket owned by another order",
		"A bucket on a farm with no sales shelf is requested whole. While another order holds it, it counts as 0 here.",
	),
	(
		16,
		"Less than one bunch free",
		"A bucket with under one bunch free stays listed, flagged as a remnant. Its stems still count.",
	),
	(17, "Available", "What is left, summed over every bucket offered, exact length plus downgrades."),
	(
		18,
		"Order of the list",
		"Sales-shelf farm first, then remote farms, oldest first. This changes the order only, not the total.",
	),
]


def _funnel_step(n, before, removed, rows):
	rule = next(r for r in AVAILABLE_RULES if r[0] == n)
	rows = sorted(rows, key=lambda r: -r["stems"])
	return {
		"n": n,
		"rule": rule[1],
		"text": rule[2],
		"before": before,
		"removed": removed,
		"after": before - removed,
		"buckets": rows[:12],
		"more": max(0, len(rows) - 12),
	}


def _add_holding_orders(rows, sales_order_item, variety):
	"""The orders whose live allocations hold each bucket, on the 'Allocated to orders' rows."""
	if not rows:
		return
	held = frappe.db.sql(
		"""SELECT bas.bucket_id, IFNULL(bas.stem_length, '') AS length, ba.sales_order,
		          ba.sales_order_item = %(line)s AS this_line, so.customer_name AS customer, so.delivery_date,
		          SUM(ba.quantity_allocated) AS stems
		   FROM `tabBucket Allocations` ba
		   JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
		   LEFT JOIN `tabSales Order` so ON so.name = ba.sales_order
		   WHERE bas.bucket_id IN %(buckets)s AND bas.item_code = %(variety)s
		     AND ba.cancelled = 0 AND IFNULL(ba.issued, 0) = 0
		   GROUP BY bas.bucket_id, bas.stem_length, ba.sales_order, this_line, so.customer_name, so.delivery_date
		   HAVING stems > 0
		   ORDER BY so.delivery_date, ba.sales_order""",
		{"buckets": tuple({r["bucket"] for r in rows}), "line": sales_order_item, "variety": variety},
		as_dict=True,
	)
	for r in rows:
		r["orders"] = [
			{
				"sales_order": h.sales_order,
				"customer": h.customer,
				"delivery_date": str(h.delivery_date or ""),
				"stems": flt(h.stems),
				"this_line": cint(h.this_line),
			}
			for h in held
			if h.bucket_id == r["bucket"] and (not h.length or not r["length"] or h.length == r["length"])
		]


def _age_gap(everything, held_buckets, max_age_of, discard_age):
	"""Buckets the farms do not use although they are not due for discard yet: older than the farm's max
	allocation age, younger than the discard age."""
	rows = sorted(
		(
			{
				"bucket": r.bucket_id,
				"length": r.stem_length,
				"farm": r.farm,
				"stems": flt(r.qty),
				"age": cint(r.age),
				"max_age": max_age_of[r.farm],
			}
			for r in everything
			if r.farm in max_age_of
			and r.bucket_id not in held_buckets
			and max_age_of[r.farm] < cint(r.age) < flt(discard_age)
		),
		key=lambda g: (-g["age"], g["farm"] or "", g["bucket"]),
	)
	return {
		"discard_age": discard_age,
		"farms": [{"farm": f, "max_age": a} for f, a in max_age_of.items() if a < flt(discard_age)],
		"buckets": rows,
		"stems": sum(g["stems"] for g in rows),
	}


@frappe.whitelist()
def explain_available(
	sales_order: str,
	sales_order_item: str,
	location: str,
	selected_farms: str | list | None = None,
	filter_headsize: str | list | dict | None = None,
	filter_color: str | list | dict | None = None,
	filter_cut_stage: str | list | dict | None = None,
	bypass_cut_stage: str | int | float | None = None,
):
	"""How one line's Available figure is reached: from every stem of its variety on a shelf, down through
	each allocation rule, one row per rule with the stems it took off. Built from the allocator's own pass
	(get_sales_order_items_with_buckets writes what each rule did to frappe.local.sa2_trace), so it cannot
	disagree with the page; `matches_page` says whether the funnel's last row equals the page's figure."""
	frappe.has_permission("Sales Order", "read", sales_order, throw=True)
	frappe.local.sa2_trace = tr = {"line": sales_order_item, "line_rows": {}}
	try:
		items = get_sales_order_items_with_buckets(
			sales_order,
			location,
			selected_farms,
			filter_headsize,
			filter_color,
			filter_cut_stage,
			bypass_cut_stage,
		)
	finally:
		frappe.local.sa2_trace = None
	item = next((i for i in items or [] if i["sales_order_item"] == sales_order_item), None)
	if not item:
		frappe.throw(_("This line is not on the allocation page for {0}.").format(location))

	variety = item["item_code"]
	location_farms = set(tr.get("location_farms") or [])
	active = set(tr.get("active_farms") or [])
	discard_age = variety_discard_ages([variety], tr.get("discard_age") or 0)[variety]
	held_buckets = set(
		frappe.db.sql_list(
			"""SELECT DISTINCT drb.bucket_id FROM `tabDiscard Request Bucket` drb
			   JOIN `tabDiscard Request` dr ON dr.name = drb.parent
			   WHERE COALESCE(dr.workflow_state, '') != 'Rejected' AND COALESCE(drb.discarded, 0) = 0
			     AND COALESCE(drb.bucket_id, '') != ''"""
		)
	)
	everything = frappe.db.sql(
		"""SELECT si.bucket_id, si.stem_length, s.name AS shelf, s.farm,
		          SUM(COALESCE(si.stem_qty, 0)) AS qty,
		          DATEDIFF(CURDATE(), MIN(COALESCE(si.harvest_date, si.date_added))) AS age
		   FROM `tabShelf Item` si JOIN `tabShelf` s ON s.name = si.parent
		   WHERE si.variety = %s GROUP BY si.bucket_id, si.stem_length, s.name, s.farm
		   HAVING qty > 0""",
		variety,
		as_dict=True,
	)
	# another location's buckets (Karen's for a Ravine order) never belong to this order's stock
	everything = [r for r in everything if r.farm in location_farms]

	def key(r):
		return (r.bucket_id, r.stem_length or "", r.shelf)

	gone = {n: [] for n in range(1, 17)}
	for r in everything:
		row = {"bucket": r.bucket_id, "length": r.stem_length, "farm": r.farm, "stems": flt(r.qty)}
		if r.farm not in active:
			gone[2].append(dict(row, note="remote farm, not ticked" if r.farm else ""))
		elif key(r) not in tr.get("st_shelf", {}):
			if r.bucket_id in held_buckets:
				gone[5].append(row)
			elif (r.age or 0) >= discard_age:
				gone[6].append(dict(row, note="%s days old" % r.age))
			else:
				gone[5].append(dict(row, note="not offered by the shelf read"))
	# the passes read every variety of the order; this line's own stems only
	st_shelf, st_age, st_cool, st_cut = (
		{k: v for k, v in tr.get(name, {}).items() if v["item"] == variety}
		for name in ("st_shelf", "st_age", "st_cool", "st_cutlist")
	)
	st_cut = st_cut or st_cool

	def lost(a, b, rule, note):
		for k, v in a.items():
			if k not in b:
				gone[rule].append(
					{"bucket": k[0], "length": k[1], "farm": v["farm"], "stems": v["qty"], "note": note(v)}
				)

	lost(
		st_shelf, st_age, 7, lambda v: "%s days old, limit %s" % (v["age"], tr["farm_max_age"].get(v["farm"]))
	)
	lost(st_age, st_cool, 8, lambda v: "%s h cooled" % v["hours_cooled"])
	lost(st_cool, st_cut, 9, lambda v: "page cut stage filter")

	removed_alloc = removed_orphan = removed_pending = removed_remote = 0.0
	free_rows = []
	remnant = 0.0
	conversion = flt(item.get("conversion_factor")) or 1
	for k, v in tr["line_rows"].items():
		base = st_cut.get(k) or st_shelf.get(k)
		if not base:
			continue
		row = {"bucket": k[0], "length": k[1], "farm": base["farm"], "stems": base["qty"]}
		if v["rule"] == "spec_cut":
			gone[9].append(
				dict(row, note="cut stage %s, line wants %s" % (v.get("cut"), item.get("spec_cut_stage")))
			)
		elif v["rule"] == "length":
			gone[10].append(dict(row, note="shorter than %s" % item["required_length"]))
		else:
			qty = base["qty"]
			orphan = base["orphan_removed"]
			alloc = max(0.0, qty - base["available"] - orphan)
			if alloc:
				gone[11].append(dict(row, stems=alloc, note="of %g on the bucket" % qty))
			if orphan:
				gone[12].append(dict(row, stems=orphan, note="pick row with no allocation"))
			if v["pending"]:
				gone[13].append(dict(row, stems=v["pending"], note="waiting confirmation"))
			if v["remote"]:
				gone[15].append(dict(row, stems=v["remote"], note="another order holds this remote bucket"))
			removed_alloc += alloc
			removed_orphan += orphan
			removed_pending += v["pending"]
			removed_remote += v["remote"]
			if v["final"] > 0:
				free_rows.append(
					dict(
						row,
						stems=v["final"],
						note=v["status"] + (", remnant" if v["final"] < conversion else ""),
					)
				)
				if v["final"] < conversion:
					remnant += v["final"]
	_add_holding_orders(gone[11], sales_order_item, variety)
	farm_config = _get_production_config()["farm_config"]
	max_age_of = {
		f: flt(farm_config.get(f, {}).get("max_allocation_age", discard_age)) for f in sorted(location_farms)
	}
	age_gap = _age_gap(everything, held_buckets, max_age_of, discard_age)
	steps = []
	cur = sum(flt(r.qty) for r in everything)
	start = cur
	for n in range(1, 16):
		if n in (3, 4, 14):
			rows, amount = [], 0.0
		else:
			rows = gone[n]
			amount = sum(r["stems"] for r in rows)
		steps.append(_funnel_step(n, cur, amount, rows))
		cur -= amount
	steps.append(
		dict(
			_funnel_step(16, cur, 0.0, []), note="%s stems sit in remnant buckets (under one bunch)" % remnant
		)
	)
	final = sum(r["stems"] for r in free_rows)
	steps.append(
		dict(_funnel_step(17, cur, cur - final, []), buckets=sorted(free_rows, key=lambda r: -r["stems"]))
	)
	steps[-1]["after"] = final
	steps[-1]["removed"] = cur - final
	steps.append(_funnel_step(18, final, 0.0, []))
	return {
		"start": start,
		"final": final,
		"page_total": flt(item["total_available_qty"]),
		"matches_page": abs(final - flt(item["total_available_qty"])) < 1e-6,
		"exact": sum(r["stems"] for r in free_rows if r["note"].startswith("exact")),
		"downgrade": sum(r["stems"] for r in free_rows if r["note"].startswith("downgrade")),
		"steps": steps,
		"line": {
			"variety": variety,
			"length": item["required_length"],
			"cut_stage": item.get("spec_cut_stage"),
			"to_allocate": flt(item.get("pending_stock_qty")),
		},
		"age_gap": age_gap,
		"scope": {
			"location": location,
			"farms": sorted(active),
			"discard_age": discard_age,
			"farm_max_age": tr.get("farm_max_age"),
		},
	}


def _attach_downgrade_conflicts(items, sales_order):
	"""For each length a line could be downgraded from: the other orders delivering the same day that ordered
	that variety at that length and still need stems, and what is on the shelf for them -- so the page can say
	whose order a downgrade would short. item["downgrade_conflicts"] = {length: {available, needed, orders}}."""
	if frappe.flags.sa2_planning:
		return
	wanted = {}
	for item in items:
		for b in item.get("batches") or []:
			if b.get("length_status") == "downgrade" and b.get("stem_length"):
				wanted.setdefault((item["item_code"], b["stem_length"]), []).append(item)
	if not wanted:
		return
	day = frappe.db.get_value("Sales Order", sales_order, "delivery_date")
	rows = frappe.db.sql(
		"""SELECT soi.name, soi.parent, soi.item_code, soi.custom_length, soi.custom_line,
			soi.stock_qty, so.customer, so.custom_order_name,
			(SELECT COALESCE(SUM(ba.quantity_allocated), 0) FROM `tabBucket Allocations` ba
			 WHERE ba.sales_order_item = soi.name AND ba.cancelled = 0) AS allocated
		   FROM `tabSales Order Item` soi
		   INNER JOIN `tabSales Order` so ON so.name = soi.parent
		   WHERE so.docstatus = 1 AND so.status NOT IN ('Completed', 'Closed', 'Cancelled')
		     AND so.delivery_date = %(day)s AND so.name != %(so)s
		     AND soi.item_code IN %(varieties)s AND soi.custom_length IN %(lengths)s""",
		{
			"day": day,
			"so": sales_order,
			"varieties": tuple({k[0] for k in wanted}),
			"lengths": tuple({k[1] for k in wanted}),
		},
		as_dict=True,
	)
	need = {}
	for r in rows:
		left = flt(r.stock_qty) - flt(r.allocated)
		if left > 0 and (r.item_code, r.custom_length) in wanted:
			need.setdefault((r.item_code, r.custom_length), []).append(
				{
					"sales_order": r.parent,
					"customer": r.customer,
					"order_name": r.custom_order_name or "",
					"spec": r.custom_line or "",
					"stems": left,
				}
			)
	for (variety, length), lines in wanted.items():
		orders = sorted(need.get((variety, length), []), key=lambda o: -o["stems"])
		for item in lines:
			available = sum(
				flt(b.get("available_qty"))
				for b in item["batches"]
				if b.get("length_status") == "downgrade" and b.get("stem_length") == length
			)
			item.setdefault("downgrade_conflicts", {})[length] = {
				"available": available,
				"needed": sum(o["stems"] for o in orders),
				"orders": orders,
			}


# ============================================================
# BUCKET VISIBILITY DIAGNOSTICS
# "No compatible buckets found" is a dead end for the user — buckets can be
# physically on a coldstore shelf and still be invisible to allocation for any
# of: pending discard, in transit, too old (discard age or the farm's own
# max-allocation-age), too short to downgrade, a cut-stage filter, or sitting on
# a farm the current location isn't showing. This endpoint runs the SAME
# eligibility rules as get_sales_order_items_with_buckets but keeps every
# bucket instead of silently dropping the ineligible ones, tagging each with
# why it's (or isn't) showing.
# ============================================================
@frappe.whitelist()
def get_bucket_visibility_diagnostics(
	sales_order_item: str | None,
	location: str | None = None,
	selected_farms: str | list | dict | None = None,
	filter_cut_stage: str | list | dict | None = None,
	bypass_cut_stage: str | int | float | None = None,
):
	if not sales_order_item:
		frappe.throw(_("Sales Order Item is required"))

	bypass_cut_stage = cint(bypass_cut_stage)

	if isinstance(selected_farms, str):
		selected_farms = json.loads(selected_farms) if selected_farms else []
	selected_farms = selected_farms or []

	cut_stage_list = []
	if filter_cut_stage:
		if isinstance(filter_cut_stage, str):
			cut_stage_list = [s.strip() for s in filter_cut_stage.split(",") if s.strip()]
		elif isinstance(filter_cut_stage, list):
			cut_stage_list = filter_cut_stage

	soi = frappe.db.get_value(
		"Sales Order Item",
		sales_order_item,
		["item_code", "custom_length", "custom_line", "custom_cut_stage", "parent", "conversion_factor"],
		as_dict=True,
	)
	if not soi:
		frappe.throw(_("Sales Order Item not found: {0}").format(sales_order_item))
	sales_order = soi.parent
	per_bunch = flt(soi.conversion_factor) or 1

	item_code = soi.item_code
	required_length = soi.custom_length
	req_cm = _parse_cm(required_length)

	# Driven by what THIS line itself carries in custom_cut_stage -- not a
	# fresh spec re-lookup, and not a rose-type rule -- matching
	# get_sales_order_items_with_buckets. No filter at all when it's blank
	# (e.g. most Spray Roses lines, which have no cut-stage concept on the
	# packhouse side even when the spec happens to carry one).
	spec_cut_stage = (soi.custom_cut_stage or None) if _cut_stage_applies(item_code) else None
	if spec_cut_stage and not bypass_cut_stage:
		cut_stage_list = [spec_cut_stage]
	if bypass_cut_stage:
		cut_stage_list = []

	config = _config_for(location)
	discard_age = variety_discard_ages([item_code], config["discard_age"])[item_code]
	amber_time = config["amber_time"]
	farm_config = config["farm_config"]
	farms_by_location = config["farms_by_location"]

	# Every farm belonging to this location (sales-shelf AND remote) — the full
	# universe a bucket could plausibly be on and still be "for this order".
	location_farms = farms_by_location.get(location, []) if location else []
	if selected_farms:
		active_farms = [f for f in selected_farms if f in location_farms]
	else:
		active_farms = [f for f in location_farms if farm_config.get(f, {}).get("sales_shelf")]
	if not active_farms:
		active_farms = location_farms

	if not location_farms:
		# No location context to scope the scan to — fall back to whatever farms
		# have ever held this variety, so the diagnostic still says something.
		location_farms = [
			r["farm"]
			# One SQL statement split across lines on purpose, not a missing comma.
			for r in frappe.db.sql(
				# nosemgrep: string-concat-in-list
				"SELECT DISTINCT s.farm AS farm FROM `tabShelf` s "
				"INNER JOIN `tabShelf Item` si ON si.parent = s.name WHERE si.variety = %s",
				[item_code],
				as_dict=True,
			)
		]

	if not location_farms:
		return {
			"success": True,
			"item_code": item_code,
			"required_length": required_length,
			"spec_cut_stage": spec_cut_stage,
			"total_buckets": 0,
			"off_shelf_buckets": 0,
			"reasons": [],
		}

	farm_ph = ", ".join(["%s"] * len(location_farms))

	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	rows = frappe.db.sql(
		f"""
        SELECT
            si.bucket_id,
            si.stem_length,
            COALESCE(si.stem_qty, 0) AS stems,
            s.farm AS shelf_farm,
            s.name AS shelf_location,
            DATEDIFF(CURDATE(), COALESCE(si.harvest_date, si.date_added)) AS age_days,
            TIMESTAMPDIFF(HOUR, si.date_added, %s) AS hours_since_shelved,
            si.date_added AS date_added,
            COALESCE(si.cut_stage, '') AS cut_stage,
            COALESCE(ba_out.qty, 0) AS allocated_qty,
            COALESCE(bas.in_transit, 0) AS in_transit,
            (
                SELECT dr.name FROM `tabDiscard Request Bucket` drb
                INNER JOIN `tabDiscard Request` dr ON dr.name = drb.parent
                WHERE drb.bucket_id = si.bucket_id
                  AND COALESCE(dr.workflow_state, '') != 'Rejected'
                  AND COALESCE(drb.discarded, 0) = 0
                ORDER BY dr.creation DESC LIMIT 1
            ) AS discard_request
        FROM (
            -- One row per (bucket, variety, length, shelf). Shelving can write the
            -- same bucket's stems as several rows (one per receiving row), and a
            -- per-row LEFT JOIN to Bucket Allocation Status would subtract the
            -- whole allocation from EACH row -- which is how the page showed
            -- -40 / -30 for a 70-stem bucket fully allocated.
            SELECT bucket_id, variety, stem_length, parent,
                   SUM(COALESCE(stem_qty, 0)) AS stem_qty,
                   MIN(date_added) AS date_added,
                   MIN(harvest_date) AS harvest_date,
                   MIN(warehouse) AS warehouse,
                   MIN(cut_stage) AS cut_stage
            FROM `tabShelf Item`
            GROUP BY bucket_id, variety, stem_length, parent
        ) si
        INNER JOIN `tabShelf` s ON s.name = si.parent
        LEFT JOIN `tabBucket Allocation Status` bas
            ON bas.bucket_id = si.bucket_id AND bas.item_code = si.variety
            AND COALESCE(bas.stem_length, '') = COALESCE(si.stem_length, '')
        -- allocated as the bucket list counts it: outstanding rows that still hold stems (LIVE_HOLD_SQL)
        LEFT JOIN (
            SELECT ba.parent, SUM(ba.quantity_allocated) AS qty
            FROM `tabBucket Allocations` ba
            JOIN `tabBucket Allocation Status` bas2 ON bas2.name = ba.parent
            WHERE ba.parenttype = 'Bucket Allocation Status' AND ba.cancelled = 0 AND IFNULL(ba.issued, 0) = 0
              AND bas2.item_code = %s
              AND {LIVE_HOLD_SQL}
            GROUP BY ba.parent
        ) ba_out ON ba_out.parent = bas.name
        WHERE si.variety = %s
          AND s.farm IN ({farm_ph})
          AND COALESCE(si.stem_qty, 0) > 0
    """,
		[now_datetime(), item_code, item_code] + location_farms,
		as_dict=True,
	)

	# Priority order: the most actionable / most likely cause wins when a bucket
	# has more than one issue, so the summary doesn't double-count buckets.
	REASON_META = [
		("pending_discard", "Pending discard request"),
		("remote_farm", "On a farm not currently selected"),
		("cooling", "Still cooling since it was received"),
		("past_discard_age", "Past the discard-age threshold"),
		("past_max_age", "Past this farm's allocation-age limit"),
		("too_short", "Shorter than the order needs"),
		("wrong_cut_stage", "Doesn't match the active cut-stage filter"),
		("transfer_held", "Going to another order's sales farm"),
		("old_harvest", "Held by an order from its last harvest"),
		("waiting_release", "Allocated to another order, waiting release"),
		("fully_allocated", "Already fully allocated"),
		("remnant", "Less than a bunch free"),
		("eligible", "Available to allocate"),
	]
	buckets_by_reason = {code: [] for code, _l in REASON_META}

	# the bucket list's own rules: stems other orders hold waiting release are not free here, and a remote farm's
	# bucket another order holds goes to that order's sales farm whole, its free stems with it
	ids = {b["bucket_id"] for b in rows}
	pending = pending_holds(ids)
	owners = remote_bucket_owners(
		{b["bucket_id"] for b in rows if not farm_config.get(b["shelf_farm"], {}).get("sales_shelf")}
	)
	from upande_packhouse.bucket_reuse import stale_allocations

	old_harvest = defaultdict(lambda: {"qty": 0.0, "orders": set()})
	for r in stale_allocations(bucket_ids=ids, item_code=item_code):
		k = (r.bucket_id, r.length)
		old_harvest[k]["qty"] += flt(r.qty)
		old_harvest[k]["orders"].add(r.sales_order or "?")
	names = dict(
		frappe.db.sql(
			"SELECT name, IFNULL(custom_order_name, name) FROM `tabSales Order` WHERE name IN %(s)s",
			{
				"s": tuple(
					{so for v in pending.values() for so, _q in v}
					| {so for v in owners.values() for so in v}
					| {so for v in old_harvest.values() for so in v["orders"]}
				)
				or ("",)
			},
		)
	)

	def _orders(sos):
		return ", ".join(sorted(names.get(so, so) for so in sos))

	_attach_hours_cooled(rows)
	for b in rows:
		b_cm = _parse_cm(b["stem_length"])
		is_sales_shelf = farm_config.get(b["shelf_farm"], {}).get("sales_shelf", 0)
		farm_max_age = farm_config.get(b["shelf_farm"], {}).get(
			"max_allocation_age", _get_production_config()["discard_age"]
		)
		available_qty = max(0, (b["stems"] or 0) - (b["allocated_qty"] or 0))
		waiting = [
			(so, q)
			for so, q in pending.get((b["bucket_id"], item_code, b["stem_length"] or ""), [])
			if so != sales_order
		]
		free_here = max(0.0, available_qty - sum(q for _so, q in waiting))
		taking_whole = (owners.get(b["bucket_id"]) or set()) - {sales_order} if not is_sales_shelf else set()
		stale = old_harvest.get((b["bucket_id"], b["stem_length"] or ""))
		age_days = b["age_days"] or 0

		reason = None
		detail = None
		if b["discard_request"]:
			reason = "pending_discard"
			detail = _("On discard request {0} — not available until it's resolved").format(
				b["discard_request"]
			)
		elif not is_sales_shelf and b["shelf_farm"] not in active_farms:
			reason = "remote_farm"
			detail = _("On {0}, which isn't one of the farms currently selected").format(
				b["shelf_farm"] or "?"
			)
		elif farm_config.get(b["shelf_farm"], {}).get("cooling_hours", 0) and (
			b["hours_cooled"] or 0
		) < farm_config.get(b["shelf_farm"], {}).get("cooling_hours", 0):
			reason = "cooling"
			cooling_hours = farm_config.get(b["shelf_farm"], {}).get("cooling_hours", 0)
			hours_left = cooling_hours - (b["hours_cooled"] or 0)
			detail = _("Received {0}h ago — {1} requires {2}h cooling, {3}h left").format(
				b["hours_cooled"] or 0, b["shelf_farm"] or "this farm", cooling_hours, hours_left
			)
		elif age_days >= discard_age:
			reason = "past_discard_age"
			detail = _("{0} days old — past the {1}-day discard-age limit").format(age_days, discard_age)
		elif age_days > farm_max_age:
			reason = "past_max_age"
			detail = _("{0} days old — past {1}'s {2}-day allocation-age limit").format(
				age_days, b["shelf_farm"] or "this farm", farm_max_age
			)
		elif b_cm <= 0 or b_cm < req_cm:
			reason = "too_short"
			detail = _("{0} stem — the order needs {1}").format(
				b["stem_length"] or "?", required_length or "?"
			)
		elif cut_stage_list and not any(_cut_stage_fits(b["cut_stage"], s) for s in cut_stage_list):
			reason = "wrong_cut_stage"
			if spec_cut_stage:
				detail = _("Cut stage {0} — the order spec requires {1}").format(
					b["cut_stage"] or "-", spec_cut_stage
				)
			else:
				detail = _("Cut stage {0} isn't in the active cut-stage filter").format(b["cut_stage"] or "-")
		elif taking_whole and available_qty > 0:
			reason = "transfer_held"
			detail = _(
				"{0} takes the whole bucket from {1} to its sales farm; its {2} free stems go with it"
			).format(_orders(taking_whole), b["shelf_farm"] or "?", int(available_qty))
			available_qty = 0
		elif stale and available_qty <= 0:
			reason = "old_harvest"
			detail = _("{0} stems held by {1} from before the bucket was harvested again").format(
				int(stale["qty"]), _orders(stale["orders"])
			)
		elif waiting and free_here <= 0:
			reason = "waiting_release"
			detail = _("{0} stems allocated to {1}, waiting release").format(
				int(sum(q for _so, q in waiting)), _orders({so for so, _q in waiting})
			)
			available_qty = 0
		elif available_qty <= 0:
			reason = "fully_allocated"
			detail = _("All {0} stems on this bucket are already allocated").format(b["stems"] or 0)
		elif free_here < per_bunch - 1e-9:
			reason = "remnant"
			available_qty = free_here
			detail = _("{0} stems free, less than one bunch of {1}").format(int(free_here), int(per_bunch))
		else:
			reason = "eligible"
			available_qty = free_here
			detail = _("Available to allocate")

		buckets_by_reason[reason].append(
			{
				"bucket_id": b["bucket_id"],
				"stem_length": b["stem_length"],
				"stems": b["stems"],
				"available_qty": max(0, available_qty),
				"farm": b["shelf_farm"],
				"shelf": b["shelf_location"],
				"age_days": b["age_days"],
				"hours_since_shelved": b["hours_since_shelved"],
				"hours_cooled": b.get("hours_cooled"),
				"cut_stage": b["cut_stage"],
				"discard_request": b["discard_request"],
				"detail": detail,
			}
		)

	reasons = []
	for code, label in REASON_META:
		bucket_list = buckets_by_reason[code]
		if not bucket_list:
			continue
		reasons.append(
			{
				"code": code,
				"label": label,
				"count": len(bucket_list),
				"stems": sum(x["stems"] or 0 for x in bucket_list),
				"buckets": bucket_list,
			}
		)
	off = _off_shelf_reasons(item_code, location_farms, discard_age)
	reasons += off

	return {
		"success": True,
		"item_code": item_code,
		"required_length": required_length,
		"spec_cut_stage": spec_cut_stage,
		"total_buckets": len(rows),
		"off_shelf_buckets": sum(r["count"] for r in off),
		"off_shelf_days": discard_age,
		"reasons": reasons,
	}


# Where a bucket that left its shelf went, by the reason its Shelving Log was closed with
OFF_SHELF_META = [
	("offline_issued", "Issued offline", ("Offline Issuing",)),
	("issued", "Issued to an order", ("Issued to Sales Order",)),
	("shelf_cleared", "Cleared off the shelf", ("Shelf Cleared",)),
	("stale_released", "Released as a stale allocation", ("Stale Allocation",)),
	("on_transfer", "Taken off for a transfer", ("Transferred (Trolley/Truck)",)),
	("off_shelf", "Taken off the shelf", None),
]


def _off_shelf_reasons(item_code, farms, days):
	"""The variety's buckets at `farms` harvested in the last `days` days that were on a shelf and are not on one
	now (nor harvested again since): one group per way they left (OFF_SHELF_META), each bucket with the shelf it
	left, when, who took it off and why (offline issuing), or the order it was issued to."""
	if not farms:
		return []
	logs = frappe.db.sql(
		"""SELECT l.name, l.bucket_id, l.shelf, l.farm, l.stem_length, l.stem_qty, l.reason, l.removed_on,
		          l.cut_stage, DATEDIFF(CURDATE(), COALESCE(l.harvest_date, DATE(l.shelved_on))) AS age_days
		   FROM `tabShelving Log` l
		   WHERE l.variety = %(item)s AND l.farm IN %(farms)s AND l.removed_on IS NOT NULL
		     AND COALESCE(l.harvest_date, DATE(l.shelved_on)) >= CURDATE() - INTERVAL %(days)s DAY
		     AND l.reason NOT IN ('Shelved', 'Transferred (Shelf-to-Shelf)')
		     AND NOT EXISTS (SELECT 1 FROM `tabShelf Item` si WHERE si.bucket_id = l.bucket_id
		                     AND si.variety = l.variety AND si.parent NOT LIKE %(released)s)
		     AND NOT EXISTS (SELECT 1 FROM `tabStock Entry` se WHERE se.custom_bucket_id = l.bucket_id
		                     AND se.stock_entry_type = 'Harvesting' AND se.docstatus < 2
		                     AND se.creation > l.removed_on)
		   ORDER BY l.removed_on""",
		{"item": item_code, "farms": tuple(farms), "days": cint(days), "released": "%~released"},
		as_dict=True,
	)
	latest = {}
	for r in logs:  # a bucket's last time off a shelf
		latest[r.bucket_id] = r
	if not latest:
		return []
	names = [r.name for r in latest.values()]
	why = {
		c.reference_name: (c.content or "").replace("Removed from shelf offline:", "").strip()
		for c in frappe.get_all(
			"Comment",
			filters={"reference_doctype": "Shelving Log", "reference_name": ("in", names)},
			fields=["reference_name", "content"],
		)
	}
	by = dict(
		frappe.db.sql(
			"""SELECT c.reference_name, IFNULL(u.full_name, c.owner) FROM `tabComment` c
			   LEFT JOIN `tabUser` u ON u.name = c.owner
			   WHERE c.reference_doctype = 'Shelving Log' AND c.reference_name IN %s""",
			(tuple(names),),
		)
	)
	issued = {}
	for p in frappe.db.sql(
		"""SELECT p.bucket, p.issued_at, p.issued_by, IFNULL(p.issued_offline, 0) AS offline, o.name AS opl,
		          COALESCE(NULLIF(so.custom_order_name, ''), so.name) AS order_name
		   FROM `tabPick List Item` p
		   JOIN `tabOrder Pick List` o ON o.name = p.parent
		   LEFT JOIN `tabSales Order` so ON so.name = o.sales_order
		   WHERE p.bucket IN %s AND p.item_code = %s AND (p.issued = 1 OR p.issued_offline = 1)
		   ORDER BY p.issued_at""",
		(tuple(latest), item_code),
		as_dict=True,
	):
		issued[p.bucket] = p
	groups = {code: [] for code, _l, _r in OFF_SHELF_META}
	for b, r in latest.items():
		code = next((c for c, _l, rs in OFF_SHELF_META if rs and r.reason in rs), "off_shelf")
		when = frappe.utils.format_datetime(r.removed_on, "d MMM HH:mm")
		p = issued.get(b)
		to = " · issued to {0} ({1})".format(p.order_name or "-", p.opl) if p else ""
		if code == "offline_issued":
			detail = "Off {0} {1}{2}{3}{4}".format(
				r.shelf or "",
				when,
				" by " + by[r.name] if by.get(r.name) else "",
				": " + why[r.name] if why.get(r.name) else "",
				to,
			)
		elif code == "issued":
			detail = "Issued {0}{1}{2}".format(when, " by " + p.issued_by if p and p.issued_by else "", to)
		else:
			detail = "Off {0} {1} ({2}){3}".format(r.shelf or "", when, r.reason, to)
		groups[code].append(
			{
				"bucket_id": b,
				"stem_length": r.stem_length,
				"stems": flt(r.stem_qty),
				"available_qty": 0,
				"farm": r.farm,
				"shelf": r.shelf,
				"age_days": r.age_days,
				"cut_stage": r.cut_stage,
				"detail": detail,
			}
		)
	return [
		{
			"code": code,
			"label": label,
			"count": len(groups[code]),
			"stems": sum(x["stems"] for x in groups[code]),
			"buckets": groups[code],
			"off_shelf": True,
		}
		for code, label, _r in OFF_SHELF_META
		if groups[code]
	]


def _parse_cm(length_str):
	"""Parse stem length string like '60cm' -> 60. Returns 0 on failure."""
	if not length_str:
		return 0
	try:
		return int(str(length_str).lower().replace("cm", "").strip())
	except:
		return 0


def _attach_incoming_stems(items, location, active_farms):
	"""Attach incoming (received but not yet shelved) stem counts to each item."""
	item_length_map = {}
	for item in items:
		if item.get("required_length") and item.get("item_code"):
			key = (item["item_code"], item["required_length"])
			item_length_map.setdefault(key, []).append(item)

	if not item_length_map:
		for item in items:
			item["incoming_exact_stems"] = 0
		return

	item_codes_for_incoming = list({k[0] for k in item_length_map})
	lengths_for_incoming = list({k[1] for k in item_length_map})

	ic_placeholders = ", ".join(["%s"] * len(item_codes_for_incoming))
	ln_placeholders = ", ".join(["%s"] * len(lengths_for_incoming))
	farm_ph = ", ".join(["%s"] * len(active_farms))

	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	unshelved = frappe.db.sql(
		f"""
        SELECT
            se.custom_bucket_id AS bucket_id,
            sei.item_code,
            se.custom_stem_length AS stem_length,
            sei.qty,
            se.farm,
            sei.t_warehouse AS cold_room,
            sei.s_warehouse AS greenhouse,
            TIMESTAMP(se.posting_date, se.posting_time) AS received_on
        FROM `tabStock Entry` se
        INNER JOIN `tabStock Entry Detail` sei ON se.name = sei.parent
        WHERE se.stock_entry_type IN ('Receiving', 'Late Receipt')
          AND se.docstatus = 1
          AND se.farm IN ({farm_ph})
          AND se.posting_date >= DATE_SUB(CURDATE(), INTERVAL 5 DAY)
          AND sei.item_code IN ({ic_placeholders})
          AND se.custom_stem_length IN ({ln_placeholders})
          AND se.custom_bucket_id IS NOT NULL
          AND se.custom_bucket_id != ''
          -- Unshelved means the bucket has NEITHER a live shelf row NOR any
          -- record of having been shelved. Both halves earn their place: the
          -- Shelf Item alone would re-count a bucket that was shelved and then
          -- issued (issuing removes/empties that row), while the Shelving Log
          -- alone would miss a bucket sitting on a shelf whose log write failed
          -- -- that write is best-effort. The log test is the same one
          -- api/stem_movement.py uses for its received-vs-shelved figures.
          AND NOT EXISTS (
              SELECT 1 FROM `tabShelf Item` si
              WHERE si.bucket_id = se.custom_bucket_id
          )
          AND NOT EXISTS (
              SELECT 1 FROM `tabShelving Log` sl
              WHERE sl.bucket_id = se.custom_bucket_id
                AND sl.shelved_on >= se.posting_date
          )
    """,
		active_farms + item_codes_for_incoming + lengths_for_incoming,
		as_dict=True,
	)

	incoming_map, incoming_detail = {}, {}
	if unshelved:
		bucket_ids = list({r["bucket_id"] for r in unshelved})
		bid_placeholders = ", ".join(["%s"] * len(bucket_ids))

		# Incoming stock is only worth advertising if nobody has claimed it yet.
		# This used to look for `custom_issued_to` on a HARVESTING entry, but
		# allocation stamps that field on the sale transfer it posts
		# (stock_movement.move_allocation_to_sold), not on the harvest -- so the
		# check almost never matched and already-allocated buckets kept being
		# counted as available incoming stems. Ask the allocation records
		# directly instead, and take the stamp from any entry type.
		# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
		issued_rows = frappe.db.sql(
			f"""
            SELECT DISTINCT se.custom_bucket_id
            FROM `tabStock Entry` se
            WHERE se.docstatus = 1
              AND se.custom_bucket_id IN ({bid_placeholders})
              AND COALESCE(se.custom_issued_to, '') != ''
            UNION
            SELECT DISTINCT bas.bucket_id
            FROM `tabBucket Allocation Status` bas
            WHERE bas.bucket_id IN ({bid_placeholders})
              AND COALESCE(bas.allocated_quantity, 0) > 0
        """,
			bucket_ids + bucket_ids,
		)

		issued_set = {r[0] for r in issued_rows}
		# where each bucket was harvested: its Harvesting entry's farm and day
		harvested = {}
		# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
		for bid, farm, day in frappe.db.sql(
			f"""SELECT se.custom_bucket_id, se.farm, se.posting_date FROM `tabStock Entry` se
			WHERE se.docstatus = 1 AND se.stock_entry_type = 'Harvesting'
			  AND se.custom_bucket_id IN ({bid_placeholders})
			ORDER BY se.posting_date DESC""",
			bucket_ids,
		):
			harvested.setdefault(bid, (farm, day))

		seen = set()
		for r in unshelved:
			if r["bucket_id"] not in issued_set and (r["bucket_id"], r["item_code"]) not in seen:
				seen.add((r["bucket_id"], r["item_code"]))
				key = (r["item_code"], r["stem_length"])
				incoming_map[key] = incoming_map.get(key, 0) + (r["qty"] or 0)
				h_farm, h_day = harvested.get(r["bucket_id"], (None, None))
				incoming_detail.setdefault(key, []).append(
					{
						"bucket_id": r["bucket_id"],
						"stems": r["qty"] or 0,
						# the harvest's farm, else the farm that received it from its greenhouse
						"harvest_farm": h_farm or r["farm"] or "",
						"greenhouse": r["greenhouse"] or "",
						"harvest_date": h_day,
						"received_farm": r["farm"] or "",
						"cold_room": r["cold_room"] or "",
						"received_on": r["received_on"],
					}
				)

	for item in items:
		key = (item.get("item_code"), item.get("required_length"))
		item["incoming_exact_stems"] = incoming_map.get(key, 0)
		item["incoming_detail"] = sorted(incoming_detail.get(key, []), key=lambda x: str(x["received_on"]))


# ============================================================
# NEW: Get available headsize and color options for current SO
# ============================================================
@frappe.whitelist()
def get_available_filters(
	sales_order: str | None, location: str | None = None, selected_farms: str | list | dict | None = None
):
	"""
	Returns available headsize and color values for items in the sales order
	that have confirmed stems at the selected location.
	"""
	if not sales_order or not location:
		return {"headsizes": [], "colors": []}

	# Parse selected_farms
	if isinstance(selected_farms, str):
		selected_farms = json.loads(selected_farms)

	config = _config_for(location)
	farms_by_location = config["farms_by_location"]
	location_farms = farms_by_location.get(location, [])

	if not location_farms:
		return {"headsizes": [], "colors": []}

	# Get confirmed items for this location
	confirmed_by_item = _get_confirmed_stems_for_farms(sales_order, location_farms)[0]

	# Fetch SO items
	items = frappe.db.sql(
		"""
        SELECT DISTINCT soi.item_code
        FROM `tabSales Order Item` soi
        WHERE soi.parent = %s
    """,
		[sales_order],
		as_dict=True,
	)

	# Filter to only confirmed items
	all_confirmed = _get_all_confirmed_stems(sales_order)

	# Get item codes with confirmed stems or no confirmations exist
	confirmed_item_codes = []
	for item in items:
		# Check if this specific item has confirmed stems at this location
		# or if no confirmations exist at all
		has_local_confirmed = any(
			so_item
			for so_item in confirmed_by_item.keys()
			if frappe.db.get_value("Sales Order Item", so_item, "item_code") == item["item_code"]
		)

		if has_local_confirmed or not all_confirmed:
			confirmed_item_codes.append(item["item_code"])

	if not confirmed_item_codes:
		return {"headsizes": [], "colors": []}

	# Fetch unique headsize and color values
	ic_placeholders = ", ".join(["%s"] * len(confirmed_item_codes))

	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	metadata = frappe.db.sql(
		f"""
        SELECT DISTINCT
            custom_headsize_cm AS headsize,
            custom_color AS color
        FROM `tabItem`
        WHERE name IN ({ic_placeholders})
          AND (custom_headsize_cm IS NOT NULL OR custom_color IS NOT NULL)
    """,
		confirmed_item_codes,
		as_dict=True,
	)

	headsizes = sorted(list({str(row["headsize"]).strip() for row in metadata if row["headsize"]}))
	colors = sorted(list({str(row["color"]).strip() for row in metadata if row["color"]}))

	return {"headsizes": headsizes, "colors": colors}


def recompute_bas_quantities(bas, shelf_qty=None):
	"""Re-derive a Bucket Allocation Status' quantities from its own rows.

	`allocated_quantity` counts only OUTSTANDING allocations -- not cancelled,
	not yet issued. An issued row's stems have physically left the bucket, and
	the issue decrements `Shelf Item.stem_qty` at the same moment, so counting
	it here too would subtract it twice: every availability read is
	`stem_qty - allocated_quantity` (see the bucket query above, availability.py
	and get_substitute_varieties), and a 100-stem bucket with 20 issued would
	report 60 free instead of 80.

	`shelf_qty` re-syncs `total_quantity`, which is otherwise a snapshot taken
	when the row was created. Pass the live `Shelf Item.stem_qty` whenever the
	bucket's physical contents change, or `available_quantity` -- which the
	over-allocation guard reads -- drifts above what is actually on the shelf.
	"""
	if shelf_qty is not None:
		bas.total_quantity = flt(shelf_qty)

	outstanding = [r for r in bas.bucket_allocations if not r.cancelled and not r.issued]
	bas.allocated_quantity = sum(flt(r.quantity_allocated) for r in outstanding)
	# Floored at 0: a bucket whose stems left the shelf by another route (a reused
	# bucket re-harvested or re-graded clears its old Shelf Items) still has its
	# un-issued rows outstanding, and total - allocated then goes negative.
	bas.available_quantity = max(0, flt(bas.total_quantity) - bas.allocated_quantity)
	return outstanding


# ============================================================
# ALLOCATE STOCK
# UPDATED: Set in_transit = 1 for remote farm allocations
# ============================================================
# Teams allowed to be stamped onto an OPL's custom_team during allocation.
ALLOWED_ALLOCATION_TEAMS = {"Team A", "Team B", "Jamafa", "Eldama", "Bravo"}


@frappe.whitelist()
@guard(roles=ALLOCATORS)
def allocate_stock_with_buckets(
	sales_order: str | None,
	allocations: str | list | dict | None,
	location: str | None = None,
	teams: str | list | dict | None = None,
):
	if isinstance(allocations, str):
		allocations = json.loads(allocations)

	if isinstance(teams, str):
		teams = json.loads(teams)
	teams = teams or {}

	if not sales_order or not allocations:
		frappe.throw(_("Sales Order and allocations required"))

	if not location:
		frappe.throw(_("Location parameter is required"))

	# ── Team is mandatory PER LINE: every Sales Order Item being allocated must have a
	#    valid team. It is written to custom_team on that item's OPL (see impl). A line
	#    sent without one takes the team Allocation Planning confirmed it for. ──
	lines = {a["sales_order_item"] for a in allocations}
	planned = allocation_plan.planned_teams([s for s in lines if not teams.get(s)])
	for so_item in lines:
		t = teams.get(so_item) or planned.get(so_item)
		if not t:
			frappe.throw(
				_("Choose a packing team: {0} has no planned team.").format(
					frappe.db.get_value("Sales Order Item", so_item, "item_code") or so_item
				)
			)
		teams[so_item] = t
		if not frappe.db.exists("Packing Teams", t):
			frappe.throw(_("Invalid team: {0}").format(t))

	rules = _v2_rules(location)
	if not rules["partial_allocation"]:
		_check_whole_lines(sales_order, allocations)
	if rules["enforce_plan"]:
		_check_against_plan(allocations, teams)

	try:
		out = _allocate_stock_with_buckets_impl(sales_order, allocations, location, teams)
		close_pending(sales_order, location)
		return out
	except Exception:
		frappe.db.rollback()
		raise


def _drop_owned_remote(sales_order, allocations, sales_shelf_farm):
	"""(allocations, notes): `allocations` less the rows on a remote farm's bucket another order holds.
	Nothing left: the first such bucket's message."""
	if not sales_shelf_farm or not allocations:
		return allocations, []
	farm_of = dict(
		frappe.db.sql(
			"""SELECT si.bucket_id, s.farm FROM `tabShelf Item` si INNER JOIN `tabShelf` s ON s.name = si.parent
			WHERE si.bucket_id IN %(b)s""",
			{"b": tuple({a["bucket_id"] for a in allocations})},
		)
	)
	remote = {b for b, farm in farm_of.items() if farm and farm != sales_shelf_farm}
	owners = remote_bucket_owners(remote)
	owned = {b: sos - {sales_order} for b, sos in owners.items() if sos - {sales_order}}
	if not owned:
		return allocations, []
	notes = [
		_(
			"Bucket {0} at {1} is requested whole for {2}: it can be allocated again once it is shelved at {3}."
		).format(b, farm_of[b], ", ".join(sorted(sos)), sales_shelf_farm)
		for b, sos in sorted(owned.items())
	]
	kept = [a for a in allocations if a["bucket_id"] not in owned]
	if not kept:
		frappe.throw(notes[0])
	return kept, notes


def _attach_hours_cooled(buckets):
	"""Each bucket's `hours_cooled`: hours since it was received into a cold store (its shelving when it has
	no receipt)."""
	from upande_packhouse.api.v2.core.stock import hours_since_received

	shelved = {}
	for b in buckets:
		# the earliest shelving of the bucket's rows: its receipt came before that
		if b.get("date_added") and (
			b["bucket_id"] not in shelved or b["date_added"] < shelved[b["bucket_id"]]
		):
			shelved[b["bucket_id"]] = b["date_added"]
	memo = planning_memo("hours_cooled")
	if memo is None:
		got = hours_since_received(shelved)
	else:
		# a planning pass reads the same buckets for order after order: each bucket once
		ask = {k: v for k, v in shelved.items() if (k, str(v)) not in memo}
		if ask:
			fresh = hours_since_received(ask)
			for k, v in ask.items():
				memo[(k, str(v))] = fresh.get(k)
		got = {k: memo[(k, str(v))] for k, v in shelved.items() if memo.get((k, str(v))) is not None}
	for b in buckets:
		b["hours_cooled"] = got.get(b["bucket_id"], b.get("hours_since_shelved") or 0)


def remote_bucket_owners(bucket_ids):
	return _per_bucket_memo("remote_bucket_owners", _remote_bucket_owners_read, bucket_ids, lambda k: k)


def _remote_bucket_owners_read(bucket_ids):
	"""{bucket_id: {sales_order}} holding stems of each bucket's current harvest (since it was shelved):
	outstanding allocations (not cancelled, not issued) and allocations waiting release. A bucket on a remote farm is requested whole, so while it is
	there it belongs to the order holding it; the stems that order does not take arrive at the hub free."""
	bucket_ids = tuple({b for b in bucket_ids or () if b})
	if not bucket_ids:
		return {}
	out = defaultdict(set)
	for bucket, so in frappe.db.sql(
		"""SELECT DISTINCT bas.bucket_id, soi.parent
		FROM `tabBucket Allocations` ba
		JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent AND ba.parenttype = 'Bucket Allocation Status'
		JOIN `tabSales Order Item` soi ON soi.name = ba.sales_order_item
		JOIN (SELECT bucket_id, MIN(date_added) AS since FROM `tabShelf Item`
		      WHERE parenttype = 'Shelf' AND bucket_id IN %(b)s GROUP BY bucket_id) si ON si.bucket_id = bas.bucket_id
		WHERE bas.bucket_id IN %(b)s AND ba.cancelled = 0 AND IFNULL(ba.issued, 0) = 0 AND ba.creation >= si.since""",
		{"b": bucket_ids},
	):
		out[bucket].add(so)
	if frappe.db.table_exists("Pending Allocation Row"):
		for bucket, so in frappe.db.sql(
			"""SELECT DISTINCT r.bucket_id, p.sales_order
			FROM `tabPending Allocation Row` r
			JOIN `tabPending Allocation` p ON p.name = r.parent AND r.parenttype = 'Pending Allocation'
			JOIN (SELECT bucket_id, MIN(date_added) AS since FROM `tabShelf Item`
			      WHERE parenttype = 'Shelf' AND bucket_id IN %(b)s GROUP BY bucket_id) si ON si.bucket_id = r.bucket_id
			WHERE p.status = 'Pending' AND r.bucket_id IN %(b)s AND r.creation >= si.since""",
			{"b": bucket_ids},
		):
			out[bucket].add(so)
	return out


def pending_holds(bucket_ids):
	return _per_bucket_memo("pending_holds", _pending_holds_read, bucket_ids, lambda k: k[0])


def _pending_holds_read(bucket_ids):
	"""{(bucket, variety, length): [(sales_order, stems)]} that Pending Allocations (allocated, waiting to be
	confirmed) hold. Another order cannot take those stems."""
	if not bucket_ids or not frappe.db.table_exists("Pending Allocation Row"):
		return {}
	out = defaultdict(list)
	for r in frappe.db.sql(
		"""
		SELECT r.bucket_id, r.item_code, IFNULL(r.stem_length, '') AS stem_length, p.sales_order, SUM(r.qty) AS qty
		FROM `tabPending Allocation Row` r
		JOIN `tabPending Allocation` p ON p.name = r.parent AND r.parenttype = 'Pending Allocation'
		WHERE p.status = 'Pending' AND r.bucket_id IN %(b)s
		GROUP BY r.bucket_id, r.item_code, IFNULL(r.stem_length, ''), p.sales_order
		""",
		{"b": tuple(bucket_ids)},
		as_dict=True,
	):
		out[(r.bucket_id, r.item_code, r.stem_length)].append((r.sales_order, flt(r.qty)))
	return out


def close_pending(sales_order, location):
	"""Clear an order's Pending Allocation at a location once it is released: the allocation itself is the
	record from then on."""
	if not frappe.db.table_exists("Pending Allocation"):
		return
	for name in frappe.get_all(
		"Pending Allocation",
		filters={"sales_order": sales_order, "location": location, "status": "Pending"},
		pluck="name",
	):
		frappe.delete_doc("Pending Allocation", name, ignore_permissions=True, force=True)


def _v2_rules(location=None):
	"""Production Settings > Allocation Planning > Sales Allocation v2. Read by this page only; the original
	Sales Allocation page never looks at them. Allocation Planning is a guide on this page: what was confirmed
	is shown, and the planned team, length and sequence are used, but nothing is refused for not being
	planned."""
	ps = frappe.get_cached_doc("Production Settings")

	def flag(field, default):
		value = ps.get(field)
		return default if value is None else bool(cint(value))

	return {
		"partial_allocation": flag("allow_partial_allocation", True),
		"enforce_plan": False,
	}


def _stems_per_line(allocations):
	out = defaultdict(float)
	for a in allocations:
		out[a.get("sales_order_item")] += flt(a.get("qty"))
	return out


def _to_whole_bunches(so_doc, allocations):
	"""Every line is floored to whole bunches of its unit (stems already on its pick lists counted), the part
	bunch off its last (youngest) buckets, which keep those stems free on their shelves -- whether the part bunch
	came from a hand pick or from fitting to boxes. Returns (allocations, notes)."""
	lines = {i.name: i for i in so_doc.items}
	now = _stems_per_line(allocations)
	cut = {}
	for soi, qty in now.items():
		line = lines.get(soi)
		size = (flt(line.conversion_factor) if line else 0) or 1
		if size <= 1:
			continue
		placed = flt(_cumulative_allocated_stems(soi))
		whole = int((placed + qty) / size + 1e-9) * size - placed
		if qty - whole > 1e-6:
			cut[soi] = max(0.0, qty - whole)
	if not cut:
		return allocations, []
	notes = [
		_("{0}: {1} stems left on the shelf to keep whole bunches of {2}.").format(
			lines[soi].item_code,
			int(extra) if extra == int(extra) else extra,
			int(lines[soi].conversion_factor),
		)
		for soi, extra in cut.items()
	]
	out = []
	for a in reversed(allocations):
		soi = a.get("sales_order_item")
		extra = cut.get(soi, 0)
		if extra > 1e-6:
			take_off = min(extra, flt(a.get("qty")))
			cut[soi] = extra - take_off
			left = flt(a.get("qty")) - take_off
			if left <= 1e-6:
				continue
			a = {**a, "qty": left}
		out.append(a)
	out.reverse()
	return out, notes


def _check_whole_bunches(so_doc, allocations):
	"""A line is allocated in whole bunches of its unit. A bunch takes its stems from as many buckets as it
	needs (oldest first, FIFO), so it is the line's total that is checked, not each bucket's share. Stems
	already on the line's pick lists count: 4 stems that complete a part bunch placed earlier are whole."""
	lines = {i.name: i for i in so_doc.items}
	asked = defaultdict(float)
	for a in allocations:
		asked[a.get("sales_order_item")] += flt(a.get("qty"))
	for soi, qty in asked.items():
		line = lines.get(soi)
		size = (flt(line.conversion_factor) if line else 0) or 1
		if size <= 1:
			continue
		extra = qty - int(qty / size + 1e-9) * size
		if extra <= 1e-6 or size - extra <= 1e-6:
			continue
		total = qty + flt(_cumulative_allocated_stems(soi))
		over = total - int(total / size + 1e-9) * size
		if over > 1e-6 and size - over > 1e-6:
			frappe.throw(
				_(
					"{0}: {1} stems is not whole bunches of {2}; take {3} more from the next bucket or {4} fewer."
				).format(
					line.item_code if line else soi,
					int(qty) if qty == int(qty) else qty,
					int(size),
					int(size - over) if size - over == int(size - over) else size - over,
					int(over) if over == int(over) else over,
				),
				title=_("Whole bunches only"),
			)


def _check_whole_lines(sales_order, allocations):
	"""Allow Partial Allocation off: every line allocated now must end up fully allocated."""
	asked = {}
	for a in allocations:
		asked[a["sales_order_item"]] = asked.get(a["sales_order_item"], 0) + flt(a.get("qty"))
	confirmed = _get_all_confirmed_stems(sales_order)
	for soi, qty in asked.items():
		required = _required_stems_for_so_item(soi, confirmed_qty=confirmed.get(soi))
		have = _cumulative_allocated_stems(soi) + qty
		if have < required - 0.001:
			item = frappe.db.get_value("Sales Order Item", soi, "item_code")
			frappe.throw(
				_("Allocate all {0} stems of {1}: partial allocation is off ({2} so far).").format(
					int(required), item, int(have)
				),
				title=_("Partial allocation is off"),
			)


def _check_against_plan(allocations, teams):
	"""Enforce the Allocation Plan: only planned lines, no more than their confirmed stems, at the
	planned variety, length and team."""
	by_line = {}
	for a in allocations:
		by_line.setdefault(a["sales_order_item"], []).append(a)
	for soi, rows in by_line.items():
		item = frappe.db.get_value("Sales Order Item", soi, ["item_code", "parent"], as_dict=True) or {}
		label = "{0} ({1})".format(item.get("item_code") or soi, item.get("parent") or "")
		confs = allocation_plan.live_confirmations(soi=soi)
		if not confs:
			frappe.throw(
				_("{0} is not in the allocation plan. Plan it first.").format(label), title=_("Not planned")
			)
		left = sum(max(0.0, flt(c.stems) - flt(c.fulfilled_stems)) for c in confs)
		asked = sum(flt(a.get("qty")) for a in rows)
		if asked > left + 0.001:
			frappe.throw(
				_("{0}: {1} stems asked, the plan confirms {2} still to allocate.").format(
					label, int(asked), int(left)
				),
				title=_("More than planned"),
			)
		planned_team = allocation_plan.planned_teams([soi]).get(soi)
		if planned_team and teams.get(soi) and teams.get(soi) != planned_team:
			frappe.throw(
				_("{0} is planned for {1}, not {2}.").format(label, planned_team, teams.get(soi)),
				title=_("Different team"),
			)
		allowed = {(c.variety, c.length or "") for c in confs}
		for a in rows:
			if (a.get("item_code"), a.get("stem_length") or "") not in allowed and not any(
				v == a.get("item_code") and not ln for v, ln in allowed
			):
				frappe.throw(
					_("{0}: the plan confirms {1}, not {2} {3}.").format(
						label,
						", ".join(sorted("{0} {1}".format(v, ln).strip() for v, ln in allowed)),
						a.get("item_code"),
						a.get("stem_length") or "",
					),
					title=_("Not the planned variety or length"),
				)


def _line_capacity(so_item):
	"""Stems a Sales Order line's boxes hold: Number of Boxes x stems per box -- the
	same rule the pick-list builders enforce (create_mixed_box_picklist "Overpacked")."""
	per_box = (
		so_item.get("custom_packrate_mixed_box")
		if so_item.get("custom_mixed_box") == 1 or so_item.get("custom_mixed_bunch")
		else so_item.get("custom_packrate")
	)
	boxes = cint(so_item.get("custom_number_of_boxes")) or 1
	# the pack rate is a Packrate name ("840"): its number, else the Packrate's stems per box
	rate = flt(per_box)
	if not rate and per_box and frappe.db.exists("Packrate", per_box):
		rate = flt(frappe.db.get_value("Packrate", per_box, "stems_per_box"))
	if rate:
		stems = flt(so_item.get("stock_qty"))
		mixed = so_item.get("custom_mixed_box") == 1 or so_item.get("custom_mixed_bunch")
		# a variety added beside it left stems that do not divide by the boxes: the pack rate is their rounded
		# share, the line's boxes hold its stems
		if mixed and stems > 0 and abs(rate * boxes - stems) < boxes:
			return stems
		return rate * boxes
	# no pack rate: the line's boxes hold what was ordered -- the rule the planner splits boxes by
	# (_per_box: its stems over its boxes), never a made-up 10 stems a box
	return _ordered_stems_of(so_item)


def _ordered_stems_of(so_item):
	"""Stems a Sales Order line ordered."""
	fields = ("stock_qty", "custom_ordered_quantity", "qty", "conversion_factor")
	# a row read with only some fields (frappe.get_all) is read again; a full document has them all
	if isinstance(so_item, dict) and not all(f in so_item for f in fields) and so_item.get("name"):
		so_item = (
			frappe.db.get_value("Sales Order Item", so_item.get("name"), list(fields), as_dict=True) or {}
		)
	return (
		flt(so_item.get("custom_ordered_quantity"))
		or flt(so_item.get("stock_qty"))
		or flt(so_item.get("qty")) * (flt(so_item.get("conversion_factor")) or 1)
	)


def _box_pieces(so_item, line_rows, allocs, opl_name=None):
	"""Split `allocs` for one line into [(alloc, stems, box_id)], filling the line's
	boxes in order from what `line_rows` (its rows already on the OPL) leave free --
	the same rule the pick-list builders use (open_box_slots), so a top-up continues
	the part-filled box instead of starting a new box per bucket."""
	from upande_packhouse.server_scripts.create_mixed_box_picklist import (
		line_box_offset,
		open_box_slots,
		placed_stems_by_box,
		rows_on_other_pick_lists,
	)

	# the line's boxes on its other pick lists are taken too: a part allocation carries on after them
	line_rows = list(line_rows) + rows_on_other_pick_lists(so_item.name, opl_name)

	per_box = math.ceil(_line_capacity(so_item) / int(so_item.get("custom_number_of_boxes") or 1) - 1e-9)
	offset = line_box_offset(so_item, line_rows)
	slots = open_box_slots(
		placed_stems_by_box(line_rows, offset), per_box, int(so_item.get("custom_number_of_boxes") or 1)
	)
	pieces = []
	for alloc in allocs:
		left = flt(alloc["qty"])
		while left > 0.001:
			if not slots:
				frappe.throw(
					_("Over-allocated for {0}: {1} stem(s) more than its boxes can hold.").format(
						so_item.item_code, left
					),
					title=_("Overpacked"),
				)
			box_id, free = slots[0]
			take = min(left, free)
			pieces.append((alloc, take, box_id + offset))
			left -= take
			if free - take > 0.001:
				slots[0] = (box_id, free - take)
			else:
				slots.pop(0)
	return pieces


def _fit_allocations_to_boxes(so_doc, allocations):
	"""Trim an allocation to the room left in each line's boxes, BEFORE anything is
	written, so it can never fail at the end as "Overpacked".

	Room = the line's capacity less the stems already on its pick rows. Buckets are
	taken in the order sent; the one that crosses the limit is drawn partially (its
	balance stays free on the shelf) and any after it are skipped. A line with no
	room left stops the allocation with a plain message. Returns (allocations, notes).
	"""
	lines = {i.name: i for i in so_doc.items}
	room = {}
	for soi in {a["sales_order_item"] for a in allocations}:
		item = lines.get(soi)
		if not item:
			continue
		placed = flt(
			frappe.db.sql(
				"""
				SELECT COALESCE(SUM(pli.stock_qty), 0)
				FROM `tabPick List Item` pli
				JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
				WHERE pli.parenttype = 'Order Pick List' AND opl.docstatus < 2
				  AND (pli.sales_order_item = %(soi)s OR pli.custom_sale_order_item = %(soi)s)
				""",
				{"soi": soi},
			)[0][0]
		)
		room[soi] = max(0.0, _line_capacity(item) - placed)

	fitted, notes, full = [], [], set()
	for a in allocations:
		soi = a["sales_order_item"]
		if soi not in room:
			fitted.append(a)
			continue
		qty = flt(a.get("qty"))
		take = min(qty, room[soi])
		if take <= 0:
			full.add(soi)
			notes.append(
				_("{0}: skipped bucket {1} ({2} stems), the line's boxes are full.").format(
					lines[soi].item_code, a.get("bucket_id"), int(qty)
				)
			)
			continue
		if take < qty:
			notes.append(
				_("{0}: took {1} of {2} stems from bucket {3}, the rest stays on its shelf.").format(
					lines[soi].item_code, int(take), int(qty), a.get("bucket_id")
				)
			)
			a = {**a, "qty": take}
		room[soi] -= take
		fitted.append(a)

	empty = [s for s in full if not any(f["sales_order_item"] == s for f in fitted)]
	if empty:
		frappe.throw(
			"<br>".join(
				_(
					"{0} {1}: all {2} stems ({3} boxes) are already on the pick list; nothing more fits. Raise Number of Boxes on the Sales Order to allocate more."
				).format(
					lines[s].item_code,
					lines[s].get("custom_length") or "",
					_line_capacity(lines[s]),
					int(lines[s].get("custom_number_of_boxes") or 1),
				)
				for s in empty
			),
			title=_("Line already full"),
		)
	return fitted, notes


def _placed_stems(soi):
	"""Stems of a line already on its pick rows (any pick list not cancelled)."""
	return flt(
		frappe.db.sql(
			"""
			SELECT COALESCE(SUM(pli.stock_qty), 0)
			FROM `tabPick List Item` pli
			JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
			WHERE pli.parenttype = 'Order Pick List' AND opl.docstatus < 2
			  AND (pli.sales_order_item = %(soi)s OR pli.custom_sale_order_item = %(soi)s)
			""",
			{"soi": soi},
		)[0][0]
	)


def _whole_mix_boxes(so_doc, allocations):
	"""A mixed box or bunch is allocated in complete boxes only: every variety of the mix is floored to the
	boxes its scarcest variety fills (counting what is already on pick lists), and the rest of each bucket
	stays free on its shelf for the next allocation. Straight lines are untouched. Returns (allocations, notes)."""
	asked = defaultdict(float)
	for a in allocations:
		asked[a["sales_order_item"]] += flt(a.get("qty"))
	# a spec's mono and mixed bunches are one box: floored together (box_groups)
	keys = box_keys(so_doc.items)
	groups = defaultdict(list)
	for it in so_doc.items:
		if keys[it.name][0] != "line":
			groups[keys[it.name]].append(it)
	# a variety and the one added beside it fill the same bunches: a box counts their stems together
	slot_of = _slot_keys(so_doc.items) if groups else {}
	keep, notes = {}, []
	for (_kind, group), lines in groups.items():
		if not any(asked.get(ln.name) for ln in lines):
			continue
		per, placed = {}, {}
		for ln in lines:
			n = cint(ln.get("custom_number_of_boxes")) or 1
			per[ln.name] = _line_capacity(ln) / n
			placed[ln.name] = _placed_stems(ln.name)
		# a line with nothing in the box (its stems all moved to a substitute) neither fills nor limits it
		counted = [ln for ln in lines if per[ln.name] > 0]
		if not counted:
			continue
		units = defaultdict(list)
		for ln in counted:
			units[slot_of.get(ln.name, ln.name)].append(ln)
		units = list(units.values())

		def u_per(u):
			return sum(per[ln.name] for ln in u)

		def u_have(u):
			return sum(placed[ln.name] + asked.get(ln.name, 0) for ln in u)

		boxes = min(
			min(cint(u[0].get("custom_number_of_boxes")) or 1, int(u_have(u) / u_per(u) + 1e-6))
			for u in units
		)
		scarce_unit = min(units, key=lambda u: u_have(u) / u_per(u))
		scarce = frappe._dict(item_code=" + ".join(dict.fromkeys(ln.item_code for ln in scarce_unit)))
		for u in units:
			# the slot's stems for those boxes, its own variety (the earlier line) first
			budget = boxes * u_per(u) - sum(placed[ln.name] for ln in u)
			for ln in sorted(u, key=lambda ln: cint(ln.get("idx"))):
				if asked.get(ln.name):
					keep[ln.name] = max(0.0, min(asked[ln.name], math.floor(budget + 1e-6)))
					budget -= keep[ln.name]
		for ln in lines:
			if asked.get(ln.name) and ln.name not in keep:
				keep[ln.name] = max(0.0, boxes * per[ln.name] - placed[ln.name])
		done = min(int(sum(placed[ln.name] for ln in u) / u_per(u) + 1e-6) for u in units)
		if any(keep.get(ln.name, 0) < asked.get(ln.name, 0) - 0.5 for ln in lines):
			notes.append(
				_(
					"Mix {0}: no new complete box, {1} has stock for {2} box(es) and they are already on pick lists."
				).format(group, scarce.item_code, boxes)
				if boxes <= done
				else _(
					"Mix {0}: {1} complete box(es) added, as far as {2} goes; the rest stays on the shelf."
				).format(group, boxes - done, scarce.item_code)
			)
	if not keep:
		return allocations, notes
	out = []
	for a in allocations:
		soi = a["sales_order_item"]
		if soi not in keep:
			out.append(a)
			continue
		take = min(flt(a.get("qty")), keep[soi])
		if take <= 0.5:
			continue
		keep[soi] -= take
		out.append({**a, "qty": take} if take < flt(a.get("qty")) else a)
	if not out:
		frappe.throw(
			"<br>".join(notes) or _("Not one complete mixed box can be made from this allocation."),
			title=_("No complete mixed box"),
		)
	return out, notes


def _allocate_stock_with_buckets_impl(sales_order, allocations, location, teams=None, target_opl=None):
	"""`target_opl` (packing_quality's replacement): put the new rows on that
	Order Pick List -- the one being packed -- whatever box type the line is,
	instead of the per-type OPL creators (the mixed ones skip a submitted OPL)."""
	# every team packs at the order's own sales farm
	from upande_packhouse.api.v2.allocation_teams import check_team_farm

	for t in set((teams or {}).values()):
		check_team_farm(t, sales_order, location)
	config = _config_for(location)
	farm_config = config["farm_config"]
	farms_by_location = config["farms_by_location"]
	# the sales farm this order's buckets go to: a bucket held anywhere else waits to be transferred there
	from upande_packhouse.api.remote_transfer.transfer_scheduling import order_hub

	to_hub = order_hub(sales_order, location) or None

	location_farms = set(farms_by_location.get(location, []))
	if not location_farms:
		frappe.throw(_("No farms configured for location: {0}").format(location))

	# Determine the sales shelf farm for this location
	sales_shelf_farm = None
	for farm in location_farms:
		if farm_config.get(farm, {}).get("sales_shelf"):
			sales_shelf_farm = farm
			break

	# the buckets go to the sales farm allocating them: an order whose lines are planned at two sales farms
	# (teams of both) is allocated at each for its own lines, and each sales farm's buckets travel there
	if sales_shelf_farm:
		to_hub = sales_shelf_farm

	# a remote farm's bucket another order holds is requested whole for it: left out, the rest goes on
	allocations, fit_notes = _drop_owned_remote(sales_order, allocations, sales_shelf_farm)

	so_doc = frappe.get_doc("Sales Order", sales_order)
	# Never allocate more than a line's boxes hold: fit it here, before anything is
	# written, instead of failing as "Overpacked" once the pick list is built.
	allocations, box_notes = _fit_allocations_to_boxes(so_doc, allocations)
	fit_notes += box_notes
	# a mix goes on a pick list in complete boxes only (target_opl: a replacement into the box being packed)
	if not target_opl:
		allocations, mix_notes = _whole_mix_boxes(so_doc, allocations)
		fit_notes += mix_notes
	business_unit = stock_movement.business_unit_of(so_doc)
	# every line goes in whole bunches: a part bunch (a hand pick, or the fitting above) stays on the shelf
	allocations, bunch_notes = _to_whole_bunches(so_doc, allocations)
	fit_notes += bunch_notes
	# a line with room for less than a bunch keeps every stem on the shelf: nothing is left to allocate
	if not allocations:
		frappe.throw(
			"<br>".join(fit_notes) or _("Nothing is left to allocate."), title=_("Nothing to allocate")
		)
	_check_whole_bunches(so_doc, allocations)

	# ── Validate against confirmed stems ──
	confirmed_by_item = _get_confirmed_stems_for_farms(sales_order, list(location_farms))[0]

	alloc_totals_by_item = {}
	for a in allocations:
		so_item = a["sales_order_item"]
		alloc_totals_by_item[so_item] = alloc_totals_by_item.get(so_item, 0) + float(a.get("qty", 0))

	limits = _line_limits(so_doc, list(alloc_totals_by_item), confirmed_by_item)
	for so_item, new_qty in alloc_totals_by_item.items():
		# a line of another order never comes in here, and a limit of 0 means nothing more can be allocated
		# (the line is confirmed in full at other locations): it is a limit, not "no limit"
		if so_item not in limits:
			frappe.throw(_("Line {0} is not on {1}.").format(so_item, sales_order))
		confirmed = limits[so_item]
		if confirmed <= 0.001 and new_qty > 0.001:
			frappe.throw(
				_(
					"Cannot allocate {0} stems: this line is already confirmed in full at other locations."
				).format(int(new_qty))
			)
		if confirmed > 0:
			existing_allocated = (
				frappe.db.sql(
					"""
                SELECT COALESCE(SUM(ba.quantity_allocated), 0)
                FROM `tabBucket Allocations` ba
                INNER JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
                WHERE ba.sales_order_item = %s AND ba.cancelled = 0
            """,
					so_item,
				)[0][0]
				or 0
			)

			total_after = existing_allocated + new_qty
			if total_after > confirmed + 0.001:
				frappe.throw(
					f"Cannot allocate {int(new_qty)} stems for item. "
					f"This location can take {int(confirmed)} stems, "
					f"already allocated {int(existing_allocated)}. "
					f"Maximum remaining: {int(confirmed - existing_allocated)}"
				)

	# ── PRE-CHECK: Cross-location conflict ──
	so_item_ids = list({a["sales_order_item"] for a in allocations})
	si_placeholders = ", ".join(["%s"] * len(so_item_ids))

	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	existing_farm_rows = frappe.db.sql(
		f"""
        SELECT DISTINCT ba.sales_order_item, bas.shelf_farm
        FROM `tabBucket Allocations` ba
        INNER JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
        WHERE ba.sales_order_item IN ({si_placeholders})
          AND ba.cancelled = 0
    """,
		so_item_ids,
		as_dict=True,
	)

	for row in existing_farm_rows:
		if row["shelf_farm"] not in location_farms:
			frappe.throw(
				f"Cannot allocate: item {row['sales_order_item']} already has allocations "
				f"from farm '{row['shelf_farm']}' which is in a different location. "
				f"Please refresh and try again."
			)

	# ── Fetch all shelf items for allocated buckets in ONE query ──
	bucket_ids = list({a.get("bucket_id") for a in allocations if a.get("bucket_id")})
	bid_placeholders = ", ".join(["%s"] * len(bucket_ids))
	farm_placeholders = ", ".join(["%s"] * len(location_farms))

	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	shelf_rows = frappe.db.sql(
		f"""
        SELECT
            si.bucket_id,
            si.variety AS item_code,
            si.stem_qty,
            si.stem_length,
            si.warehouse,
            si.date_added,
            COALESCE(si.harvest_date, si.date_added) AS harvest_date,
            si.parent AS shelf_location,
            s.farm
        FROM `tabShelf Item` si
        INNER JOIN `tabShelf` s ON s.name = si.parent
        WHERE si.bucket_id IN ({bid_placeholders})
          AND s.farm IN ({farm_placeholders})
    """,
		bucket_ids + list(location_farms),
		as_dict=True,
	)

	# A bucket legitimately carries more than one Shelf Item row for the same
	# (bucket_id, item_code): Spray Roses are graded straight in the field, so
	# ONE bucket can collect several varieties AND several stem lengths before
	# it's ever received -- e.g. Fireworks at both 62cm and 52cm in the same
	# bucket, each length becoming its own Shelf Item row. Those two rows are
	# two DIFFERENT allocatable pools (feeding two different Sales Order lines)
	# and must never be merged into one total.
	#
	# The only rows that SHOULD merge are true duplicates: the same bucket +
	# variety + LENGTH split across more than one row (confirmed live: bucket
	# V7U1X9 had two rows, 60 + 40 stems, same variety/length/shelf -- the
	# allocation planning screen lists both and so shows the bucket as "100
	# available", but a dict keyed only on (bucket_id, item_code) used to just
	# keep whichever row SQL returned last (40), silently dropping the other's
	# stems, or -- worse -- would silently sum two genuinely different lengths
	# together if keyed that way). Keying on (bucket_id, item_code, stem_length)
	# sums same-length duplicates while keeping different lengths separate.
	shelf_map = {}
	for r in shelf_rows:
		map_key = (r["bucket_id"], r["item_code"], r["stem_length"] or "")
		if map_key not in shelf_map:
			shelf_map[map_key] = dict(r)
		else:
			shelf_map[map_key]["stem_qty"] = (shelf_map[map_key].get("stem_qty") or 0) + (
				r.get("stem_qty") or 0
			)
			# once a bucket a day: allocation reads it on every request, the rows need merging only once
			dup_key = f"dup_shelf_item:{r['bucket_id']}:{r['item_code']}"
			if not frappe.cache.get_value(dup_key):
				frappe.cache.set_value(dup_key, 1, expires_in_sec=86400)
				frappe.log_error(
					title="Duplicate Shelf Item rows for one bucket",
					message=(
						f"bucket_id={r['bucket_id']} item_code={r['item_code']} "
						f"stem_length={r['stem_length']}: more than one Shelf Item row exists for "
						f"this bucket+variety+length on the same farm. Their stem_qty was summed "
						f"for allocation, but the underlying rows should be reviewed/merged -- "
						f"shelf_location={r.get('shelf_location')}."
					),
				)

	# stems that already left a bucket (issued or discarded) are not there to allocate, whatever its shelf row says
	spent = cap_to_fill(list(shelf_map.values()), variety="item_code", qty="stem_qty")
	for row in shelf_map.values():
		row["stem_qty"] = flt(row.get("stem_qty")) - spent.get(id(row), 0)

	for a in allocations:
		key = (a.get("bucket_id"), a.get("item_code"), a.get("stem_length") or "")
		if key not in shelf_map:
			any_shelf = frappe.db.sql(
				"""
                SELECT si.bucket_id, si.variety, s.farm
                FROM `tabShelf Item` si
                INNER JOIN `tabShelf` s ON s.name = si.parent
                WHERE si.bucket_id = %s
                LIMIT 1
            """,
				a.get("bucket_id"),
				as_dict=True,
			)

			if any_shelf:
				actual = any_shelf[0]
				frappe.throw(
					f"Bucket '{a['bucket_id']}' is on farm '{actual['farm']}' which is not in "
					f"location '{location}'. Please refresh and try again."
				)
			else:
				frappe.throw(
					f"Bucket '{a['bucket_id']}' not found on any shelf. "
					f"It may have been moved. Please refresh and try again."
				)

	# ── Fetch all BAS records for these buckets in ONE query ──
	variety_list = list({a["item_code"] for a in allocations})
	var_placeholders = ", ".join(["%s"] * len(variety_list))

	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	bas_rows = frappe.db.sql(
		f"""
        SELECT name, bucket_id, item_code, stem_length, total_quantity,
               allocated_quantity, available_quantity, in_transit
        FROM `tabBucket Allocation Status`
        WHERE bucket_id IN ({bid_placeholders})
          AND item_code IN ({var_placeholders})
    """,
		bucket_ids + variety_list,
		as_dict=True,
	)

	# Keyed with stem_length too -- see the shelf_map comment above. A bucket
	# holding Fireworks at both 62cm and 52cm needs two independent Bucket
	# Allocation Status records (one per length); without the length in the
	# key, the second length's allocation would read/write the FIRST length's
	# BAS record, corrupting both lengths' available quantity.
	bas_map = {(r["bucket_id"], r["item_code"], r["stem_length"] or ""): r for r in bas_rows}

	# ── Group allocations by (bucket, item, length) ──
	alloc_by_bucket = {}
	for a in allocations:
		alloc_by_bucket.setdefault((a["bucket_id"], a["item_code"], a.get("stem_length") or ""), []).append(a)

	# every bucket of this release held up front, in one order for everyone: two releases sharing buckets wait
	# for each other instead of each holding one the other needs
	for b in sorted({k[0] for k in alloc_by_bucket}):
		stock_movement.lock_bucket(b)

	for (bucket_id, item_code, stem_length), group in alloc_by_bucket.items():
		shelf = shelf_map[(bucket_id, item_code, stem_length)]
		is_sales_shelf = farm_config.get(shelf["farm"], {}).get("sales_shelf", 0)

		# ── TRANSIT CHECK: Is this bucket on a remote farm? ──
		needs_transfer = sales_shelf_farm and shelf["farm"] != sales_shelf_farm
		if needs_transfer:
			others = remote_bucket_owners([bucket_id]).get(bucket_id, set()) - {sales_order}
			if others:
				frappe.throw(
					_(
						"Bucket {0} at {1} is requested whole for {2}: it can be allocated again once it is shelved at {3}."
					).format(bucket_id, shelf["farm"], ", ".join(sorted(others)), sales_shelf_farm)
				)

		bas_key = (bucket_id, item_code, stem_length)

		# One release of a bucket at a time (held above): a second planner releasing the same fresh bucket waits,
		# then finds the status record the first one made (a locking read) instead of making a second one.
		if bas_key not in bas_map:
			made = frappe.db.sql(
				"""SELECT name FROM `tabBucket Allocation Status`
				WHERE bucket_id = %s AND item_code = %s AND IFNULL(stem_length, '') = %s
				ORDER BY creation LIMIT 1 FOR UPDATE""",
				(bucket_id, item_code, stem_length),
			)
			if made:
				bas_map[bas_key] = {"name": made[0][0]}
		if bas_key in bas_map:
			bas = frappe.get_doc("Bucket Allocation Status", bas_map[bas_key]["name"], for_update=True)
		else:
			bas = frappe.new_doc("Bucket Allocation Status")
			bas.bucket_id = bucket_id
			bas.item_code = item_code
			bas.total_quantity = float(shelf["stem_qty"] or 0)
			bas.stem_length = shelf["stem_length"] or ""
			bas.warehouse = (
				quality_b.grade_b_source(bucket_id)
				or stock_movement.holding_warehouse(shelf["warehouse"], shelf["farm"], business_unit, to_hub)
				or ""
			)
			bas.harvest_date = shelf.get("harvest_date") or shelf["date_added"]
			bas.shelf_location = shelf["shelf_location"]
			bas.shelf_farm = shelf["farm"]
			bas.in_transit = 0
			bas.insert(ignore_permissions=True)
			bas.allocated_quantity = 0
			bas.available_quantity = bas.total_quantity

		# Rows whose pick list already issued this bucket before it was shelved again hold nothing: the
		# bucket list offers their stems (LIVE_HOLD_SQL), so the check below must not count them either.
		_settle_issued_rows(bas)
		# Re-sync against the live shelf before checking: the stored figure is only
		# as fresh as the last write, and the shelf may have changed since.
		recompute_bas_quantities(bas, shelf_qty=shelf["stem_qty"])
		current_available = float(bas.available_quantity or 0)
		requested = sum(float(a.get("qty", 0)) for a in group)

		# stems other orders have allocated, waiting to be confirmed, are not ours to take
		held_others = sum(
			q
			for so, q in pending_holds([bucket_id]).get((bucket_id, item_code, stem_length or ""), [])
			if so != sales_order
		)

		if requested > current_available - held_others:
			if held_others and requested <= current_available:
				frappe.throw(
					_(
						"Bucket {0} is allocated to another order waiting release: only {1} stems are free. Please refresh."
					).format(bucket_id, max(0, current_available - held_others))
				)
			frappe.throw(
				f"Over-allocation on bucket {bucket_id}: "
				f"{current_available} available, {requested} requested. "
				"Please refresh and try again."
			)

		# A top-up from a bucket the line already holds adds to that line's row.
		outstanding = {
			row.sales_order_item: row
			for row in bas.bucket_allocations
			if not row.cancelled and not row.issued
		}
		for a in group:
			row = outstanding.get(a["sales_order_item"])
			if row:
				row.quantity_allocated = flt(row.quantity_allocated) + float(a["qty"])
				continue
			outstanding[a["sales_order_item"]] = bas.append(
				"bucket_allocations",
				{
					"sales_order": sales_order,
					"sales_order_item": a["sales_order_item"],
					"quantity_allocated": float(a["qty"]),
					"cancelled": 0,
				},
			)

		recompute_bas_quantities(bas, shelf_qty=shelf["stem_qty"])

		# ── MARK IN TRANSIT if needs transfer ──
		# Flag only. The balance is deliberately NOT zeroed: the bucket carries
		# its full contents to the sales shelf, so whatever this order did not
		# take is still real stock another line can claim while it travels.
		# Zeroing it here also made the over-allocation check above reject every
		# later allocation from the same bucket with "0 available".
		if needs_transfer:
			bas.in_transit = 1

		# the bucket's earlier rows name other orders: one of those gone (deleted, or not on this site) must not
		# stop this order's allocation
		bas.flags.ignore_links = True
		bas.save(ignore_permissions=True)

	# ── Update SO item flags based on actual cumulative coverage ──
	affected_so_items = {a["sales_order_item"] for a in allocations}
	for so_item in affected_so_items:
		frappe.db.set_value(
			"Sales Order Item",
			so_item,
			{
				"custom_fully_allocated": 1 if _so_item_is_fully_allocated(so_item) else 0,
				"custom_stock_available": 1,
			},
			update_modified=False,
		)

	# The plan: what was held for these lines is used up, and a fully allocated line lets go of the rest.
	allocation_plan.after_allocation(allocations)

	# ── Create/update pick lists ──
	for a in allocations:
		shelf = shelf_map.get((a["bucket_id"], a["item_code"], a.get("stem_length") or ""), {})
		a["_shelf_farm"] = shelf.get("farm", "")
		a["_is_sales_shelf"] = farm_config.get(shelf.get("farm", ""), {}).get("sales_shelf", 0)
		# The shelf row is the server-side truth for where the stems are and how
		# long they are; the client sends both, so overwrite rather than default.
		# A remote farm's bucket stays on its farm's store until shelved at the hub.
		# a Quality B release takes the stems from the bucket's Grade B warehouse, where its discard moved them
		a["warehouse"] = quality_b.grade_b_source(a["bucket_id"]) or stock_movement.holding_warehouse(
			shelf.get("warehouse") or a.get("warehouse"), a["_shelf_farm"], business_unit, to_hub
		)
		a["stem_length"] = shelf.get("stem_length") or a.get("stem_length")

	if target_opl:
		pick_results = _add_rows_to_opl(target_opl, allocations, so_doc, location, confirmed_by_item)
	else:
		pick_results = _create_pick_list(
			sales_order, allocations, so_doc, location, confirmed_by_item, teams=teams
		)

	# ── Move the stems. Allocation is a sale, so the ledger has to follow the
	#    SO Warehouse Mapping all the way into a *Sold warehouse. Anything that
	#    cannot be backed by stock throws, and the caller rolls the whole
	#    allocation back — a pick list we cannot supply is worse than none. ──
	opl_by_soi = {
		a["sales_order_item"]: frappe.db.get_value("Sales Order Item", a["sales_order_item"], "custom_opl")
		for a in allocations
	}
	for a in allocations:
		a["_opl"] = target_opl or opl_by_soi.get(a["sales_order_item"])

	# The sale leg moves what the line holds in the bucket less what is already
	# sold, so a top-up from a bucket the line already holds passes the line's total.
	held = {
		(r.bucket_id, r.item_code, r.stem_length or "", r.sales_order_item): flt(r.qty)
		for r in frappe.db.sql(
			"""
            SELECT bas.bucket_id, bas.item_code, bas.stem_length, ba.sales_order_item,
                   SUM(ba.quantity_allocated) AS qty
            FROM `tabBucket Allocations` ba
            INNER JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
            WHERE ba.sales_order_item IN %(soi)s AND ba.cancelled = 0 AND ba.issued = 0
            GROUP BY bas.bucket_id, bas.item_code, bas.stem_length, ba.sales_order_item
        """,
			{"soi": tuple({a["sales_order_item"] for a in allocations})},
			as_dict=True,
		)
	}
	sale_rows = {}
	for a in allocations:
		key = (a["bucket_id"], a["item_code"], a.get("stem_length") or "", a["sales_order_item"])
		sale_rows.setdefault(key, {**a, "qty": held.get(key, a["qty"])})
	sale_rows = list(sale_rows.values())

	stock_moves = stock_movement.move_allocation_to_sold(
		sale_rows,
		business_unit=stock_movement.business_unit_of(so_doc),
		sales_order=sales_order,
	)

	# ── Each pick list is packed by one team: the team its lines are released (or planned) for, by stems. A
	#    pick list is one box (a mix) or one straight line, and a straight line only goes back onto a pick list of
	#    its own team (_line_opl), so an order planned for several teams gets a pick list per team. ──
	teams = teams or {}
	# The client's dropdown now sources this list from the Packing Teams
	# doctype (it used to be a hardcoded ["Team A","Team B","Jamafa","Eldama",
	# "Bravo"] that included a team, "Bravo", which was never a real Packing
	# Teams record) -- validate here too, so a stale cached browser tab still
	# running the old JS can never stamp a fake team onto a real OPL again.
	real_teams = set(frappe.get_all("Packing Teams", pluck="name"))
	for r in pick_results:
		opl_name = r.get("name")
		if not opl_name:
			continue
		opl_team = opl_team_of(opl_name, teams)
		if not opl_team or opl_team not in real_teams:
			continue
		if frappe.db.get_value("Order Pick List", opl_name, "team") != opl_team:
			frappe.db.set_value("Order Pick List", opl_name, "team", opl_team, update_modified=False)

	# The pick-list builders (server_scripts) release a pick list with the original Sales Allocation's
	# rule, which knows no partial packing; v2's own rule decides here too.
	if partial_packing_on():
		for r in pick_results:
			if r.get("name") and frappe.db.get_value("Order Pick List", r["name"], "docstatus") == 0:
				_try_submit_opl_if_complete(r["name"])

	_log_release(sales_order, allocations, teams, fit_notes, location)

	return {
		"success": True,
		"message": "Allocation completed successfully" + "".join("<br>" + n for n in fit_notes),
		"fit_notes": fit_notes,
		"pick_list_results": pick_results,
		"stock_moves": stock_moves,
	}


def _log_release(sales_order, allocations, teams, fit_notes, location):
	"""Allocation Log: what each line released to its pick list -- stems, buckets, pick list, team."""
	from upande_packhouse.allocation_log import log

	by_line = defaultdict(list)
	for a in allocations:
		by_line[a["sales_order_item"]].append(a)
	for soi, rows in by_line.items():
		stems = sum(flt(r.get("qty")) for r in rows)
		buckets = sorted({str(r["bucket_id"]) for r in rows})
		opls = sorted({r.get("_opl") for r in rows if r.get("_opl")})
		log(
			"Released to pick list",
			"{0} stems from {1} bucket(s) {2} to {3}{4}".format(
				int(stems),
				len(buckets),
				", ".join(buckets[:12]) + (" ..." if len(buckets) > 12 else ""),
				", ".join(opls) or "a pick list",
				"; " + "; ".join(fit_notes) if fit_notes else "",
			),
			sales_order=sales_order,
			sales_order_item=soi,
			item_code=rows[0].get("item_code"),
			stem_length=rows[0].get("stem_length"),
			team=(teams or {}).get(soi),
			farm=location,
			stems_after=stems,
			bucket_id=buckets[0] if len(buckets) == 1 else None,
			order_pick_list=opls[0] if opls else None,
			details={"buckets": {str(r["bucket_id"]): flt(r.get("qty")) for r in rows}, "pick_lists": opls},
		)


# ============================================================
# PICK LIST CREATION
# ============================================================
def opl_team_of(opl_name, teams=None):
	"""The team that packs a pick list: the team its lines are released for (`teams`, {line: team}), else the one
	Allocation Planning gave them, weighed by stems. A mix is one box: a variety planned for another team still goes
	with the team of most of the box."""
	rows = frappe.db.sql(
		"""SELECT sales_order_item, SUM(stock_qty) FROM `tabPick List Item`
		WHERE parent = %s AND parenttype = 'Order Pick List' GROUP BY sales_order_item""",
		opl_name,
	)
	planned = allocation_plan.planned_teams([soi for soi, _stems in rows if soi])
	weight = {}
	for soi, stems in rows:
		team = (teams or {}).get(soi) or planned.get(soi)
		if team:
			weight[team] = weight.get(team, 0.0) + (flt(stems) or 1.0)
	return max(sorted(weight), key=lambda t: weight[t]) if weight else None


def _create_pick_list(sales_order, allocations, so_doc, location, confirmed_by_item=None, teams=None):
	straight = []
	mixed = []
	mixed_bunch = []

	for a in allocations:
		item = next((i for i in so_doc.items if i.name == a["sales_order_item"]), None)
		if not item:
			continue
		if item.get("custom_mixed_bunch"):
			mixed_bunch.append(a)
		elif item.custom_mixed_box:
			mixed.append(a)
		else:
			straight.append(a)

	results = []

	if straight:
		# A straight line has at most two live pick lists: one for the boxes the sales farm's shelves fill
		# now (submitted, packed at once) and one for the boxes waiting for remote stock to be shelved
		# (draft, submitted when it arrives). Each is appended to (draft or submitted) or created.
		by_soi = {}
		for a in straight:
			by_soi.setdefault(a["sales_order_item"], []).append(a)

		planned = allocation_plan.planned_teams(list(by_soi))
		for soi, allocs in by_soi.items():
			so_item = next(i for i in so_doc.items if i.name == soi)
			team = (teams or {}).get(soi) or planned.get(soi)
			ready, waiting = _split_ready(so_item, allocs)
			ready_opl = None
			for group, wants_waiting in ((ready, False), (waiting, True)):
				if not group:
					continue
				target = _line_opl(soi, wants_waiting, team)
				if wants_waiting and not target:
					# the rest of a part box already released goes on that box's own pick list
					target = _part_box_opl(so_item, team)
				done = _route_straight(soi, group, so_doc, location, confirmed_by_item, target)
				results += done
				if not wants_waiting and done:
					ready_opl = done[0]["name"]
			# the line points at the pick list that can be packed now
			if ready_opl:
				frappe.db.set_value("Sales Order Item", soi, "custom_opl", ready_opl, update_modified=False)

	# A spec's mono bunches and mixed bunches are one box (box_groups): the box's mono bunches make its pick
	# list, its mixed bunches are added to that same pick list, and only then is it submitted, so a box is
	# never released in two halves.
	made = []
	into = {}
	if mixed:
		from upande_packhouse.server_scripts.create_mixed_box_picklist import (
			create_mixed_box_pick_list_for_allocated_items,
		)

		# each release of a mix gets its own pick list: its complete boxes go on as soon as their stock is
		# on the sales farm's shelves, without waiting for boxes still coming from a remote farm
		for name in create_mixed_box_pick_list_for_allocated_items(
			sales_order_doc=so_doc,
			allocations=mixed,
			submit=True,
			location=location,
			return_all=True,
			new_opl=True,
			defer_submit=True,
		):
			made.append(("mixed", name))
			into["box:{0}".format(frappe.db.get_value("Order Pick List", name, "mix_group"))] = name

	if mixed_bunch:
		from upande_packhouse.server_scripts.create_mixed_bunch_picklist import (
			create_mixed_bunch_pick_list_for_allocated_items,
		)

		for name in create_mixed_bunch_pick_list_for_allocated_items(
			sales_order_doc=so_doc,
			allocations=mixed_bunch,
			submit=True,
			location=location,
			return_all=True,
			new_opl=True,
			into_opl=into,
			defer_submit=True,
		):
			if name not in {n for _t, n in made}:
				made.append(("mixed_bunch", name))

	# one OPL per box: every one of them is a result, so each gets its team stamped
	for kind, name in made:
		_try_submit_opl_if_complete(name)
		status = "submitted" if frappe.db.get_value("Order Pick List", name, "docstatus") == 1 else "draft"
		results.append({"type": kind, "status": status, "name": name})

	return results


def _split_ready(so_item, allocs):
	"""(ready, waiting) for one straight line. A bucket on the sales farm's shelves is ready; one still on a
	remote farm waits for the truck. Ready stems go on a pick list of their own in whole boxes, so the
	complete boxes on the sales farm are packed now; the part box they would leave waits with the remote
	stems for the rest of its stems. A bucket goes whole: the last one the whole boxes draw on goes with them."""
	ready = [a for a in allocs if cint(a.get("_is_sales_shelf", 1))]
	waiting = [a for a in allocs if not cint(a.get("_is_sales_shelf", 1))]
	if not waiting:
		return ready, []
	per_box = _line_capacity(so_item) / (cint(so_item.get("custom_number_of_boxes")) or 1)
	if per_box <= 0:
		return ready, waiting
	placed = flt(
		frappe.db.sql(
			"""SELECT SUM(pli.stock_qty) FROM `tabPick List Item` pli
			INNER JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
			WHERE pli.sales_order_item = %s AND opl.docstatus < 2 AND IFNULL(pli.awaiting_transfer, 0) = 0""",
			so_item.name,
		)[0][0]
	)
	keep = int((placed + sum(flt(a["qty"]) for a in ready)) / per_box + 1e-9) * per_box - placed
	# a bucket is never cut in two: issued for one pick list, the share left on the other was never scanned,
	# stayed on the shelf under a used bucket and was cleared off it. One the whole boxes draw on goes on
	# their pick list whole (its extra stems start the part box there); any other waits whole.
	whole, rest = [], []
	for a in ready:
		if keep > 0.001:
			whole.append(a)
			keep -= flt(a["qty"])
		else:
			rest.append(a)
	return whole, rest + waiting


def _line_opl(soi, waiting, team=None):
	"""The line's live pick list for ready stems (one with nothing waiting for a truck), or for waiting ones
	(a draft that has); None when there is none yet. With `team`, only a pick list of that team (or of none):
	stems released for another team go on a pick list of their own."""
	rows = frappe.db.sql(
		"""SELECT opl.name, opl.docstatus,
			MAX(IFNULL(pli.awaiting_transfer, 0) = 1 AND IFNULL(pli.shelved, 0) = 0) AS waits
		FROM `tabOrder Pick List` opl
		INNER JOIN `tabPick List Item` pli ON pli.parent = opl.name
		WHERE pli.sales_order_item = %(soi)s AND opl.docstatus < 2
		  AND (%(team)s = '' OR IFNULL(opl.team, '') IN ('', %(team)s))
		GROUP BY opl.name, opl.docstatus
		ORDER BY opl.creation DESC""",
		{"soi": soi, "team": team or ""},
		as_dict=True,
	)
	for r in rows:
		if waiting and r.waits and r.docstatus == 0:
			return r.name
		if not waiting and not r.waits:
			return r.name
	return None


def _part_box_opl(so_item, team=None):
	"""The line's submitted pick list that ends on a part box (its stems not whole boxes), or None: stems that
	complete that box belong on it, not on a pick list of their own that can never fill a box."""
	per_box = _line_capacity(so_item) / (cint(so_item.get("custom_number_of_boxes")) or 1)
	if per_box <= 0:
		return None
	for r in frappe.db.sql(
		"""SELECT opl.name, SUM(pli.stock_qty) AS stems
		FROM `tabOrder Pick List` opl
		INNER JOIN `tabPick List Item` pli ON pli.parent = opl.name
		WHERE pli.sales_order_item = %(soi)s AND opl.docstatus = 1
		  AND (%(team)s = '' OR IFNULL(opl.team, '') IN ('', %(team)s))
		GROUP BY opl.name
		ORDER BY opl.creation DESC""",
		{"soi": so_item.name, "team": team or ""},
		as_dict=True,
	):
		part = flt(r.stems) % per_box
		if part > 0.001 and per_box - part > 0.001:
			return r.name
	return None


def _route_straight(soi, allocs, so_doc, location, confirmed_by_item, existing_opl):
	"""Put a straight line's allocations on `existing_opl` (appended to a draft or a submitted one), or on a
	new pick list when there is none. [{type, status, name}]"""
	results = []
	parent_docstatus = (
		frappe.db.get_value("Order Pick List", existing_opl, "docstatus") if existing_opl else None
	)
	if parent_docstatus == 0:
		name = _update_existing_pick_list(
			existing_opl, allocs, so_doc, location=location, confirmed_by_item=confirmed_by_item
		)
		status = "submitted" if frappe.db.get_value("Order Pick List", name, "docstatus") == 1 else "draft"
		results.append({"type": "straight", "status": status, "name": name})
	elif parent_docstatus == 1:
		for a in allocs:
			a["_existing_opl"] = existing_opl
		for opl_name in _append_rows_to_existing_opls(allocs, so_doc, location):
			results.append({"type": "straight", "status": "updated_existing", "name": opl_name})
	else:
		from upande_packhouse.server_scripts.create_straight_box_pick_list import (
			create_straight_box_pick_list_for_allocated_items,
		)

		for opl_name in (
			create_straight_box_pick_list_for_allocated_items(so_doc, allocs, submit=True, location=location)
			or []
		):
			status = (
				"submitted" if frappe.db.get_value("Order Pick List", opl_name, "docstatus") == 1 else "draft"
			)
			results.append({"type": "straight", "status": status, "name": opl_name})
	return results


def _add_rows_to_opl(opl_name, allocations, so_doc, location, confirmed_by_item=None):
	"""Add `allocations` as rows of `opl_name`: the ORM append for a draft, the
	raw append for a submitted one (as _create_pick_list routes straight lines)."""
	docstatus = frappe.db.get_value("Order Pick List", opl_name, "docstatus")
	if docstatus == 0:
		name = _update_existing_pick_list(
			opl_name, allocations, so_doc, location=location, confirmed_by_item=confirmed_by_item
		)
		return [{"type": "target", "status": "draft", "name": name}]
	if docstatus == 1:
		for a in allocations:
			a["_existing_opl"] = opl_name
		return [
			{"type": "target", "status": "updated_existing", "name": n}
			for n in _append_rows_to_existing_opls(allocations, so_doc, location)
		]
	frappe.throw(_("Order Pick List {0} is cancelled.").format(opl_name))


def _append_rows_to_existing_opls(allocations, so_doc, location):
	"""Append rows to existing submitted OPLs via direct SQL. A bucket still at a remote farm is requested ASAP: the
	farm app and the trucks take only a draft's buckets, and of a submitted pick list the ones asked for ASAP."""
	from upande_packhouse.api.packing_quality import ASAP

	by_opl = {}
	for a in allocations:
		by_opl.setdefault(a["_existing_opl"], []).append(a)

	updated_opls = []

	for opl_name, allocs in by_opl.items():
		max_idx = (
			frappe.db.sql(
				"SELECT COALESCE(MAX(idx), 0) FROM `tabPick List Item` WHERE parent = %s", opl_name
			)[0][0]
			or 0
		)

		alloc_bucket_ids = [a.get("bucket_id") for a in allocs if a.get("bucket_id")]
		shelf_lookup = _fetch_shelf_for_buckets(alloc_bucket_ids, [a["item_code"] for a in allocs])

		# a Quality B order is never planned onto a truck, and its farm sees it submitted
		quality_b_opl = cint(frappe.db.get_value("Order Pick List", opl_name, "quality_b"))
		pieces = []
		for so_item_name in dict.fromkeys(a["sales_order_item"] for a in allocs):
			so_item = next((i for i in so_doc.items if i.name == so_item_name), None)
			if not so_item:
				continue
			line_rows = frappe.get_all(
				"Pick List Item",
				filters={"parent": opl_name, "sales_order_item": so_item_name},
				fields=["bucket", "custom_box_id", "stock_qty"],
			)
			new = [a for a in allocs if a["sales_order_item"] == so_item_name]
			pieces += [(so_item, *p) for p in _box_pieces(so_item, line_rows, new, opl_name)]

		for so_item, alloc, stems, box_id in pieces:
			so_item_name = so_item.name
			conv = so_item.conversion_factor or 1
			qty_uom = stems / conv if conv > 0 else stems
			max_idx += 1

			shelf_str = shelf_lookup.get((alloc.get("bucket_id"), alloc["item_code"]), "")
			is_sales_shelf = alloc.get("_is_sales_shelf", 1)
			awaiting_transfer = 0 if is_sales_shelf else 1

			row_name = frappe.generate_hash(length=10)

			frappe.db.sql(
				"""
                INSERT INTO `tabPick List Item` (
                    name, parent, parenttype, parentfield, idx, docstatus,
                    item_code, item_name, shelf, bucket,
                    custom_sale_order_item, farm,
                    source_warehouse, origin_warehouse, stem_length, transit_truck,
                    qty, stock_qty, picked_qty, stock_reserved_qty,
                    packrate, uom, conversion_factor,
                    stock_uom, delivered_qty,
                    custom_box_id,
                    sales_order_item,
                    custom_ready_for_packing, issued,
                    downgrade_reason,
                    available_stems_of_exact_length,
                    awaiting_transfer, transfer_priority
                ) VALUES (
                    %(name)s, %(parent)s, 'Order Pick List', 'table_ytkc', %(idx)s, 1,
                    %(item_code)s, %(item_name)s, %(shelf)s, %(bucket)s,
                    %(so_item)s, %(farm)s,
                    %(warehouse)s, %(warehouse)s, %(stem_length)s, %(truck)s,
                    %(qty)s, %(stock_qty)s, 0, 0,
                    %(packrate)s, %(uom)s, %(conv)s,
                    %(stock_uom)s, 0,
                    %(box_id)s,
                    %(so_item)s,
                    %(ready)s, 0,
                    %(downgrade_reason)s,
                    %(available_exact_stems)s,
                    %(awaiting_transfer)s, %(transfer_priority)s
                )
            """,
				{
					"name": row_name,
					"parent": opl_name,
					"farm": alloc.get("_shelf_farm") or "",
					"idx": max_idx,
					"item_code": alloc["item_code"],
					"item_name": so_item.item_name,
					"shelf": shelf_str,
					"bucket": alloc.get("bucket_id"),
					"so_item": so_item_name,
					"item_group": so_item.item_group or "",
					"warehouse": _origin_warehouse(alloc.get("_shelf_farm"), alloc.get("warehouse")),
					"stem_length": alloc.get("stem_length") or so_item.custom_length or "",
					"truck": so_item.get("custom_truck") or "",
					"qty": qty_uom,
					"stock_qty": stems,
					"packrate": so_item.get("custom_packrate") or "",
					"uom": so_item.uom,
					"conv": conv,
					"stock_uom": so_item.stock_uom,
					"box_id": box_id,
					"sales_order": so_doc.name,
					"downgrade_reason": alloc.get("downgrade_reason") or "",
					"available_exact_stems": alloc.get("available_exact_stems") or 0,
					"awaiting_transfer": awaiting_transfer,
					"transfer_priority": ASAP if awaiting_transfer and not quality_b_opl else "",
					# still at the remote farm: ready for packing only once it arrives (arrival sets it)
					"ready": 0 if awaiting_transfer else 1,
				},
			)

		new_total = (
			frappe.db.sql(
				"SELECT COALESCE(SUM(stock_qty), 0) FROM `tabPick List Item` WHERE parent = %s", opl_name
			)[0][0]
			or 0
		)

		# Only update the running total. We no longer forcibly reset docstatus to 0
		# when an awaiting-transfer row is appended — un-submitting a previously
		# submitted OPL loses the audit trail and breaks downstream flows. If the
		# OPL was already submitted, we leave it submitted; the central helper
		# handles future state transitions.
		frappe.db.sql(
			"UPDATE `tabOrder Pick List` SET custom_total_stems = %s, modified = NOW() WHERE name = %s",
			[new_total, opl_name],
		)
		try:
			resync_submitted_guide(opl_name, so_doc)
		except Exception:
			frappe.log_error(
				title="Packing Guide resync (append path)",
				message=f"OPL: {opl_name}\n{frappe.get_traceback()}",
			)

		updated_opls.append(opl_name)

	# Ask the central helper to submit any drafts that are now fully covered.
	# Idempotent for already-submitted OPLs.
	for opl_name in updated_opls:
		try:
			_try_submit_opl_if_complete(opl_name)
		except Exception as e:
			frappe.log_error(title="OPL auto-submit (append path)", message=f"OPL: {opl_name}\n{e}")

	return updated_opls


def _fetch_shelf_for_buckets(bucket_ids, item_codes):
	"""Returns dict: (bucket_id, item_code) -> shelf_name string"""
	if not bucket_ids:
		return {}

	unique_buckets = list(set(bucket_ids))
	unique_items = list(set(item_codes))
	b_placeholders = ", ".join(["%s"] * len(unique_buckets))
	i_placeholders = ", ".join(["%s"] * len(unique_items))

	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	rows = frappe.db.sql(
		f"""
        SELECT si.bucket_id, si.variety AS item_code, si.parent AS shelf
        FROM `tabShelf Item` si
        WHERE si.bucket_id IN ({b_placeholders})
          AND si.variety IN ({i_placeholders})
    """,
		unique_buckets + unique_items,
		as_dict=True,
	)

	return {(r["bucket_id"], r["item_code"]): r["shelf"] for r in rows}


# ============================================================
# CENTRALIZED OPL SUBMISSION HELPER
# Single source of truth for "is this OPL ready to submit?"
# Called from every code path that creates or modifies an OPL.
# ============================================================
def processing_farms(sales_order, sois, location=None):
	"""{sales_order_item: the sales farm that processes it}: its planned team's sales farm (Packing Teams > Sales
	Farm), else the order's own sales farm. One order can have lines at two sales farms."""
	from upande_packhouse.api.remote_transfer.transfer_scheduling import order_hub
	from upande_packhouse.api.v2.allocation_teams import team_sales_farms

	home = team_sales_farms()
	own = _order_hub(sales_order) if planning_memo("order_hub") is not None else order_hub(sales_order)
	teams = _planned_teams(list(sois)) if sois else {}
	return {soi: home.get(teams.get(soi)) or own for soi in sois}


#: Release reasons whose confirmation was replaced by a new one for the same line: its allocated stems stay planned.
HANDED_ON = ("Revised", "Line changed")


def planned_stems(sois, delivery_passed=False):
	"""{sales_order_item: stems Allocation Planning confirmed for it}: its live confirmations and the ones
	already allocated (fulfilled, or released as allocated) -- so a line allocated part of the way still aims at
	what was planned, not at what was ordered. Lines never planned are left out. In a planning pass each line is
	read once. delivery_passed: also the plans released only because the delivery date passed (what a past day
	planned, for reporting; allocation leaves them out)."""
	sois = [s for s in sois or [] if s]
	if not sois:
		return {}
	if delivery_passed:
		return _planned_stems_read(sois, delivery_passed=True)
	memo = planning_memo("planned_stems")
	if memo is not None:
		ask = [x for x in sois if x not in memo]
		if ask:
			got = _planned_stems_read(ask)
			for x in ask:
				memo[x] = got.get(x, 0)
		return {x: memo[x] for x in sois if memo[x] > 0}
	return _planned_stems_read(sois)


def _planned_stems_read(sois, delivery_passed=False):
	released = ("Allocated", "Delivery passed") if delivery_passed else ("Allocated",)
	raw = {
		soi: flt(stems)
		for soi, stems in frappe.db.sql(
			# a confirmation revised or redone after the line changed hands its plan to the new one: what it had
			# allocated stays the line's (Update Items, then Revise: 1,774 allocated of 1,974, 2,174 more planned)
			"""SELECT sales_order_item, SUM(CASE
			        WHEN status IN %(kept)s OR (status = 'Released' AND release_reason IN %(released_whole)s) THEN stems
			        WHEN status = 'Released' AND release_reason IN %(handed_on)s THEN fulfilled_stems
			        ELSE 0 END)
			FROM `tabAllocation Confirmation`
			WHERE sales_order_item IN %(s)s
			  AND (status IN %(kept)s OR (status = 'Released' AND release_reason IN %(released)s))
			GROUP BY sales_order_item""",
			{
				"s": tuple(sois),
				"kept": (*allocation_plan.LIVE, "Fulfilled"),
				"handed_on": HANDED_ON,
				"released_whole": released,
				"released": (*released, *HANDED_ON),
			},
		)
		if flt(stems) > 0
	}
	if not raw:
		return raw
	# only complete boxes are released: a plan short of a box (48 of a 300-stem box) aims at the whole box, so
	# the line can be filled and released from the stock that is there; never more than was ordered
	lines = frappe.get_all(
		"Sales Order Item",
		filters={"name": ("in", list(raw))},
		fields=[
			"name",
			"qty",
			"stock_qty",
			"conversion_factor",
			"custom_ordered_quantity",
			"custom_number_of_boxes",
			"custom_packrate",
			"custom_packrate_mixed_box",
			"custom_mixed_box",
			"custom_mixed_bunch",
		],
	)
	for it in lines:
		boxes = cint(it.custom_number_of_boxes) or 1
		per_box = _line_capacity(it) / boxes
		# the line's own stems: custom_ordered_quantity is not updated when an order is reduced
		ordered = (
			flt(it.stock_qty)
			or flt(it.custom_ordered_quantity)
			or flt(it.qty) * (flt(it.conversion_factor) or 1)
		)
		if per_box > 0:
			whole = min(boxes, math.ceil(raw[it.name] / per_box - 1e-9)) * per_box
			raw[it.name] = max(raw[it.name], whole)
		# a plan above the order (a confirmation saved twice) never makes the line ask for more than was ordered
		if ordered > 0:
			raw[it.name] = min(raw[it.name], ordered)
	return raw


def _line_limits(so_doc, so_items, confirmed_here):
	"""{sales_order_item: most stems this location may allocate}: what Allocation Planning confirmed for it
	here, else what was ordered less what other locations confirmed for themselves."""
	all_confirmed = _get_all_confirmed_stems(so_doc.name)
	planned = planned_stems(list(so_items))
	out = {}
	for it in so_doc.items:
		if it.name not in so_items:
			continue
		ordered = flt(it.get("custom_ordered_quantity")) or flt(it.qty) * (flt(it.conversion_factor) or 1)
		here = flt(confirmed_here.get(it.name))
		if here > 0 and flt(planned.get(it.name)) > 0:
			# planned here: what Allocation Planning confirmed for it
			out[it.name] = flt(planned[it.name])
			continue
		others = flt(all_confirmed.get(it.name)) - here
		out[it.name] = max(0.0, ordered - max(0.0, others))
	return out


def _required_stems_for_so_item(so_item_name, confirmed_qty=None):
	"""Required stems = confirmed_qty if > 0, else custom_ordered_quantity,
	else qty × conversion_factor."""
	if confirmed_qty is not None and confirmed_qty > 0:
		return float(confirmed_qty)
	so_item = frappe.get_doc("Sales Order Item", so_item_name)
	if so_item.custom_ordered_quantity:
		return float(so_item.custom_ordered_quantity)
	return float((so_item.qty or 0) * (so_item.conversion_factor or 1))


def _cumulative_allocated_stems(so_item_name):
	"""SUM of all non-cancelled Bucket Allocations across the system for this SO item (in a planning pass,
	from the line allocations prefetch_orders read)."""
	memo = planning_memo("line_allocations")
	if memo is not None and so_item_name in memo:
		return sum(q for *_k, q in memo[so_item_name])
	return (
		frappe.db.sql(
			"""
        SELECT COALESCE(SUM(ba.quantity_allocated), 0)
        FROM `tabBucket Allocations` ba
        INNER JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
        WHERE ba.sales_order_item = %s
          AND (ba.cancelled = 0 OR ba.cancelled IS NULL)
    """,
			so_item_name,
		)[0][0]
		or 0
	)


def _so_item_is_fully_allocated(so_item_name, confirmed_qty=None):
	"""Cumulative coverage check. Used by the submission helper."""
	allocated = float(_cumulative_allocated_stems(so_item_name))
	required = _required_stems_for_so_item(so_item_name, confirmed_qty)
	return allocated >= required - 0.001


def opl_submit_blockers(opl):
	"""The ONE readiness check for "may this Order Pick List submit?" — every
	programmatic submit path (allocation-time, shelving-time, and the
	doctype's own before_submit backstop) calls this and this alone, so there
	is exactly one place that can ever be wrong instead of several
	independently-drifting copies.

	Takes an already-loaded Order Pick List DOCUMENT (not a name — this runs
	inside before_submit too, where the doc is in-memory and not yet
	re-fetchable in its final state). Returns a list of human-readable
	blocker strings; empty list = ready to submit.

	Deliberately ALWAYS uses the GLOBAL (all-farm) confirmed-stems total via
	_get_all_confirmed_stems, never a location-scoped one. Confirming stems
	is explicitly designed to be split across several farms/locations
	(confimSalesOrderItem lets each farm confirm part of one order line), so
	a location-scoped confirmed value can be smaller than the true total the
	order actually needs — passing that in as "required" let an OPL look
	fully allocated (allocated == that farm's own confirmed slice) while the
	order's real total was still short. Every caller used to compute and
	pass its own (location-scoped) confirmed_by_item into the submit
	decision; this function no longer accepts one, precisely to remove that
	whole class of mistake at the source.

	For mixed-box/mixed-bunch OPLs the "required" set is every SOI in the
	mix/bunch group on the parent SO — not just the SOIs already on this
	OPL — so the OPL stays in draft until the WHOLE group is allocated.
	For straight-box OPLs the required set is the SOIs currently on the OPL.
	"""
	blockers = []

	if not opl.table_ytkc:
		blockers.append("has no pick-list rows yet")
		return blockers

	awaiting = [
		loc
		for loc in opl.table_ytkc
		if (
			(loc.get("awaiting_transfer") or 0)
			or (loc.get("in_transit") or 0)
			or ((loc.get("loaded_in_trolley") or 0) and not loc.get("shelved"))
		)
		# scanned in off its trolley at the sales farm: here (issuing still waits for its shelf)
		and not loc.get("arrived_at")
	]
	if awaiting:
		blockers.append(
			"{0} bucket(s) are still in transit / not yet shelved at the sales farm ({1})".format(
				len(awaiting), ", ".join(sorted({loc.get("bucket") for loc in awaiting if loc.get("bucket")}))
			)
		)

	# Completed short (buckets not found, no replacement): what is here is the order --
	# the line's allocation no longer has to cover the rest.
	if opl.get("short_accepted"):
		return blockers

	blockers += not_found_blockers(opl)
	if blockers:
		return blockers

	global_confirmed = _get_all_confirmed_stems(opl.sales_order)

	# NOTE: Order Pick List's own fields are "mix_group"/"bunch_group" (no
	# "custom_" prefix) -- that prefix only exists on the Sales Order Item
	# side (custom_mix_group/custom_bunch_group). Reading the wrong
	# (custom_-prefixed) name here always returned None, silently defeating
	# the whole-mix/bunch-group completeness check below for every mixed-box
	# and mixed-bunch OPL ever created -- confirmed against a real OPL
	# (mix_group="1" stored correctly by create_mixed_box_picklist.py, but
	# unreadable through this same wrong name) while testing this fix.
	opl_mix_group = opl.get("mix_group")
	opl_bunch_group = opl.get("bunch_group")
	box_lines = _box_lines_of(opl) if (opl_mix_group or opl_bunch_group) else None
	if box_lines:
		# every line of the box: its mono bunches and the mixed bunches of its spec (box_groups)
		required_so_items = box_lines
	elif opl_mix_group:
		required_so_items = set(
			frappe.get_all(
				"Sales Order Item",
				filters={
					"parent": opl.sales_order,
					"custom_mix_group": opl_mix_group,
					"custom_mixed_box": 1,
				},
				pluck="name",
			)
		)
	elif opl_bunch_group:
		# Mixed-bunch OPL: the whole bunch group (every colour-line) must be
		# cumulatively allocated before the bouquet OPL may submit.
		required_so_items = set(
			frappe.get_all(
				"Sales Order Item",
				filters={
					"parent": opl.sales_order,
					"custom_bunch_group": opl_bunch_group,
					"custom_mixed_bunch": 1,
				},
				pluck="name",
			)
		)
	else:
		required_so_items = {loc.sales_order_item for loc in opl.table_ytkc if loc.sales_order_item}

	# Production Settings > Allow Partial Packing: packing starts once Start Packing From (Boxes) complete boxes
	# are allocated (1 box for an order with fewer boxes than that); what is allocated later is added to the same
	# pick list and packed as it completes boxes.
	grouped = bool(opl_mix_group or opl_bunch_group)
	if partial_packing_on() and complete_boxes(required_so_items, grouped=grouped)[
		0
	] >= partial_packing_start(required_so_items, grouped=grouped):
		return blockers

	short = []
	for so_item in required_so_items:
		confirmed = global_confirmed.get(so_item)
		allocated = _cumulative_allocated_stems(so_item)
		required = _required_stems_for_so_item(so_item, confirmed_qty=confirmed)
		if allocated < required - 0.001:
			short.append("{0} ({1:g}/{2:g} stems)".format(so_item, allocated, required))
	if short:
		blockers.append("{0} line(s) not yet fully allocated: {1}".format(len(short), "; ".join(short)))

	return blockers


def not_found_blockers(opl):
	"""A pick list with buckets marked not found (no replacement yet): a mixed box waits for the
	replacement; a single straight box goes on without them; more than one straight box goes on
	once the buckets still on this pick list fill at least one whole box. Nothing left to pack
	always waits."""
	rows = [r for r in opl.table_ytkc if r.get("bucket")]
	missing = [r for r in rows if r.get("not_found") and not r.get("issued")]
	if not missing:
		return []
	label = ", ".join(sorted({r.bucket for r in missing})) or opl.name
	here = defaultdict(float)  # this pick list's own stems per line, the not-found ones left out
	for r in rows:
		if not (r.get("not_found") and not r.get("issued")) and r.get("sales_order_item"):
			here[r.sales_order_item] += flt(r.get("stock_qty"))
	if not here:
		return [_("Bucket(s) {0} not found: nothing left to pack without them").format(label)]
	items = sorted({r.sales_order_item for r in rows if r.get("sales_order_item")})
	lines = frappe.get_all(
		"Sales Order Item",
		filters={"name": ("in", items)},
		fields=[
			"name",
			"stock_qty",
			"custom_number_of_boxes",
			"custom_packrate",
			"custom_mixed_box",
			"custom_mixed_bunch",
		],
	)
	if (
		opl.get("mix_group")
		or opl.get("bunch_group")
		or any(cint(x.custom_mixed_box) or cint(x.custom_mixed_bunch) for x in lines)
	):
		return [_("Bucket(s) {0} not found: a mixed box waits for a replacement").format(label)]
	if sum(cint(x.custom_number_of_boxes) or 1 for x in lines) <= 1:
		return []
	for x in lines:
		n = cint(x.custom_number_of_boxes) or 1
		per_box = flt(x.custom_packrate) or flt(x.stock_qty) / n
		if per_box > 0 and here[x.name] >= per_box - 1e-9:
			return []
	return [_("Bucket(s) {0} not found: no whole box can be packed without them").format(label)]


def _box_lines_of(opl):
	"""Every order line packed in the boxes this pick list carries: the boxes of its rows' lines, each with
	all its lines (mono and mixed bunches of one spec are one box)."""
	lines = frappe.get_all(
		"Sales Order Item",
		filters={"parent": opl.sales_order},
		fields=[
			"name",
			"parent",
			"custom_number_of_boxes",
			"custom_mixed_box",
			"custom_mix_group",
			"custom_mix_name",
			"custom_line",
			"custom_length",
			"custom_mixed_bunch",
			"custom_bunch_group",
		],
	)
	keys = box_keys(lines)
	mine = {keys.get(loc.sales_order_item) for loc in opl.table_ytkc if loc.sales_order_item}
	mine.discard(None)
	return {n for n, k in keys.items() if k in mine and k[0] != "line"}


def partial_packing_on():
	return bool(cint(frappe.get_cached_doc("Production Settings").get("allow_partial_packing")))


def partial_packing_start(so_items, grouped=False):
	"""Complete boxes a partly allocated pick list needs before it goes to packing: Production Settings > Start
	Packing From (Boxes), or 1 box when the order's lines have fewer boxes than that."""
	need = max(1, cint(frappe.get_cached_doc("Production Settings").get("partial_packing_min_boxes")))
	return 1 if total_boxes(so_items, grouped=grouped) < need else need


def total_boxes(so_items, grouped=False):
	"""The boxes these order lines fill: a mixed box or bunch's boxes (every line shares them), else each straight
	line's own."""
	counts = [
		cint(n) or 1
		for n in frappe.get_all(
			"Sales Order Item", filters={"name": ("in", list(so_items or []))}, pluck="custom_number_of_boxes"
		)
	]
	if not counts:
		return 0
	return max(counts) if grouped else sum(counts)


def complete_boxes(so_items, grouped=False, stems=None):
	"""(boxes, stems) that can be packed whole from what is allocated to these order lines (`stems`: {line:
	stems} to count instead, e.g. one pick list's own). A line's box holds its pack rate (the allocator's own box
	size, _line_capacity). A mixed box or bunch (`grouped`) needs every line, so it packs as many boxes as its
	scarcest line fills; straight lines each pack their own."""
	rows = frappe.get_all(
		"Sales Order Item",
		filters={"name": ("in", list(so_items or []))},
		fields=[
			"name",
			"stock_qty",
			"custom_number_of_boxes",
			"custom_packrate",
			"custom_packrate_mixed_box",
			"custom_mixed_box",
			"custom_mixed_bunch",
		],
	)
	per_line = []
	for r in rows:
		n = cint(r.custom_number_of_boxes) or 1
		rate = flt(
			r.custom_packrate_mixed_box
			if cint(r.custom_mixed_box) or cint(r.custom_mixed_bunch)
			else r.custom_packrate
		)
		mixed = cint(r.custom_mixed_box) or cint(r.custom_mixed_bunch)
		# a variety added beside another: its pack rate is its rounded share, the box holds its actual stems
		if mixed and rate and flt(r.stock_qty) > 0 and abs(rate * n - flt(r.stock_qty)) < n:
			rate = flt(r.stock_qty) / n
		per_box = rate or flt(r.stock_qty) / n
		if per_box <= 0:
			continue
		have = flt(stems.get(r.name, 0)) if stems is not None else _cumulative_allocated_stems(r.name)
		boxes = min(n, int(have / per_box + 1e-6))
		per_line.append((boxes, per_box))
	if not per_line:
		return 0, 0.0
	if grouped:
		boxes = min(b for b, _ in per_line)
		return boxes, boxes * sum(p for _, p in per_line)
	return sum(b for b, _ in per_line), sum(b * p for b, p in per_line)


def _try_submit_opl_if_complete(opl_name, confirmed_by_item=None):
	"""Promote a draft OPL to submitted iff opl_submit_blockers finds nothing
	blocking. Idempotent — safe to call repeatedly.

	`confirmed_by_item` is accepted for backward compatibility with existing
	call sites but is IGNORED — see opl_submit_blockers's docstring for why
	the submit decision always recomputes confirmed stems globally instead
	of trusting a caller-supplied (possibly location-scoped) map.

	Returns: True if submitted (or already submitted), False if left as draft.
	"""
	if not opl_name:
		return False

	opl = frappe.get_doc("Order Pick List", opl_name)

	if opl.docstatus == 1:
		return True
	if opl.docstatus == 2:
		return False

	if opl_submit_blockers(opl):
		return False

	opl.flags.ignore_permissions = True
	# This module's check passed (it is the original's plus Allow Partial Packing); the doctype's
	# before_submit backstop runs the original Sales Allocation's, which knows no partial packing.
	opl.flags.ignore_opl_submit_checks = True
	opl.submit()
	return True


def _check_fully_allocated(so_item_name, added_qty, confirmed_qty=None):
	"""Check if a SO item is fully allocated."""
	if confirmed_qty is not None:
		required = confirmed_qty
	else:
		so_item = frappe.get_doc("Sales Order Item", so_item_name)
		required = so_item.custom_ordered_quantity or (so_item.qty * (so_item.conversion_factor or 1))

	allocated = (
		frappe.db.sql(
			"""
        SELECT COALESCE(SUM(ba.quantity_allocated), 0)
        FROM `tabBucket Allocations` ba
        INNER JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
        WHERE ba.sales_order_item = %s
          AND (ba.cancelled = 0 OR ba.cancelled IS NULL)
    """,
			so_item_name,
		)[0][0]
		or 0
	)

	return (allocated + added_qty) >= required - 0.001


def _update_existing_pick_list(
	opl_name, new_allocations, so_doc, submit_if_complete=None, location=None, confirmed_by_item=None
):
	# submit_if_complete is retained for backward-compat but ignored.
	# The central helper now decides submission based on cumulative coverage.
	opl = frappe.get_doc("Order Pick List", opl_name)
	if opl.docstatus != 0:
		frappe.throw(f"Cannot update submitted Pick List {opl_name}")

	alloc_bucket_ids = [a.get("bucket_id") for a in new_allocations if a.get("bucket_id")]
	alloc_item_codes = [a["item_code"] for a in new_allocations]
	shelf_lookup = _fetch_shelf_for_buckets(alloc_bucket_ids, alloc_item_codes)

	pieces = []
	for so_item_name in dict.fromkeys(a["sales_order_item"] for a in new_allocations):
		so_item = next((i for i in so_doc.items if i.name == so_item_name), None)
		if not so_item:
			continue
		line_rows = [loc for loc in opl.table_ytkc if loc.sales_order_item == so_item_name]
		new = [a for a in new_allocations if a["sales_order_item"] == so_item_name]
		pieces += [(so_item, *p) for p in _box_pieces(so_item, line_rows, new, opl_name)]

	for so_item, alloc, stems, box_id in pieces:
		conv = so_item.conversion_factor or 1
		qty_uom = stems / conv if conv > 0 else stems

		shelf_str = shelf_lookup.get((alloc.get("bucket_id"), alloc["item_code"]), "")
		is_sales_shelf = alloc.get("_is_sales_shelf", 1)

		opl.append(
			"table_ytkc",
			{
				"item_code": alloc["item_code"],
				"bucket": alloc.get("bucket_id"),
				"custom_sale_order_item": so_item.name,
				"item_name": so_item.item_name,
				"stock_uom": so_item.stock_uom,
				"uom": so_item.uom,
				"qty": qty_uom,
				"stock_qty": stems,
				"conversion_factor": conv,
				"source_warehouse": _origin_warehouse(alloc.get("_shelf_farm"), alloc.get("warehouse")),
				"origin_warehouse": _origin_warehouse(alloc.get("_shelf_farm"), alloc.get("warehouse")),
				"sales_order_item": so_item.name,
				"stem_length": alloc.get("stem_length") or so_item.custom_length,
				"custom_box_id": box_id,
				"shelf": shelf_str,
				"farm": alloc.get("_shelf_farm") or "",
				"downgrade_reason": alloc.get("downgrade_reason") or "",
				"available_stems_of_exact_length": alloc.get("available_exact_stems") or 0,
				"awaiting_transfer": 0 if is_sales_shelf else 1,
				# A remote bucket is not ready for packing until it is shelved at the hub.
				"custom_ready_for_packing": 1 if is_sales_shelf else 0,
			},
		)

	total_stems = sum(loc.stock_qty for loc in opl.table_ytkc)
	opl.custom_total_stems = total_stems
	opl.save(ignore_permissions=True)

	# Central helper checks cumulative coverage across all OPLs/sessions and
	# promotes to submitted if every represented SO item is fully allocated.
	try:
		_try_submit_opl_if_complete(opl.name, confirmed_by_item=confirmed_by_item)
	except Exception as e:
		frappe.log_error(title="OPL auto-submit (update path)", message=f"OPL: {opl.name}\n{e}")

	return opl.name


# ============================================================
# UNALLOCATE
# UPDATED: Clear in_transit when unallocating
# ============================================================
@frappe.whitelist(methods=["POST"])
def unallocate_bucket_from_opl(sales_order_item: str, bucket_id: str, stem_length: str | None = None):
	frappe.db.begin()

	try:
		so_item = frappe.db.get_value(
			"Sales Order Item",
			sales_order_item,
			["parent", "item_code", "qty", "conversion_factor", "custom_length"],
			as_dict=True,
		)
		if not so_item:
			frappe.throw(_("Invalid sales order item"))

		sales_order = so_item.parent
		item_code = so_item.item_code

		# ── An issued line cannot be unallocated ────────────────────────────
		# Issuing physically takes the stems out of the bucket: the shelf row is
		# decremented and the stems are already on their way to the packhouse.
		# Cancelling the allocation now would reverse the ledger and drop the row
		# while nothing puts those stems back on the shelf, leaving them real in
		# the ERP but invisible to this page forever. Undo the issue first.
		issued_row = frappe.db.sql(
			"""
			SELECT ba.name
			FROM `tabBucket Allocations` ba
			INNER JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
			WHERE bas.bucket_id = %(bucket)s
			  AND ba.sales_order_item = %(soi)s
			  AND ba.cancelled = 0
			  AND ba.issued = 1
			LIMIT 1
			""",
			{"bucket": bucket_id, "soi": sales_order_item},
		)
		if issued_row:
			frappe.throw(
				_(
					"Bucket {0} has already been issued for this line — its stems have left "
					"the shelf, so the allocation can no longer be cancelled here."
				).format(bucket_id)
			)

		# ── Once on a pick list, the page cannot take it back ───────────────
		# Released stems are the team's to pack: from Sales Allocation they stay allocated once the pick list
		# exists, draft or submitted. Cancelling the pick list, a substitution and the stale release still free
		# them (they call this from the server, not as the page's own request).
		if (frappe.form_dict.get("cmd") or "").endswith(".unallocate_bucket_from_opl"):
			on_opl = frappe.db.sql(
				"""SELECT opl.name FROM `tabPick List Item` pli
				   JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
				   WHERE pli.parenttype = 'Order Pick List' AND opl.docstatus < 2
				     AND pli.sales_order_item = %(soi)s AND pli.bucket = %(bucket)s
				   LIMIT 1""",
				{"soi": sales_order_item, "bucket": bucket_id},
			)
			if on_opl:
				frappe.throw(
					_("Bucket {0} is on pick list {1}: it stays allocated to this line.").format(
						bucket_id, on_opl[0][0]
					)
				)

		# ── Put the stems back on the shelf ledger-wise: cancel the transfers
		#    that moved them into the Sold warehouse for this line. ──
		reversed_entries = stock_movement.reverse_allocation_movement(
			sales_order_item, bucket_id=bucket_id, item_code=item_code
		)

		# A bucket can hold this SAME variety at more than one stem length (see
		# the shelf_map comment in _allocate_stock_with_buckets_impl), so there
		# can be more than one Bucket Allocation Status row for (bucket_id,
		# item_code) -- one per length. Without a length to disambiguate,
		# get_value would grab an arbitrary one of them, unallocating the
		# wrong length's BAS row (or silently touching nothing while leaving
		# the real one untouched).
		#
		# Prefer the caller-supplied stem_length (the UI now sends the exact
		# batch's length the Unallocate button was clicked on). Fall back to
		# whichever BAS actually references this SO item's allocation, then to
		# the SO item's own length, for older callers that don't pass one.
		bas_name = None
		if stem_length is not None:
			bas_name = frappe.db.get_value(
				"Bucket Allocation Status",
				{"bucket_id": bucket_id, "item_code": item_code, "stem_length": stem_length or ""},
				"name",
			)

		if not bas_name:
			bas_candidates = frappe.get_all(
				"Bucket Allocation Status",
				filters={"bucket_id": bucket_id, "item_code": item_code},
				pluck="name",
			)
			for candidate in bas_candidates:
				if frappe.db.exists(
					"Bucket Allocations",
					{"parent": candidate, "sales_order_item": sales_order_item, "cancelled": 0},
				):
					bas_name = candidate
					break
			if not bas_name and len(bas_candidates) == 1:
				bas_name = bas_candidates[0]
			elif not bas_name and bas_candidates:
				bas_name = frappe.db.get_value(
					"Bucket Allocation Status",
					{
						"bucket_id": bucket_id,
						"item_code": item_code,
						"stem_length": so_item.custom_length or "",
					},
					"name",
				)

		bas_updated = False
		if bas_name:
			bas = frappe.get_doc("Bucket Allocation Status", bas_name, for_update=True)
			cancelled_any = False
			for row in bas.bucket_allocations:
				if row.sales_order_item == sales_order_item and not row.cancelled:
					row.cancelled = 1
					row.db_update()
					cancelled_any = True

			if cancelled_any:
				non_cancelled = recompute_bas_quantities(bas)

				# ── CLEAR IN_TRANSIT if no more allocations ──
				if not non_cancelled:
					bas.in_transit = 0

				bas.flags.ignore_validate = True
				bas.flags.ignore_mandatory = True
				bas.flags.ignore_permissions = True
				bas.save(ignore_permissions=True)
				bas_updated = True
				# the line's confirmations get these stems back: still "Fulfilled", they held it as planned
				allocation_plan.resync_fulfilment(sales_order_item)

		opls = frappe.get_all("Order Pick List", filters={"sales_order": sales_order}, pluck="name")
		removed_from_opls = []
		opls_deleted = []

		for opl_name in opls:
			rows = frappe.db.sql(
				"""
                SELECT name FROM `tabPick List Item`
                WHERE parent = %s AND sales_order_item = %s AND bucket = %s
            """,
				[opl_name, sales_order_item, bucket_id],
				as_dict=True,
			)

			if not rows:
				continue

			for row in rows:
				frappe.db.sql("DELETE FROM `tabPick List Item` WHERE name = %s", row.name)

			removed_from_opls.append(opl_name)

		for opl_name in removed_from_opls:
			remaining_count = (
				frappe.db.sql("SELECT COUNT(*) FROM `tabPick List Item` WHERE parent = %s", opl_name)[0][0]
				or 0
			)

			if remaining_count == 0:
				_force_delete_opl(opl_name)
				opls_deleted.append(opl_name)
			else:
				_reindex_opl_rows(opl_name)
				new_total = (
					frappe.db.sql(
						"SELECT COALESCE(SUM(stock_qty), 0) FROM `tabPick List Item` WHERE parent = %s",
						opl_name,
					)[0][0]
					or 0
				)
				frappe.db.sql(
					"UPDATE `tabOrder Pick List` SET custom_total_stems = %s, modified = NOW() WHERE name = %s",
					[new_total, opl_name],
				)

		remaining_allocated = (
			frappe.db.sql(
				"""
            SELECT COALESCE(SUM(ba.quantity_allocated), 0)
            FROM `tabBucket Allocations` ba
            INNER JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
            WHERE ba.sales_order_item = %s AND ba.cancelled = 0
        """,
				sales_order_item,
			)[0][0]
			or 0
		)

		fully_unallocated = remaining_allocated == 0

		if fully_unallocated:
			frappe.db.set_value(
				"Sales Order Item",
				sales_order_item,
				{"custom_fully_allocated": 0, "custom_stock_available": 0, "custom_opl": None},
				update_modified=False,
			)
		else:
			frappe.db.set_value(
				"Sales Order Item",
				sales_order_item,
				{"custom_fully_allocated": 1 if _so_item_is_fully_allocated(sales_order_item) else 0},
				update_modified=False,
			)

		any_allocated = (
			frappe.db.sql(
				"""
            SELECT COUNT(*) FROM `tabSales Order Item`
            WHERE parent = %s AND custom_fully_allocated = 1
        """,
				sales_order,
			)[0][0]
			or 0
		)

		if any_allocated == 0:
			# `Sales Order.custom_stock_allocated` is a Custom Field owned by
			# upande_harvest / upande_kaitet, so the column is simply absent on a
			# site that runs the packhouse app alone — writing it blind raised
			# (1054, "Unknown column 'custom_stock_allocated' in 'SET'") and threw
			# the whole unallocation away. It is a display flag: never let it
			# block the unlink.
			try:
				if frappe.db.has_column("Sales Order", "custom_stock_allocated"):
					frappe.db.set_value(
						"Sales Order", sales_order, "custom_stock_allocated", 0, update_modified=False
					)
			except Exception:
				frappe.log_error("Could not clear Sales Order.custom_stock_allocated", frappe.get_traceback())

		from upande_packhouse.allocation_log import log

		log(
			"Bucket unallocated",
			"Bucket {0} taken off the line ({1} still allocated){2}".format(
				bucket_id,
				int(flt(remaining_allocated)) if remaining_allocated is not None else 0,
				"; pick list(s) " + ", ".join(str(o) for o in removed_from_opls) if removed_from_opls else "",
			),
			sales_order_item=sales_order_item,
			bucket_id=bucket_id,
			stems_after=remaining_allocated,
		)
		# one of several buckets a substitution releases together: saved with the others, not on its own
		if not frappe.flags.get("sa2_one_commit"):
			frappe.db.commit()

		return {
			"success": True,
			"message": "Unallocated successfully",
			"removed_from_opls": removed_from_opls,
			"opls_deleted": opls_deleted,
			"bas_updated": bas_updated,
			"remaining_allocated": remaining_allocated,
			"so_flags_reset": fully_unallocated,
			"stock_entries_cancelled": reversed_entries,
		}

	except Exception as e:
		frappe.db.rollback()
		frappe.log_error("Unallocation Failed", frappe.get_traceback())
		return {"success": False, "message": f"Unallocation failed and was rolled back: {e!s}"}


# ============================================================
# REPLACE A REQUESTED BUCKET
# A remote farm cannot find an allocated bucket in its cold room: swap it for
# another shelved bucket of the same variety + stem length from the same farm,
# carry the allocation (BAS), the OPL rows and the Sold-leg stock across.
# ============================================================
def _order_length(anchor):
	"""The length the anchor's ORDER LINE asks for (Sales Order Item.custom_length).

	A pick row keeps its bucket's own length -- longer than the order on a downgrade --
	so a replacement is measured against the order line, not against the bucket it
	replaces: a downgraded 72cm row on a 62cm line takes any bucket of 62cm or longer,
	the order's own length first."""
	if anchor.get("order_length"):
		return anchor.order_length
	soi = anchor.get("sales_order_item")
	if not soi and anchor.get("name"):
		soi = frappe.db.get_value("Pick List Item", anchor.name, "sales_order_item")
	length = frappe.db.get_value("Sales Order Item", soi, "custom_length") if soi else None
	return length or anchor.get("stem_length") or ""


def _requested_bucket_rows(pick_list_item, allow_shelved=False, allow_left=False, farm=None):
	"""Every OPL row that holds the same physical bucket as `pick_list_item`
	(an OPL has one row per box, so one bucket can span several rows).

	`allow_shelved` is for issuing (api/offline_issue.py): a bucket that was
	transferred and shelved at the packhouse is replaced there, from the farm it
	is shelved at now. Remote transfers leave it off -- a shelved bucket has
	left their cold room.

	`allow_left` is offline issuing's too: a remote-transfer bucket that left its
	farm (on a trolley or truck) and never turned up can still be replaced. `farm`
	is where the replacement comes from -- the station issuing it -- in place of
	the farm the missing bucket was shelved at."""
	anchor = frappe.db.get_value(
		"Pick List Item",
		pick_list_item,
		[
			"name",
			"parent",
			"parenttype",
			"bucket",
			"item_code",
			"stem_length",
			"shelf",
			"farm",
			"sales_order_item",
		],
		as_dict=True,
	)
	if not anchor or anchor.parenttype != "Order Pick List" or not anchor.bucket:
		frappe.throw(_("Pick List Item {0} is not a bucket on an Order Pick List.").format(pick_list_item))
	anchor["order_length"] = _order_length(anchor)

	rows = frappe.get_all(
		"Pick List Item",
		filters={"parent": anchor.parent, "parenttype": "Order Pick List", "bucket": anchor.bucket},
		fields=[
			"name",
			"item_code",
			"stem_length",
			"stock_qty",
			"sales_order_item",
			"source_warehouse",
			"warehouse",
			"shelf",
			"farm",
			"loaded_in_trolley",
			"in_transit",
			"shelved",
			"issued",
			"awaiting_transfer",
			"creation",
			"transit_truck",
			*(["loaded_on_truck"] if frappe.db.has_column("Pick List Item", "loaded_on_truck") else []),
		],
	)
	for r in rows:
		if (r.item_code, r.stem_length or "") != (anchor.item_code, anchor.stem_length or ""):
			frappe.throw(
				_(
					"Bucket {0} carries more than one variety/length on {1}; replace it from the allocation page."
				).format(anchor.bucket, anchor.parent)
			)
		moved = (
			"issued"
			if cint(r.issued)
			else "shelved"
			if cint(r.shelved) and not allow_shelved
			else "in_transit"
			if (cint(r.in_transit) or cint(r.loaded_on_truck) or _transfer_truck(r.transit_truck))
			and not allow_left
			else "loaded_in_trolley"
			if cint(r.loaded_in_trolley) and not allow_left
			else None
		)
		if moved:
			# Raised without a msgprint: every caller turns it into its own reply (info
			# in Bucket Requests, a refusal in issuing), so no stray dialog rides along.
			exc = BucketMovedOn(_bucket_whereabouts(anchor, r, moved))
			exc.moved = moved  # issued / shelved / in_transit / loaded_in_trolley
			raise exc

	# The missing bucket's shelf decides the farm: the replacement must sit in the same cold room.
	shelf = anchor.shelf
	if allow_shelved:
		# Where the bucket is shelved now, not where it was picked from.
		shelf = frappe.db.get_value("Shelf Item", {"bucket_id": anchor.bucket}, "parent") or shelf
	farm = farm or (frappe.db.get_value("Shelf", shelf, "farm") if shelf else None) or anchor.farm
	if not farm:
		frappe.throw(_("Cannot tell which farm bucket {0} was allocated from.").format(anchor.bucket))
	return anchor, rows, farm


def _transfer_truck(truck):
	"""`truck` when it names a remote-transfer truck (an internal Vehicle). transit_truck
	is the transfer truck only; the order's own truck (Sales Order custom_truck) is freight
	logistics and is never written there -- rows from before that still carry it."""
	if not truck:
		return None
	return truck if frappe.db.get_value("Vehicle", truck, "custom_dispatch_truck") == 0 else None


class BucketMovedOn(frappe.ValidationError):
	"""The requested bucket is not missing: it is on a trolley / truck, shelved or issued."""


def _bucket_whereabouts(anchor, row, state):
	"""Why a requested bucket cannot be replaced, told as where it is now: it is
	not missing, it moved on (trolley, truck, shelf at the packhouse, issued)."""
	stages = {
		"issued": ("Issued",),
		"shelved": ("Shelved at sales farm", "Shelved at remote farm"),
		"in_transit": ("Loaded on truck", "Left the farm"),
		"loaded_in_trolley": ("Loaded on truck", "Loaded in trolley"),
	}
	event = frappe.get_all(
		"Bucket Transfer Event",
		filters={"bucket": anchor.bucket, "stage": ["in", stages[state]], "creation": [">=", row.creation]},
		fields=["stage", "user", "event_time", "farm", "shelf", "vehicle", "trip"],
		order_by="event_time desc",
		limit=1,
	)
	event = event[0] if event else frappe._dict()
	who = frappe.db.get_value("User", event.user, "full_name") if event.user else None
	when = frappe.utils.format_datetime(event.event_time, "dd MMM HH:mm") if event.event_time else None
	by = " by {0}".format(who) if who else ""
	at = " at {0}".format(when) if when else ""
	label = "{0} ({1} {2})".format(anchor.bucket, anchor.item_code, anchor.stem_length or "").replace(
		" )", ")"
	)

	if state == "issued":
		msg = _("Bucket {0} was already issued to the packhouse{1}{2}.").format(label, by, at)
	elif state == "shelved":
		from upande_packhouse.api.remote_transfer.transfer_scheduling import transfer_hub

		msg = _("Bucket {0} is already shelved at {1}{2}{3}{4}.").format(
			label,
			event.farm or transfer_hub(required=False) or row.farm or "",
			" on {0}".format(event.shelf) if event.shelf else "",
			by,
			at,
		)
	elif state == "in_transit" or event.stage == "Loaded on truck":
		msg = _("Bucket {0} is on {1}{2}, loaded{3}{4}{5}.").format(
			label,
			_("truck {0}").format(event.vehicle or _transfer_truck(row.transit_truck))
			if (event.vehicle or _transfer_truck(row.transit_truck))
			else _("a truck"),
			" ({0})".format(event.trip) if event.trip else "",
			" at {0}".format(row.farm) if row.farm else "",
			by,
			at,
		)
	else:
		msg = _("Bucket {0} is already added to the trolley at {1}{2}{3} for {4}.").format(
			label, row.farm or _("the farm"), by, at, anchor.parent
		)
	return msg + " " + _("It is not missing.")


def _length_cm(value):
	"""'52cm' / '52' -> 52.0; anything unparseable -> None."""
	digits = "".join(ch for ch in str(value or "") if ch.isdigit() or ch == ".")
	try:
		return float(digits) if digits else None
	except ValueError:
		return None


def _replacement_candidates(anchor, farm, needed, limit=1):
	"""Unallocated shelved buckets of the same variety at the same farm, at the
	allocation's stem length or longer, holding at least `needed` stems.

	Same length first, then the nearest longer length, oldest harvest first.
	A bucket with ANY outstanding allocation (any variety or length) is never
	offered: replacing must not take stems another order is counting on.
	"""
	from upande_packhouse import quality_b

	# a Quality B pick list is replaced from Grade B buckets only
	if quality_b.is_quality_b_opl(anchor.get("parent")):
		return quality_b.replacement_candidates(anchor, farm, needed, limit=limit)
	config = _get_production_config()
	discard_age = variety_discard_ages([anchor.item_code], config["discard_age"])[anchor.item_code]
	max_age = flt(config.get("farm_config", {}).get(farm, {}).get("max_allocation_age") or discard_age)
	# The order line's length, not the replaced bucket's: a replacement obeys the order.
	order_length = _order_length(anchor)
	min_cm = _length_cm(order_length)
	taken = set(
		frappe.get_all(
			"Pick List Item",
			filters={"parent": anchor.parent, "parenttype": "Order Pick List"},
			pluck="bucket",
		)
	)

	# `Shelf Item.harvest_date` is packhouse-only; older shelf schemas only have date_added.
	harvest_expr = (
		"COALESCE(si.harvest_date, si.date_added)"
		if frappe.db.has_column("Shelf Item", "harvest_date")
		else "si.date_added"
	)
	# nosemgrep: frappe-sql-format-injection -- the holes are fixed SQL fragments; every value is bound
	rows = frappe.db.sql(
		f"""
		SELECT si.name AS shelf_item, si.parent AS shelf, si.bucket_id, si.variety,
		       si.stem_length, si.stem_qty, si.warehouse,
		       {harvest_expr} AS harvest_date,
		       (SELECT COALESCE(SUM(b.allocated_quantity), 0) FROM `tabBucket Allocation Status` b
		         WHERE b.bucket_id = si.bucket_id) AS allocated_qty,
		       (SELECT COALESCE(MAX(b.in_transit), 0) FROM `tabBucket Allocation Status` b
		         WHERE b.bucket_id = si.bucket_id AND b.allocated_quantity > %(tol)s) AS in_transit,
		       (SELECT COUNT(*) FROM `tabPick List Item` p
		         WHERE p.bucket = si.bucket_id AND p.parenttype = 'Order Pick List'
		           AND COALESCE(p.shelved, 0) = 0 AND COALESCE(p.issued, 0) = 0
		           AND NOT EXISTS (SELECT 1 FROM `tabStock Entry` h
		             WHERE h.stock_entry_type = 'Harvesting' AND h.docstatus != 2
		               AND h.custom_bucket_id = si.bucket_id AND h.creation > p.creation)) AS open_picks
		FROM `tabShelf Item` si
		INNER JOIN `tabShelf` s ON s.name = si.parent
		WHERE si.variety = %(item)s
		  AND s.farm = %(farm)s
		  AND si.bucket_id != %(old)s
		  {DISCARD_EXCLUSION}
		ORDER BY harvest_date ASC, si.date_added ASC
		LIMIT 500
		""",
		{"item": anchor.item_code, "farm": farm, "old": anchor.bucket, "tol": stock_movement.QTY_TOLERANCE},
		as_dict=True,
	)

	today = frappe.utils.nowdate()
	out = []
	for r in rows:
		if r.bucket_id in taken or cint(r.in_transit) or cint(r.open_picks):
			continue
		if flt(r.allocated_qty) > stock_movement.QTY_TOLERANCE:
			continue
		# Grade B stock replaces only on a Quality B pick list
		if " Grade B - " in (r.warehouse or ""):
			continue
		cm = _length_cm(r.stem_length)
		if min_cm is not None and (cm is None or cm < min_cm):
			continue
		if min_cm is None and (r.stem_length or "") != (order_length or ""):
			continue
		if flt(r.stem_qty) + stock_movement.QTY_TOLERANCE < needed:
			continue
		if r.harvest_date:
			age = frappe.utils.date_diff(today, str(r.harvest_date)[:10])
			if age >= discard_age or age > max_age:
				continue
		r["available_qty"] = flt(r.stem_qty)
		r["length_cm"] = cm
		out.append(r)
	# Same length first, then the nearest longer; the SQL order keeps FIFO within a length.
	out.sort(key=lambda r: (r.length_cm is None, (r.length_cm or 0) - (min_cm or 0)))
	return out[:limit]


def _no_replacement_message(anchor, farm, needed):
	return _("No unallocated {0} bucket of {1} or longer at {2} holds {3} stems.").format(
		anchor.item_code, _order_length(anchor), farm, int(needed)
	)


def _bucket_ledger(bucket_ids, item_code):
	"""Net stems of `item_code` per (bucket, warehouse), and per (bucket, SO item,
	warehouse) for the order-stamped legs, from the buckets' own Stock Entries.

	The entries that mention the buckets are joined as a derived table: written
	as `se.name IN (... UNION ...)` the lookup runs as a dependent subquery over
	the item's whole ledger (~20s a read on kaitet).

	Bucket IDs are reused containers, so only each bucket's current cycle counts:
	its entries from the day of its latest Harvesting on. An earlier cycle of the same variety
	can leave a balance behind (e.g. stems sold from the cold store after they went
	to quarantine), which would cancel out the stems the bucket holds now."""
	buckets = tuple(bucket_ids)
	if stock_movement.line_has_bucket():
		bucket = "COALESCE(sed.custom_bucket_id, se.custom_bucket_id)"
		mentions = """SELECT parent AS name FROM `tabStock Entry Detail` WHERE custom_bucket_id IN %(buckets)s
			UNION SELECT name FROM `tabStock Entry` WHERE custom_bucket_id IN %(buckets)s"""
	else:
		bucket = "se.custom_bucket_id"
		mentions = "SELECT name FROM `tabStock Entry` WHERE custom_bucket_id IN %(buckets)s"
	# nosemgrep: frappe-sql-format-injection -- the holes are fixed SQL fragments; every value is bound
	lines = frappe.db.sql(
		f"""
		SELECT {bucket} AS bucket, se.custom_issued_to AS so_item,
		       sed.s_warehouse, sed.t_warehouse, sed.qty,
		       se.posting_date AS posted
		FROM ({mentions}) m
		JOIN `tabStock Entry` se ON se.name = m.name
		JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.docstatus = 1 AND sed.item_code = %(item)s
		""",
		{"buckets": buckets, "item": item_code},
		as_dict=True,
	)
	# The bucket IDs as asked for, whatever case an entry stored them in.
	asked = {str(b).upper(): b for b in buckets}
	# Each bucket's latest harvest day, of any variety: where its current cycle starts
	# (by day -- a receipt is sometimes posted a little before its harvest).
	# nosemgrep: frappe-sql-format-injection -- the holes are fixed SQL fragments; every value is bound
	harvests = frappe.db.sql(
		f"""
		SELECT UPPER({bucket}), MAX(se.posting_date)
		FROM ({mentions}) m
		JOIN `tabStock Entry` se ON se.name = m.name
		JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.docstatus = 1 AND se.stock_entry_type = 'Harvesting'
		GROUP BY UPPER({bucket})
		""",
		{"buckets": buckets},
	)
	cycle = dict(harvests)
	held, sold = {}, {}
	for line in lines:
		key = str(line.bucket or "").upper()
		if key not in asked or (cycle.get(key) and line.posted < cycle[key]):
			continue
		line.bucket = asked[key]
		for warehouse, sign in ((line.t_warehouse, 1), (line.s_warehouse, -1)):
			if not warehouse:
				continue
			held[(line.bucket, warehouse)] = held.get((line.bucket, warehouse), 0) + sign * flt(line.qty)
			if line.so_item:
				key = (line.bucket, line.so_item, warehouse)
				sold[key] = sold.get(key, 0) + sign * flt(line.qty)
	return held, sold


def _post_bucket_swap(
	*, source, target, item_code, lines, farm, business_unit, stem_length, so_item, opl, remarks
):
	"""One Sold-leg Stock Entry that trades buckets for an order: each line
	carries its own warehouses, so the replacement moves in and the missing
	bucket moves out in the same entry."""
	company = frappe.db.get_value("Warehouse", source, "company")
	cost_center = frappe.db.get_value(
		"Warehouse", source, "custom_cost_center"
	) or stock_movement.default_cost_center(company)
	if not cost_center:
		frappe.throw(f"Please contact your IT administrator to add the cost center for warehouse {source}")

	se = frappe.new_doc("Stock Entry")
	se.update(
		{
			"stock_entry_type": stock_movement.TYPE_TO_SOLD,
			"purpose": frappe.db.get_value("Stock Entry Type", stock_movement.TYPE_TO_SOLD, "purpose")
			or "Material Transfer",
			"company": company,
			"posting_date": frappe.utils.nowdate(),
			"posting_time": frappe.utils.nowtime(),
			"set_posting_time": 1,
			"from_warehouse": source,
			"to_warehouse": target,
			"farm": farm,
			"business_unit": business_unit,
			"custom_stem_length": stem_length,
			"custom_issued_to": so_item,
			"custom_opl_scanned": opl,
			"remarks": remarks,
			"cost_center": cost_center,
		}
	)
	for line in lines:
		se.append(
			"items",
			{
				"item_code": item_code,
				"qty": flt(line["qty"]),
				"s_warehouse": line["from"],
				"t_warehouse": line["to"],
				"farm": farm,
				"business_unit": business_unit,
				"custom_stem_length": line["stem_length"],
				"custom_bucket_id": line["bucket_id"],
				"cost_center": cost_center,
				"allow_zero_valuation_rate": 1,
			},
		)
	se.insert(ignore_permissions=True)
	se.submit()
	return se.name


def _clear_shelf_item(shelf_item, shelf, reason):
	"""Take one bucket row off its shelf, closing its Shelving Log like the issue flow does."""
	log = frappe.db.get_value("Shelving Log", {"shelf_item": shelf_item, "reason": "Shelved"}, "name")
	if log:
		frappe.db.set_value(
			"Shelving Log", log, {"reason": reason, "removed_on": now_datetime()}, update_modified=False
		)
	frappe.delete_doc("Shelf Item", shelf_item, force=1, ignore_permissions=True)
	frappe.db.set_value("Shelf", shelf, "modified", frappe.utils.now())


def _in_stock(anchor, farm, candidates, needed):
	"""The candidates holding `needed` stems in the ledger where the swap takes them from
	(their farm's store, or a later position of their route) -- the same test as the swap."""
	if not candidates:
		return candidates
	sales_order = frappe.db.get_value("Order Pick List", anchor.parent, "sales_order")
	if not sales_order:
		return candidates
	business_unit = stock_movement.business_unit_of(frappe.get_doc("Sales Order", sales_order))
	from upande_packhouse.api.remote_transfer.transfer_scheduling import order_hub

	to_hub = order_hub(sales_order) or None
	held, _sold = _bucket_ledger([c.bucket_id for c in candidates], anchor.item_code)
	out = []
	for c in candidates:
		warehouse = stock_movement.holding_warehouse(c.warehouse, farm, business_unit, to_hub)
		route = stock_movement.resolve_route(warehouse, business_unit, to_farm=to_hub) if warehouse else []
		positions = [warehouse] + [hop["to"] for hop in route if not hop["terminal"]]
		if any(
			held.get((c.bucket_id, wh), 0) + stock_movement.QTY_TOLERANCE >= needed for wh in positions
		) or _ledger_home(held, c.bucket_id, needed):
			out.append(c)
	return out


def _ledger_home(held, bucket_id, needed):
	"""The receiving store the ledger holds `needed` of the bucket's stems in, when they were never moved to the
	farm it is shelved at (received at Kapkolia, shelved at Chepsito): the stock is taken from there."""
	return next(
		(
			wh
			for (b, wh), qty in sorted(held.items(), key=lambda kv: -kv[1])
			if b == bucket_id
			and wh
			and "receiving" in wh.lower()
			and qty + stock_movement.QTY_TOLERANCE >= needed
		),
		None,
	)


@frappe.whitelist()
def find_requested_bucket_replacement(pick_list_item: str, limit: int = 20, farm: str | None = None):
	"""The buckets `replace_requested_bucket` could swap in, without changing
	anything: best match first (same length, then nearest longer; oldest
	harvest first). The top-level fields describe the best match, as before;
	`candidates` lists up to `limit` so the operator can pick a different one --
	replace_requested_bucket accepts any of them as `new_bucket_id`."""
	# `farm`: the operator's station -- replacements only ever come from there.
	anchor, rows, farm = _requested_bucket_rows(pick_list_item, farm=farm or None)
	needed = sum(flt(r.stock_qty) for r in rows)
	found = _replacement_candidates(anchor, farm, needed, limit=100)
	# Only buckets whose stems are in stock: replace_requested_bucket refuses the rest
	# ("has no N stems in stock"), after the operator already picked one.
	found = _in_stock(anchor, farm, found, needed)[: max(1, min(int(limit or 20), 100))]
	if not found:
		return {
			"found": False,
			"message": _no_replacement_message(anchor, farm, needed),
		}

	def describe(c):
		return {
			"new_bucket": c.bucket_id,
			"shelf": c.shelf,
			"variety": c.variety,
			"stem_length": c.stem_length,
			"available_qty": c.available_qty,
			"harvest_date": str(c.harvest_date)[:10] if c.harvest_date else None,
		}

	return {
		"found": True,
		"old_bucket": anchor.bucket,
		"needed_qty": needed,
		**describe(found[0]),
		"candidates": [describe(c) for c in found],
	}


# The Bucket Requests app gives up on a request after 30s, while a blocked query
# waits innodb_lock_wait_timeout (50s) -- so a swap stuck behind another stock
# posting reached the operator as a bare "network error". Cap the wait per attempt
# and retry the whole swap (it rolls back cleanly) a few times inside that budget.
REPLACE_LOCK_WAIT_S = 6
REPLACE_ATTEMPTS = 3


@frappe.whitelist(methods=["POST"])
def replace_requested_bucket(
	pick_list_item: str,
	new_bucket_id: str | None = None,
	reason: str | None = None,
	notes: str | None = None,
	keep_old_on_shelf: bool = False,
	farm: str | None = None,
):
	"""Swap a missing requested bucket for a matching one from the same farm (`farm`:
	the operator's station, when sent),
	retrying when the swap loses a lock race (see REPLACE_LOCK_WAIT_S). `reason`
	(Missing / Damaged / Wrong variety / Other) and `notes` go on the Bucket
	Replacement record. `keep_old_on_shelf`: the old bucket is there, just
	mislabelled -- it stays on its shelf for its record to be corrected."""
	import time

	previous = frappe.db.sql("SELECT @@SESSION.innodb_lock_wait_timeout")[0][0]
	frappe.db.sql("SET SESSION innodb_lock_wait_timeout = %s", (int(REPLACE_LOCK_WAIT_S),))
	try:
		for attempt in range(REPLACE_ATTEMPTS):
			res = _replace_requested_bucket(
				pick_list_item,
				new_bucket_id,
				reason=reason,
				notes=notes,
				keep_old_on_shelf=keep_old_on_shelf,
				farm=farm or None,
			)
			if not res.pop("_lock_conflict", False):
				return res
			if attempt + 1 < REPLACE_ATTEMPTS:
				time.sleep(0.5 * (attempt + 1))
		frappe.log_error("Replace Requested Bucket Failed", res.get("message") or "lock conflict")
		return {
			"success": False,
			"message": _(
				"Another stock posting is holding the records this swap needs. Try the replacement again."
			),
		}
	finally:
		frappe.db.sql("SET SESSION innodb_lock_wait_timeout = %s", (int(previous),))


def _replace_requested_bucket(
	pick_list_item: str,
	new_bucket_id: str | None = None,
	reason: str | None = None,
	notes: str | None = None,
	allow_shelved: bool = False,
	keep_old_on_shelf: bool = False,
	allow_left: bool = False,
	farm: str | None = None,
	to_remote: bool = False,
):
	"""Swap a missing requested bucket for a matching one from the same farm.

	`to_remote` (issuing, nothing matching at the sales farm): `farm` is a remote
	farm and the replacement is requested from there. The rows stay on their OPL,
	submitted or not, but go back to waiting for a truck: awaiting transfer, not
	ready for packing, the bucket left on its remote shelf for the farm to load.
	Arrival at the sales farm makes them ready again (mobile.api
	_shelve_update_transit_status); its sale is posted then (post_sale_on_arrival).

	The replacement is an unallocated bucket of the same variety at the
	allocation's stem length or longer (a longer one is recorded as a downgrade,
	the way the allocation page does it). Everything moves in one transaction:
	- Bucket Allocation Status: the old bucket's rows for these SO items are
	  cancelled, the new bucket (at its own length) gets the same quantities.
	- Order Pick List: each row of the old bucket now points at the new bucket,
	  its shelf, warehouse and stem length.
	- Shelf: the new bucket leaves its shelf; the missing bucket's row is
	  cleared too once nothing else is allocated from it.
	- Stock: one Sold-leg entry per SO item trades the buckets in place. The
	  replacement goes from wherever its stems sit on the route into the Sold
	  warehouse, and the missing bucket's stems for this order go from Sold back
	  to its shelf warehouse -- the positions its earlier legs reached are reused
	  instead of walking the route back and forward leg by leg.
	"""
	from upande_packhouse import quality_b

	# a Quality B pick list takes a Grade B bucket, through its own Grade B warehouse
	if quality_b.is_quality_b_opl(frappe.db.get_value("Pick List Item", pick_list_item, "parent")):
		return quality_b.replace_row(pick_list_item, new_bucket_id, reason=reason, notes=notes, farm=farm)
	try:
		anchor, rows, farm = _requested_bucket_rows(
			pick_list_item, allow_shelved=allow_shelved, allow_left=allow_left, farm=farm
		)
		old_bucket = anchor.bucket
		opl_name = anchor.parent
		needed = sum(flt(r.stock_qty) for r in rows)

		candidates = _replacement_candidates(anchor, farm, needed, limit=500 if new_bucket_id else 1)
		if new_bucket_id:
			candidates = [c for c in candidates if c.bucket_id == new_bucket_id]
		if not candidates:
			frappe.throw(_no_replacement_message(anchor, farm, needed))
		new = candidates[0]

		qty_by_so_item = {}
		for r in rows:
			qty_by_so_item[r.sales_order_item] = qty_by_so_item.get(r.sales_order_item, 0) + flt(r.stock_qty)
		sales_order = frappe.db.get_value("Order Pick List", opl_name, "sales_order")
		so_doc = frappe.get_doc("Sales Order", sales_order)
		business_unit = stock_movement.business_unit_of(so_doc)
		from upande_packhouse.api.remote_transfer.transfer_scheduling import order_hub

		to_hub = order_hub(sales_order) or None
		# A replacement from a remote shelf waits in its farm's store, like any allocation.
		new.warehouse = stock_movement.holding_warehouse(new.warehouse, farm, business_unit, to_hub)

		# ── Stock: where each bucket's stems sit now ──
		held, sold = _bucket_ledger([old_bucket, new.bucket_id], anchor.item_code)
		route = (
			stock_movement.resolve_route(new.warehouse, business_unit, to_farm=to_hub)
			if new.warehouse
			else []
		)
		sold_warehouse = next((hop["to"] for hop in route if hop["terminal"]), None)
		if not sold_warehouse:
			frappe.throw(_("No Sold warehouse is mapped for {0}.").format(new.warehouse or new.shelf))
		# Furthest position first: an earlier allocation may already have carried it past its shelf.
		positions = [new.warehouse] + [hop["to"] for hop in route if not hop["terminal"]]
		new_source = next(
			(
				wh
				for wh in reversed(positions)
				if held.get((new.bucket_id, wh), 0) + stock_movement.QTY_TOLERANCE >= needed
			),
			None,
		)
		home = None if new_source else _ledger_home(held, new.bucket_id, needed)
		if home:
			new.warehouse = new_source = home
			route = stock_movement.resolve_route(home, business_unit, to_farm=to_hub)
			sold_warehouse = next((hop["to"] for hop in route if hop["terminal"]), None) or sold_warehouse
		if not new_source:
			frappe.throw(
				_("Bucket {0} has no {1} stems in stock at {2}.").format(
					new.bucket_id, int(needed), ", ".join(positions)
				)
			)
		old_home = rows[0].source_warehouse or rows[0].warehouse or new_source
		# Where the missing bucket's sale took its stems from: for a remote bucket that is
		# the arrival warehouse (Kapkolia Receiving), not its farm's cold store — sending
		# them back there would put Kapkolia's stems on the farm's books.
		old_return = next(
			(
				hop["from"]
				for hop in stock_movement.resolve_route(old_home, business_unit, to_farm=to_hub)
				if hop["terminal"]
			),
			old_home,
		)
		# A remote replacement still at its farm is sold when it is shelved at the sales
		# farm (post_sale_on_arrival), like any remote allocation — not now. One whose stock was never moved to the
		# farm it is already shelved at is sold now, from the store the ledger holds it in.
		defer_new = (
			not home
			and new_source == new.warehouse
			and stock_movement.needs_transfer(new.warehouse, business_unit, to_hub)
		)

		# ── BAS: release the old bucket ──
		old_bas_name = frappe.db.get_value(
			"Bucket Allocation Status",
			{"bucket_id": old_bucket, "item_code": anchor.item_code, "stem_length": anchor.stem_length or ""},
			"name",
		)
		if not old_bas_name:
			# The row carries the order line's length while the bucket's status keeps the
			# bucket's own (a downgrade, or a row set to the order's length): find it by
			# the allocation this order holds on it.
			old_bas_name = next(
				iter(
					frappe.db.sql_list(
						"""SELECT b.name FROM `tabBucket Allocation Status` b
						JOIN `tabBucket Allocations` a ON a.parent = b.name
						WHERE b.bucket_id = %(b)s AND b.item_code = %(item)s
						  AND a.sales_order_item IN %(so_items)s AND IFNULL(a.cancelled, 0) = 0
						LIMIT 1""",
						{
							"b": old_bucket,
							"item": anchor.item_code,
							"so_items": tuple(qty_by_so_item) or ("",),
						},
					)
				),
				None,
			)
		was_in_transit = any(cint(r.awaiting_transfer) for r in rows)
		if old_bas_name:
			old_bas = frappe.get_doc("Bucket Allocation Status", old_bas_name, for_update=True)
			was_in_transit = was_in_transit or cint(old_bas.in_transit)
			for row in old_bas.bucket_allocations:
				if row.sales_order_item in qty_by_so_item and not row.cancelled:
					row.cancelled = 1
					row.db_update()
			if not recompute_bas_quantities(old_bas):
				old_bas.in_transit = 0
			old_bas.flags.ignore_validate = True
			old_bas.flags.ignore_mandatory = True
			old_bas.flags.ignore_links = True
			old_bas.save(ignore_permissions=True)

		# ── Shelf: the missing bucket's row goes once nothing else is allocated from it ──
		# Unless it is not missing at all, only mislabelled (wrong variety): it stays
		# on its shelf for its record to be corrected.
		if keep_old_on_shelf:
			pass
		elif not old_bas_name or not flt(
			frappe.db.get_value("Bucket Allocation Status", old_bas_name, "allocated_quantity")
		):
			for si in frappe.get_all(
				"Shelf Item",
				filters={
					"bucket_id": old_bucket,
					"variety": anchor.item_code,
					"stem_length": anchor.stem_length or "",
				},
				fields=["name", "parent"],
			):
				_clear_shelf_item(si.name, si.parent, "Shelf Cleared")
			if old_bas_name:
				# Off its shelf: don't keep pointing the missing bucket at it.
				frappe.db.set_value("Bucket Allocation Status", old_bas_name, "shelf_location", "")

		# ── BAS: claim the new bucket (at its own stem length) ──
		new_bas_name = frappe.db.get_value(
			"Bucket Allocation Status",
			{"bucket_id": new.bucket_id, "item_code": anchor.item_code, "stem_length": new.stem_length or ""},
			"name",
		)
		if new_bas_name:
			new_bas = frappe.get_doc("Bucket Allocation Status", new_bas_name, for_update=True)
		else:
			new_bas = frappe.new_doc("Bucket Allocation Status")
			new_bas.bucket_id = new.bucket_id
			new_bas.item_code = anchor.item_code
			new_bas.stem_length = new.stem_length or ""
			new_bas.warehouse = new.warehouse or ""
			new_bas.harvest_date = new.harvest_date
			new_bas.shelf_location = new.shelf
			new_bas.shelf_farm = farm
			new_bas.total_quantity = flt(new.stem_qty)
			new_bas.in_transit = 0
			new_bas.insert(ignore_permissions=True)
		recompute_bas_quantities(new_bas, shelf_qty=new.stem_qty)
		if needed > flt(new_bas.available_quantity) + stock_movement.QTY_TOLERANCE:
			frappe.throw(
				_("Bucket {0} has {1} stems free, {2} needed.").format(
					new.bucket_id, flt(new_bas.available_quantity), needed
				)
			)
		for so_item, qty in qty_by_so_item.items():
			new_bas.append(
				"bucket_allocations",
				{
					"sales_order": sales_order,
					"sales_order_item": so_item,
					"quantity_allocated": qty,
					"cancelled": 0,
				},
			)
		recompute_bas_quantities(new_bas, shelf_qty=new.stem_qty)
		if was_in_transit or to_remote:
			new_bas.in_transit = 1
		new_bas.flags.ignore_links = True
		new_bas.save(ignore_permissions=True)

		# ── OPL: point every row of the old bucket at the new one ──
		# A downgrade only when the replacement is longer than the ORDER LINE asks for; at
		# the order's length the row carries the order's length (and no downgrade).
		order_length = _order_length(anchor)
		longer = (_length_cm(new.stem_length) or 0) > (_length_cm(order_length) or 0) and (
			new.stem_length or ""
		) != (order_length or "")
		for r in rows:
			values = {
				"bucket": new.bucket_id,
				"shelf": new.shelf,
				# The replacement starts where it sits: its farm's own store.
				"source_warehouse": _origin_warehouse(farm, new.warehouse or r.source_warehouse),
				"origin_warehouse": _origin_warehouse(farm, new.warehouse or r.source_warehouse),
				# The pick row carries the ORDER LINE's length: packing counts the line by it.
				# A longer replacement is a downgrade, recorded in downgrade_reason (its
				# Bucket Allocation Status keeps the bucket's own length).
				"stem_length": order_length or new.stem_length or r.stem_length,
			}
			if frappe.db.has_column("Pick List Item", "not_found"):
				# The replacement is found: the row stops being a missing bucket.
				values.update({"not_found": 0, "not_found_at": None, "not_found_by": None})
			if r.warehouse:
				values["warehouse"] = new.warehouse or r.warehouse
			if allow_left and (cint(r.loaded_in_trolley) or cint(r.in_transit) or cint(r.awaiting_transfer)):
				# The missing bucket was on its way from a remote farm; the replacement
				# is here already, so the row is no longer travelling.
				values.update(
					{"loaded_in_trolley": 0, "in_transit": 0, "awaiting_transfer": 0, "transit_truck": ""}
				)
			if to_remote:
				# Requested from the remote farm: waiting for a truck again, wherever it was.
				values.update(
					{
						"farm": farm,
						"awaiting_transfer": 1,
						"loaded_in_trolley": 0,
						"in_transit": 0,
						"shelved": 0,
						"custom_ready_for_packing": 0,
						"transit_truck": "",
					}
				)
			if longer:
				values["downgrade_reason"] = _(
					"Replacement for missing bucket {0} ({1}): {2} is {3} on a {4} order line"
				).format(
					old_bucket, anchor.stem_length or "", new.bucket_id, new.stem_length or "", order_length
				)
			else:
				# At the order's length: no downgrade (a previous one on this row is over).
				values["downgrade_reason"] = ""
			frappe.db.set_value("Pick List Item", r.name, values)

		# ── Shelf: the replacement leaves its shelf now it is claimed for this order ──
		# A remote one stays on its farm's shelf until it is loaded there for the truck.
		if not to_remote:
			_clear_shelf_item(new.shelf_item, new.shelf, "Replaced")

		# ── Stock: trade the buckets in the Sold warehouse, one entry per SO item ──
		stock_moves = []
		for so_item, qty in qty_by_so_item.items():
			lines = []
			if not defer_new:
				lines.append(
					{
						"bucket_id": new.bucket_id,
						"qty": qty,
						"from": new_source,
						"to": sold_warehouse,
						"stem_length": new.stem_length,
					}
				)
			for (bucket, line_so_item, warehouse), outstanding in sold.items():
				if (
					bucket == old_bucket
					and line_so_item == so_item
					and warehouse != old_return
					and outstanding > stock_movement.QTY_TOLERANCE
				):
					lines.append(
						{
							"bucket_id": old_bucket,
							"qty": outstanding,
							"from": warehouse,
							"to": old_return,
							"stem_length": anchor.stem_length,
						}
					)
			if not lines:
				continue
			entry = _post_bucket_swap(
				source=new_source,
				target=sold_warehouse,
				item_code=anchor.item_code,
				lines=lines,
				farm=farm,
				business_unit=business_unit,
				stem_length=new.stem_length,
				so_item=so_item,
				opl=opl_name,
				remarks=f"Bucket {old_bucket} missing at {farm} — replaced with {new.bucket_id}",
			)
			stock_moves.append({"entry": entry, "so_item": so_item, "lines": lines})

		frappe.get_doc("Order Pick List", opl_name).add_comment(
			"Info",
			_("Bucket {0} ({1}) replaced with {2} ({3}, {4} stems).").format(
				old_bucket, anchor.stem_length or "", new.bucket_id, new.stem_length or "", int(needed)
			)
			+ (" " + _("Requested from {0}; waiting for transfer.").format(farm) if to_remote else ""),
		)
		# The record of what happened: which bucket, why, who, where it should have been.
		from upande_packhouse.api import bucket_replacement

		replacement = bucket_replacement.record(
			old_bucket=old_bucket,
			new_bucket=new.bucket_id,
			anchor=anchor,
			rows=rows,
			farm=farm,
			opl_name=opl_name,
			new_shelf=new.shelf,
			stems=needed,
			stock_entries=[m.get("entry") for m in stock_moves],
			reason=reason,
			notes=notes,
		)
		from upande_packhouse.allocation_log import log

		log(
			"Bucket replaced",
			"Bucket {0} replaced with {1} ({2} stems, {3}){4}".format(
				old_bucket,
				new.bucket_id,
				int(flt(needed)),
				new.stem_length or "",
				" -- " + reason if reason else "",
			),
			sales_order_item=rows[0].get("sales_order_item") if rows else None,
			bucket_id=new.bucket_id,
			order_pick_list=opl_name,
			stems_after=needed,
			details={"old_bucket": old_bucket, "new_bucket": new.bucket_id, "notes": notes},
		)
		frappe.db.commit()
		return {
			"success": True,
			"message": _("Bucket {0} replaced with {1}.").format(old_bucket, new.bucket_id),
			"remote_farm": farm if to_remote else None,
			"opl": opl_name,
			"old_bucket": old_bucket,
			"new_bucket": new.bucket_id,
			"replacement": replacement,
			"shelf": new.shelf,
			"stem_length": new.stem_length,
			"warehouse": new.warehouse,
			"pick_list_items": [r.name for r in rows],
			"stock_moves": stock_moves,
		}
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError) as e:
		# A lost lock race, not a bad request: the caller retries the whole swap.
		frappe.db.rollback()
		return {"success": False, "message": str(e), "_lock_conflict": True}
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error("Replace Requested Bucket Failed", frappe.get_traceback())
		return {"success": False, "message": str(e)}


def _force_delete_opl(opl_name):
	try:
		doc = frappe.get_doc("Order Pick List", opl_name)
		if doc.docstatus == 1:
			doc.flags.ignore_permissions = True
			doc.flags.ignore_validate = True
			doc.flags.ignore_links = True
			doc.cancel()
			frappe.db.commit()
		frappe.delete_doc(
			"Order Pick List",
			opl_name,
			force=True,
			ignore_permissions=True,
			ignore_on_trash=True,
			delete_permanently=True,
		)
		frappe.db.commit()
	except Exception:
		frappe.log_error("OPL Deletion Failed", frappe.get_traceback())


def _reindex_opl_rows(opl_name):
	rows = frappe.db.sql(
		"SELECT name FROM `tabPick List Item` WHERE parent = %s ORDER BY idx", opl_name, as_dict=True
	)
	for i, row in enumerate(rows, 1):
		frappe.db.sql("UPDATE `tabPick List Item` SET idx = %s WHERE name = %s", [i, row.name])


# ============================================================
# HELPER: get farms for a location (used by frontend if needed)
# ============================================================
@frappe.whitelist()
def get_farms_for_location(location: str | None):
	config = _config_for(location)
	farm_config = config["farm_config"]
	farms = config["farms_by_location"].get(location, [])
	return [
		{
			"farm": f,
			"sales_shelf": farm_config.get(f, {}).get("sales_shelf", 0),
			"max_allocation_age": farm_config.get(f, {}).get(
				"max_allocation_age", _get_production_config()["discard_age"]
			),
		}
		for f in farms
	]


def approved_varieties_for(spec, customer, item_code, color=None, crop_groups=None):
	"""(source, [{variety, is_primary}]) the varieties a line may be given instead of / beside `item_code`:
	  spec      -- its own specification's approved varieties, its primary first;
	  customer  -- with none there, those every active specification of the customer approves;
	  approved  -- the customer has none either: every active specification's approved varieties.
	The customer's and everyone's lists keep to the line's colour and crop when that leaves any, else to its
	crop, else all of them. The line's own variety is never one of them. Read once per request for the same
	line shape (the substitutes step asks it for every short line)."""
	key = (spec or "", customer or "", item_code or "", color or "", tuple(sorted(crop_groups or [])))
	memo = getattr(frappe.local, "sa_approved_varieties", None)
	if memo is None:
		memo = frappe.local.sa_approved_varieties = {}
	if key not in memo:
		memo[key] = _approved_varieties_read(spec, customer, item_code, color, crop_groups)
	source, found = memo[key]
	return source, [frappe._dict(r) for r in found]


def _spec_variety_index():
	"""Every spec's approved varieties, read once per request: (by spec, by customer of active specs, of all active
	specs), each {key: [(variety, is_primary, idx)]}, plus {item: (group, colour, disabled)} of those varieties.
	Reading them per line was most of the substitutes step."""
	cache = getattr(frappe.local, "sa_spec_varieties", None)
	if cache is not None:
		return cache
	by_spec, by_customer, active = defaultdict(list), defaultdict(list), []
	for r in frappe.db.sql(
		"""SELECT sav.parent AS spec, sp.customer, IFNULL(sp.status, 'Active') != 'Inactive' AS active,
		          sav.variety, IFNULL(sav.is_primary, 0) AS is_primary, sav.idx
		   FROM `tabSpec Approved Variety` sav
		   JOIN `tabSpecifications` sp ON sp.name = sav.parent
		   WHERE sav.parenttype = 'Specifications' AND IFNULL(sav.variety, '') != ''""",
		as_dict=True,
	):
		row = (r.variety, cint(r.is_primary), cint(r.idx))
		by_spec[r.spec].append(row)
		if cint(r.active):
			active.append(row)
			if r.customer:
				by_customer[r.customer].append(row)
	names = {row[0] for row in active} | {row[0] for rows in by_spec.values() for row in rows}
	items = {
		i.name: (i.item_group, i.custom_color or "", cint(i.disabled))
		for i in frappe.get_all(
			"Item",
			filters={"name": ("in", list(names) or [""])},
			fields=["name", "item_group", "custom_color", "disabled"],
		)
	}
	cache = frappe.local.sa_spec_varieties = (by_spec, by_customer, active, items)
	return cache


def _grouped(rows, item_code):
	"""Spec rows as the approved list: one per variety (primary anywhere, its first position), primary first."""
	best = {}
	for variety, primary, idx in rows:
		if variety == (item_code or ""):
			continue
		was = best.get(variety)
		best[variety] = (max(primary, was[0]), min(idx, was[1])) if was else (primary, idx)
	return [
		frappe._dict(variety=v, is_primary=p, idx=i)
		for v, (p, i) in sorted(best.items(), key=lambda kv: (-kv[1][0], kv[1][1]))
	]


def _approved_varieties_read(spec, customer, item_code, color=None, crop_groups=None):
	by_spec, by_customer, active, items = _spec_variety_index()

	def fit(found):
		# the line's colour in its crop, else its crop, else all of them
		if not found:
			return found
		groups = set(crop_groups or [])
		for test in (
			(lambda x: x[1] == color and x[0] in groups) if color and crop_groups else None,
			(lambda x: x[0] in groups) if crop_groups else None,
			lambda x: True,
		):
			if test is None:
				continue
			keep = [
				r for r in found if r.variety in items and not items[r.variety][2] and test(items[r.variety])
			]
			if keep:
				return keep
		return []

	if spec:
		found = _grouped(by_spec.get(spec, []), item_code)
		if found:
			return "spec", found
	if customer:
		found = fit(_grouped(by_customer.get(customer, []), item_code))
		if found:
			return "customer", found
	return "approved", fit(_grouped(active, item_code))


# ============================================================
# SUBSTITUTE VARIETY
# ============================================================
@frappe.whitelist()
def get_substitute_varieties(
	sales_order: str | None,
	sales_order_item: str | None,
	item_code: str | None,
	location: str | None = None,
	color: str | None = None,
	headsize: str | int | float | None = None,
):
	"""
	Varieties the line may be changed to: the ones its specification approves (when it names any) and
	the ones of the same colour in the same crop, with the stems free for them on this location's
	shelves. `color` / `headsize` are no longer used: the colour is the line's own.

	Returns: list of { item_code, item_name, color, headsize, available_qty, spec, primary, same_color }
	"""
	if not sales_order or not sales_order_item:
		return []
	from upande_packhouse.api.v2.allocation_teams import crop_of_groups

	config = _get_production_config()
	farms_by_location = config["farms_by_location"]
	farm_config = config["farm_config"]
	discard_age = config["discard_age"]

	current_item = frappe.db.get_value(
		"Item", item_code, ["item_group", "custom_headsize_cm", "custom_color"], as_dict=True
	)
	if not current_item:
		return []
	item_group = current_item.get("item_group") or ""
	color = current_item.get("custom_color") or ""

	# the same colour counts within the line's crop (Standard / Spray roses ...), else its own group
	groups = crop_of_groups()
	crop = groups.get(item_group)
	crop_groups = [g for g, c in groups.items() if c == crop] if crop else [item_group]
	# the approved varieties: the line's specification's, else the customer's, else every specification's
	spec = frappe.db.get_value("Sales Order Item", sales_order_item, "custom_line")
	customer = frappe.db.get_value("Sales Order", sales_order, "customer")
	_source, approved = approved_varieties_for(spec, customer, item_code, color, crop_groups)
	spec_rank = {r.variety: n for n, r in enumerate(approved)}
	primary = {r.variety for r in approved if cint(r.is_primary)}

	# Get active farms for this location
	location_farms = farms_by_location.get(location, []) if location else []
	if not location_farms:
		return []

	farm_placeholders = ", ".join(["%s"] * len(location_farms))

	# the line itself, its spec's options, and the same colour in its crop
	wanted = ["i.name = %s"]
	item_params = [item_code]
	if approved:
		wanted.append("i.name IN ({0})".format(", ".join(["%s"] * len(approved))))
		item_params += [r.variety for r in approved]
	item_where = "i.disabled = 0 AND ({0})".format(" OR ".join(wanted))

	# a variety's own discard age when it has one (Production Settings), else the default
	own_age = (
		"COALESCE(NULLIF(vi.custom_discard_age, 0), %s)"
		if frappe.db.has_column("Item", "custom_discard_age")
		else "%s"
	)
	# Find varieties that have stock on shelves at this location. In-transit
	# buckets count: they are allocatable (see get_sales_order_items_with_buckets),
	# so leaving them out here would understate a substitute's availability.
	# nosemgrep: frappe-sql-format-injection -- the only holes are `%s` placeholder lists sized from len(); every value is bound
	varieties = frappe.db.sql(
		f"""
        SELECT
            i.name AS item_code,
            i.item_name,
            i.custom_color AS color,
            i.custom_headsize_cm AS headsize,
            COALESCE(stock.available_qty, 0) AS available_qty
        FROM `tabItem` i
        LEFT JOIN (
            SELECT
                si.variety AS item_code,
                SUM(GREATEST(0, COALESCE(si.stem_qty, 0) - COALESCE(bas.allocated_quantity, 0))) AS available_qty
            FROM (
                -- One row per (bucket, variety, length, shelf). Shelving can write the
                -- same bucket's stems as several rows (one per receiving row), and a
                -- per-row LEFT JOIN to Bucket Allocation Status would subtract the
                -- whole allocation from EACH row -- which is how the page showed
                -- -40 / -30 for a 70-stem bucket fully allocated.
                SELECT bucket_id, variety, stem_length, parent,
                       SUM(COALESCE(stem_qty, 0)) AS stem_qty,
                       MIN(date_added) AS date_added,
                       MIN(harvest_date) AS harvest_date,
                       MIN(warehouse) AS warehouse,
                       MIN(cut_stage) AS cut_stage
                FROM `tabShelf Item`
                GROUP BY bucket_id, variety, stem_length, parent
            ) si
            INNER JOIN `tabShelf` s ON s.name = si.parent
            LEFT JOIN `tabBucket Allocation Status` bas
                ON bas.bucket_id = si.bucket_id AND bas.item_code = si.variety
                AND COALESCE(bas.stem_length, '') = COALESCE(si.stem_length, '')
            LEFT JOIN `tabItem` vi ON vi.name = si.variety
            WHERE s.farm IN ({farm_placeholders})
              AND DATEDIFF(CURDATE(), COALESCE(si.harvest_date, si.date_added)) < {own_age}
              {DISCARD_EXCLUSION}
            GROUP BY si.variety
        ) stock ON stock.item_code = i.name
        WHERE {item_where}
        HAVING available_qty > 0 OR i.name = %s
        LIMIT 200
    """,
		location_farms + [discard_age] + item_params + [item_code],
		as_dict=True,
	)
	for v in varieties:
		v.spec = v.item_code in spec_rank
		v.primary = v.item_code in primary
		v.same_color = bool(color) and v.color == color
	# the line first, then the spec's options in its order, then the same colour, most stems first
	varieties.sort(
		key=lambda v: (
			v.item_code != item_code,
			spec_rank.get(v.item_code, len(spec_rank)),
			-flt(v.available_qty),
		)
	)
	return varieties


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def substitute_variety(sales_order: str | None, sales_order_item: str | None, new_item_code: str | None):
	"""
	Substitutes the variety on a Sales Order Item.
	Releases the old variety's buckets on this line, then updates item_code and
	item_name on the SO item row. Refused once any of its buckets is issued.

	Returns: { success: True/False, message: str }
	"""
	if not sales_order or not sales_order_item or not new_item_code:
		return {"success": False, "message": "Missing required parameters"}

	# Validate SO exists and is submitted
	so_doc = frappe.get_doc("Sales Order", sales_order)
	if so_doc.docstatus != 1:
		return {"success": False, "message": "Sales Order is not submitted"}

	# Find the SO item row
	so_item = None
	for item in so_doc.items:
		if item.name == sales_order_item:
			so_item = item
			break

	if not so_item:
		return {"success": False, "message": f"Sales Order Item {sales_order_item} not found"}

	old_item_code = so_item.item_code
	old_item_name = so_item.item_name

	if old_item_code == new_item_code:
		return {"success": False, "message": "New variety is the same as current variety"}

	# A substitution REPLACES the line's variety. Whatever the old variety
	# already has on this line is released first -- bucket by bucket, through
	# the same unallocation the page's Unallocate button uses -- so the line
	# never ends up carrying both varieties, and no other line on the order (or
	# its pick list) is touched.
	issued = frappe.db.sql(
		"""
        SELECT DISTINCT bas.bucket_id
        FROM `tabBucket Allocations` ba
        INNER JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
        WHERE ba.sales_order_item = %s AND ba.cancelled = 0 AND ba.issued = 1
    """,
		sales_order_item,
	)
	if issued:
		return {
			"success": False,
			"message": "Cannot substitute: bucket(s) {0} already issued for {1}.".format(
				", ".join(r[0] for r in issued), old_item_name
			),
		}

	held = frappe.db.sql(
		"""
        SELECT bas.bucket_id, COALESCE(bas.stem_length, '') AS stem_length
        FROM `tabBucket Allocations` ba
        INNER JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
        WHERE ba.sales_order_item = %(soi)s AND ba.cancelled = 0
        UNION
        SELECT pli.bucket, COALESCE(pli.stem_length, '')
        FROM `tabPick List Item` pli
        INNER JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
        WHERE pli.parenttype = 'Order Pick List' AND opl.docstatus < 2
          AND pli.sales_order_item = %(soi)s AND IFNULL(pli.bucket, '') <> ''
    """,
		{"soi": sales_order_item},
		as_dict=True,
	)
	# every bucket is released, or none: a failure part way leaves the line as it was
	released = []
	was, frappe.flags.sa2_one_commit = frappe.flags.get("sa2_one_commit"), True
	try:
		for h in held:
			res = unallocate_bucket_from_opl(sales_order_item, h.bucket_id, h.stem_length) or {}
			if not res.get("success"):
				frappe.db.rollback()
				return {
					"success": False,
					"message": "Cannot substitute: releasing bucket {0} failed ({1}). Nothing was changed.".format(
						h.bucket_id, res.get("message")
					),
				}
			released.append(h.bucket_id)
	finally:
		frappe.flags.sa2_one_commit = was

	# Stems held for the line but not released yet go too: the old variety's buckets are free for other orders
	# again, and the next release never puts them on a pick list for a line that is now another variety.
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2.day_allocation import _drop_pending_rows

	waiting = frappe.db.sql(
		"""SELECT r.name, p.location
		FROM `tabPending Allocation Row` r
		JOIN `tabPending Allocation` p ON p.name = r.parent AND r.parenttype = 'Pending Allocation'
		WHERE p.status = 'Pending' AND r.sales_order_item = %s""",
		sales_order_item,
		as_dict=True,
	)
	by_location = {}
	for w in waiting:
		by_location.setdefault(w.location, []).append(w.name)
	for location, rows in by_location.items():
		_drop_pending_rows(sales_order, location, rows)

	# Fetch new item details
	new_item = frappe.db.get_value(
		"Item", new_item_code, ["name", "item_name", "item_group", "stock_uom", "description"], as_dict=True
	)

	# the new variety already has a line in this part of the mix: the stems go onto it, never a second line of it
	from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import day_allocation as da

	row = frappe.db.sql(
		"SELECT * FROM `tabSales Order Item` WHERE name = %s", sales_order_item, as_dict=True
	)[0]
	if new_item and flt(row.stock_qty) > 0 and da._same_variety_line(row, new_item_code):
		try:
			was, frappe.flags.sa2_one_commit = frappe.flags.get("sa2_one_commit"), True
			try:
				out = da._share_split(
					sales_order_item,
					new_item_code,
					flt(row.stock_qty),
					message="{0} replaced by {1} on the whole line".format(old_item_name, new_item.item_name),
				)
			finally:
				frappe.flags.sa2_one_commit = was
			frappe.db.commit()
		except Exception as e:
			frappe.db.rollback()
			frappe.log_error("Variety Substitution Failed", frappe.get_traceback())
			return {"success": False, "message": f"Substitution failed: {e!s}"}
		return {
			"success": True,
			"message": f"Substituted {old_item_name} with {new_item.item_name}",
			"old_item_code": old_item_code,
			"new_item_code": new_item_code,
			"new_item_name": new_item.item_name,
			"released_buckets": released,
			"sales_order_item": out["parts"][0]["sales_order_item"],
		}

	if not new_item:
		frappe.db.rollback()  # the buckets released above stay with the line
		return {"success": False, "message": f"Item {new_item_code} not found"}

	# Update the Sales Order Item via direct SQL (since SO is submitted)
	try:
		frappe.db.sql(
			"""
            UPDATE `tabSales Order Item`
            SET item_code = %s,
                item_name = %s,
                description = %s,
                modified = NOW()
            WHERE name = %s
        """,
			[new_item_code, new_item.item_name, new_item.description or new_item.item_name, sales_order_item],
		)

		# Update SO modified timestamp
		frappe.db.sql(
			"""
            UPDATE `tabSales Order`
            SET modified = NOW()
            WHERE name = %s
        """,
			[sales_order],
		)

		# the plan follows the line: the old variety's confirmations (and the buckets they hold) are given back
		# and the new variety is planned for the same stems, team and farm
		allocation_plan.replan_split([(sales_order_item, [])])
		from upande_packhouse.allocation_log import log

		log(
			"Substituted",
			"{0} replaced by {1} on the whole line".format(old_item_name, new_item.item_name),
			sales_order=sales_order,
			sales_order_item=sales_order_item,
			item_code=new_item_code,
			details={"from": old_item_code, "to": new_item_code},
		)

		frappe.db.commit()

		frappe.log_error(
			title="Variety Substitution",
			message=f"SO: {sales_order}, Item: {sales_order_item}\n"
			f"Changed: {old_item_code} ({old_item_name}) → {new_item_code} ({new_item.item_name})",
		)

		return {
			"success": True,
			"message": f"Substituted {old_item_name} with {new_item.item_name}",
			"old_item_code": old_item_code,
			"new_item_code": new_item_code,
			"new_item_name": new_item.item_name,
			"released_buckets": released,
		}

	except Exception as e:
		frappe.db.rollback()
		frappe.log_error("Variety Substitution Failed", frappe.get_traceback())
		return {"success": False, "message": f"Substitution failed: {e!s}"}
