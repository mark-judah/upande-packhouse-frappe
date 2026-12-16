# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Automatic remote transfer scheduling — Production Settings > "Enable Automatic
# Remote Transfers Scheduling", on the Remote Transfers tab. At the frequency set
# there ("Re-plan Every (Minutes)"; hooks.py fires every 5 minutes and run() skips
# until that much time has passed since the last run) this
# does, server-side, what a planner does on the Transfer Scheduling page:
#
#   1. Demand: every team's scheduled Order Pick Lists with buckets still open at a
#      remote farm (the same getTransferScheduleData feed the page reads).
#   2. Distribute across teams: each team's schedule is a queue — it packs #1 before
#      #2 — so orders are taken round by round (every team's next order, smallest
#      first), a team stops at an order no truck can reach, and the first round
#      that no longer fits whole fills the remaining truck space with a partial
#      load and ends the plan. Port of computeDistribution in transfer-control.html.
#   3. Save Draft trips through the same validation the page uses — one trip per run,
#      one farm per trip: each run of a truck's route (packhouse → farm → packhouse) is
#      planned as a full truck that collects at one farm. A farm gets a second trip
#      only once its first, on any truck, is full or has left it.
#
# Ownership: whatever this saves is flagged auto_planned. Each run re-plans only its
# own still-Draft trips (in place, keeping their names) and routes; a trip a person
# saves keeps its orders and is only topped up while its run has room.
# Dispatch stays manual — only a person knows the truck has actually left.

from collections import deque

import frappe

from upande_packhouse.api.remote_transfer import transfer_scheduling as tc
from upande_packhouse.api.remote_transfer import truck_routes
from upande_packhouse.permissions import STAFF, guard

SETTING = "auto_remote_transfer_scheduling"
FREQUENCY = "auto_transfer_frequency"
#: A cron tick lands a little after the interval (the last run's own duration);
#: without slack a 10-minute setting would drift to every 15.
TICK_SLACK_SECONDS = 90
LAST_RUN_KEY = "upande_packhouse:auto_transfer:last_run"
LOCK_KEY = "upande_packhouse:auto_transfer:lock"
#: Set when a change lands while a run is going: that run plans once more at its end.
RERUN_KEY = "upande_packhouse:auto_transfer:rerun"


def enabled():
	return bool(frappe.get_cached_doc("Production Settings").get(SETTING))


def frequency_minutes():
	return frappe.utils.cint(frappe.get_cached_doc("Production Settings").get(FREQUENCY))


def status():
	"""For the page: is automatic scheduling on, how often, and what did its last run do."""
	return {
		"enabled": 1 if enabled() else 0,
		"frequency": frequency_minutes(),
		"last_run": frappe.cache().get_value(LAST_RUN_KEY),
	}


def run(schedule=True):
	"""Scheduler entry point (every 5 minutes): re-plans once the configured
	frequency has passed since the last run. `schedule`: schedule what is ready first
	(off after an automatic allocation, which schedules its own pick lists)."""
	if not enabled():
		return
	last = (frappe.cache().get_value(LAST_RUN_KEY) or {}).get("at")
	if last:
		elapsed = frappe.utils.time_diff_in_seconds(frappe.utils.now(), last)
		if elapsed + TICK_SLACK_SECONDS < frequency_minutes() * 60:
			return
	if schedule:
		_auto_schedule()
	# Nothing is put on a trip until today's truck routes are made.
	if not routed_vehicles():
		return
	summary = plan()
	# each step lets truck loads in before the next (the planning lock is not held for the whole job)
	tc._plan_unlock()
	if summary.get("status") == "success":
		_place_scheduled(summary)


def _plan_waiting(summary, window=None):
	"""Buckets no open trip has room for get a trip: a new run to their farm on a truck's
	route (after its last one, also while it is out), then the orders are planned again
	-- so a truck that left a farm short, or orders allocated after it left, never leave
	buckets on no trip. Returns the runs added."""
	added = []
	for _ in range(3):
		new = _add_runs_for_waiting(window)
		if not new:
			break
		added += new
		again = plan(window=window)
		summary.clear()
		summary.update(again)
		if summary.get("status") != "success":
			break
	if added:
		summary["runs_added"] = added
	return added


#: Rounds of _place_scheduled: each places buckets or adds a run, else it stops.
PLACE_ROUNDS = 20


def _place_scheduled(summary=None, add_runs=False):
	"""Every scheduled order's buckets still waiting at a remote farm get a trip, in
	every sequence step -- the steps _distribute holds back included. Each farm's open
	portions go on the open run to it with room (the run's own trip is topped up, also
	while it is loading). No run or route is ever added here: runs are made by a person
	(Truck Routes, or Add to truck on Bucket Logistics); what no run has room for waits
	under No truck yet. Repeats until nothing is open or a round changes nothing. Only
	orders delivering tomorrow or the day after."""
	cache = frappe.cache()
	if not cache.set(cache.make_key(LOCK_KEY), 1, ex=600, nx=True):
		return {}
	placed, added = [], []
	try:
		today = frappe.utils.today()
		for _ in range(PLACE_ROUNDS):
			portions = _scheduled_portions(today)
			if not portions:
				break
			progress = False
			for farm, hub in sorted(portions):
				done = _place_on_open_run(farm, portions[(farm, hub)], today, hub=hub)
				if done:
					placed += done
					progress = True
					tc._plan_unlock()
					continue
				run = _add_run_for(farm, today, hub=hub) if add_runs else None
				if run:
					added.append(run)
					progress = True
				tc._plan_unlock()
			if not progress:
				break
	except Exception:
		frappe.db.rollback()
		frappe.log_error("Placing scheduled orders on trips failed", frappe.get_traceback())
	finally:
		cache.delete(cache.make_key(LOCK_KEY))
	out = {"placed": placed, "runs_added": added}
	if summary is not None:
		if placed:
			summary["scheduled_placed"] = placed
		if added:
			summary["runs_added"] = (summary.get("runs_added") or []) + added
	return out


def _scheduled_portions(today):
	"""(farm, sales farm) -> [trip row] of every scheduled order delivering tomorrow or the
	day after with buckets at a remote farm that no trip claims (counted by physical bucket,
	as _save_trip does) -- earliest delivery, then the sales farm's packing sequence, then team first. The sales
	farm is the order's own (where its buckets go)."""
	default = tc.transfer_hub(required=False)
	orders = [
		o
		for o in tc.schedule_orders(frappe.utils.add_days(today, 1), frappe.utils.add_days(today, 2))
		if o.get("schedule") and o.get("farms") and str(o.get("delivery_date") or "") > str(today)
	]
	if not orders:
		return {}
	_attach_sequence(orders)
	orders.sort(key=lambda o: (o.get("delivery_date") or "", _seq(o), o.get("team") or ""))
	opls = [o["opl"] for o in orders]
	open_counts, claims = tc._open_counts(opls), tc._bucket_claims(opls)
	out = {}
	for o in orders:
		hub = o.get("sales_farm") or default
		if not tc.is_sales_farm(hub):
			continue  # packed at its own sales farm (e.g. Karen unlisted): no remote transfer trips
		for f in o["farms"]:
			if not f.get("farm") or f["farm"] == hub:
				continue
			key = (o["opl"], f["farm"])
			n = min(int(f.get("buckets") or 0), open_counts.get(key, 0) - claims.get(key, 0))
			if n <= 0:
				continue
			per = (f["stems"] / f["buckets"]) if f.get("buckets") else 0
			out.setdefault((f["farm"], hub), []).append(
				{
					"order_pick_list": o["opl"],
					"order_name": o["order_name"],
					"customer": o.get("customer") or "",
					"farm": f["farm"],
					"sales_farm": hub,
					"varieties": ", ".join(v["variety"] for v in f.get("varieties") or [] if v["variety"]),
					"buckets": n,
					"stems": round(per * n),
					"full_farm_buckets": int(f["buckets"]),
					"is_partial": 1 if n < int(f["buckets"]) else 0,
				}
			)
	return out


def routed_vehicles(today=None):
	"""The trucks working `today`: those with a truck route made for the day on the Truck Routes
	tab. Distribute and automatic scheduling only ever use these, and never make a route."""
	return set(
		frappe.get_all(
			"Bucket Logistics Route",
			filters={"route_date": today or frappe.utils.today(), "auto_planned": 0},
			pluck="vehicle",
		)
	)


NO_ROUTES = "There are no truck routes for today. Create them on Truck Routes before distributing."


@frappe.whitelist()
def routes_ready():
	"""Whether today has truck routes to distribute onto."""
	today = frappe.utils.today()
	trucks = sorted(routed_vehicles(today))
	return {"ready": bool(trucks), "date": today, "trucks": trucks, "message": "" if trucks else NO_ROUTES}


def _trucks(today):
	"""The internal logistics trucks with a capacity and a route today, shaped for _run_candidates."""
	out = []
	working = routed_vehicles(today)
	for name in frappe.get_all("Vehicle", filters={"custom_is_internal_logistics_truck": 1}, pluck="name"):
		if name not in working:
			continue
		cap = tc._vehicle_capacity(name)
		if cap > 0:
			out.append({"name": name, "capacity_buckets": cap, "runs": tc._day_runs(name, today)})
	return out


def _farm_trucks(farm, today, hub=None):
	"""The trucks that may collect at `farm` for sales farm `hub` now, in the order they are
	tried: the one already collecting there for it with room (one truck per farm at a time),
	else every truck as _run_candidates orders them."""
	trucks = _trucks(today)
	holders = tc.farm_holders(today, with_room=True, hub=hub)
	holding = [v for v, _trip, _w in holders.get(farm, [])]
	if holding:
		return [v for v in trucks if v["name"] in holding]
	return _run_candidates(trucks, farm, holders, hub=hub) if trucks else []


def _place_on_open_run(farm, rows, today, hub=None):
	"""As many of `rows` (one farm's open portions for one sales farm, in order) as fit on
	the first open run to the farm from that sales farm with room, through the planner's
	own save. Returns the rows placed."""
	for v in _farm_trucks(farm, today, hub=hub):
		for run, room in tc._open_run_room(v["name"], today, farm, hub=hub):
			if room <= 0:
				continue
			take = _take(rows, room)
			if not run.get("route"):
				# A trip to the farm with no route: topped up as it is -- with what is still open and unclaimed
				# once the lock is held (the portions were read before it: a save in between may have taken some)
				tc._plan_lock()
				take = _still_unclaimed(take)
				if not take:
					continue
				added, _left = tc._add_rows_to_trip(run["trip"], take)
				if added:
					frappe.db.commit()  # nosemgrep: frappe-manual-commit
					return [{**r, "vehicle": v["name"], "run": None} for r in added]
				continue
			res = tc._save_trip(
				name=None,
				vehicle=v["name"],
				trip_date=today,
				status="Draft",
				rows=take,
				route=run["route"],
				run=run["run"],
				notes="Scheduled orders for deliveries from {0}.".format(frappe.utils.add_days(today, 1)),
				collection_order="",
				farm="",
			)
			if res.get("status") == "success":
				return [{**r, "vehicle": v["name"], "run": run["run"]} for r in take]
			frappe.clear_last_message()
	return []


def _still_unclaimed(rows):
	"""`rows` cut to the buckets of each (pick list, farm) still open and on no trip (as _carry_rows counts them)."""
	opls = list({r["order_pick_list"] for r in rows})
	if not opls:
		return []
	open_counts, claims = tc._open_counts(opls), tc._bucket_claims(opls)
	out = []
	for r in rows:
		key = (r["order_pick_list"], r["farm"] or "")
		n = min(r["buckets"], max(0, open_counts.get(key, 0) - claims.get(key, 0)))
		claims[key] = claims.get(key, 0) + n
		if n > 0:
			per = (r["stems"] / r["buckets"]) if r["buckets"] else 0
			out.append({**r, "buckets": n, "stems": round(per * n), "full_farm_buckets": n})
	return out


def _take(rows, room):
	"""The first `room` buckets of `rows`, the last row split."""
	out = []
	for r in rows:
		if room <= 0:
			break
		n = min(int(r["buckets"]), room)
		per = (r["stems"] / r["buckets"]) if r["buckets"] else 0
		out.append(
			{**r, "buckets": n, "stems": round(per * n), "is_partial": 1 if n < r["full_farm_buckets"] else 0}
		)
		room -= n
	return out


def _add_run_for(farm, today, hub=None):
	"""The next run to `farm` from sales farm `hub` on the truck serving it -- only when no
	open run to the farm has room (a second trip once the first is full). Returns
	{vehicle, farm, sales_farm, run}."""
	trucks = _trucks(today)
	if any(n > 0 for v in trucks for _r, n in tc._open_run_room(v["name"], today, farm, hub=hub)):
		return None
	for pick in _farm_trucks(farm, today, hub=hub):
		frappe.db.savepoint("add_farm_run")
		res = truck_routes.add_farm_run(
			pick["name"], farm, today, enforce_room=True, while_on_road=True, new_route=False, hub=hub
		)
		if res.get("status") == "success":
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
			return {"vehicle": pick["name"], "farm": farm, "sales_farm": hub, "run": res.get("run")}
		_undo_to_savepoint("add_farm_run")
		if res.get("reason") in ("has_room", "open_trip"):
			break
	return None


def _auto_schedule():
	"""Schedule what is ready before planning, as the scheduler would by hand: tomorrow's
	orders and the day after's (trucks are topped up with those)."""
	from upande_packhouse.api.remote_transfer import scheduler

	today = frappe.utils.today()
	try:
		return scheduler.auto_schedule([frappe.utils.add_days(today, 1), frappe.utils.add_days(today, 2)])
	except Exception:
		frappe.db.rollback()
		frappe.log_error("Automatic scheduling failed", frappe.get_traceback())
		return {}


@frappe.whitelist(methods=["POST"])
@guard(roles=STAFF)
def distributeTrips(date: str | None = None):
	"""The page's Distribute: plan the scheduled orders delivering on `date` onto the runs people made for
	today's trucks (Truck Routes, or Add to truck), each filled as full as it can be (whether or not
	automatic scheduling is on). No run or route is ever added here. Orders delivering the day after whose
	buckets wait at a remote farm and were allocated today go with them: they are scheduled too and ride
	the same trucks. What no run has room for comes back in `needs`, by farm, for a truck to be added."""
	date = trip_delivery_date(date)
	_schedule_allocated_with(date)
	if not routed_vehicles():
		# scheduled first, trucks after: with no truck working today the page asks for trucks per farm
		return {"status": "success", "trips": [], "needs": farm_needs(date)}
	summary = plan(window=date)
	# Busy (another run is planning) or failed: change nothing more -- adding runs here
	# committed route changes the page then reported as a failure.
	if summary.get("status") != "success":
		return summary
	tc._plan_unlock()
	_place_scheduled(summary)
	summary["needs"] = farm_needs(date)
	return summary


def _trip_days_from(date):
	"""The delivery days a trip planned for `date` carries: `date`, and the day after when that is
	a trip day too (tomorrow's trucks also take the day after's buckets)."""
	after = str(frappe.utils.add_days(frappe.utils.today(), 2))
	return [date] + ([after] if str(date) < after else [])


def _schedule_allocated_with(date):
	"""Orders of the trip days after `date` that wait on a remote transfer and were allocated today
	(their pick list made today) join their team's schedule, so their buckets go on the same trucks
	as `date`'s instead of being left behind for another trip. Returns {processing day: added}."""
	from upande_packhouse.api.remote_transfer import scheduler

	later = [d for d in _trip_days_from(date) if d != date]
	if not later:
		return {}
	today = str(frappe.utils.today())

	def allocated_today(row):
		if row.get("variation") != "draft_transfer" or not int(row.get("remote_buckets") or 0):
			return False
		made = frappe.db.get_value("Order Pick List", row["opl"], "creation")
		return bool(made) and str(made)[:10] == today

	try:
		return scheduler.auto_schedule(later, only=allocated_today)
	except Exception:
		frappe.db.rollback()
		frappe.log_error("Distribute: scheduling the day after's orders failed", frappe.get_traceback())
		return {}


def trip_delivery_date(date=None):
	"""The delivery day trips are planned for: `date` when it is tomorrow or the day after (the only
	orders a trip may carry), else tomorrow."""
	today = frappe.utils.today()
	allowed = [str(frappe.utils.add_days(today, 1)), str(frappe.utils.add_days(today, 2))]
	date = str(frappe.utils.getdate(date)) if date else ""
	return date if date in allowed else allowed[0]


def farm_needs(date=None):
	"""What the scheduled orders delivering on `date` need from each remote farm, and the trucks to fetch it:
	{farms: [{farm, buckets (no trip yet), going: [{vehicle, trip, room}]}], trucks: [{name, capacity, routed}]}.
	`date` is a day trips may carry (trip_delivery_date); for tomorrow the day after's buckets count too,
	as Distribute tops the trucks up with them."""
	today = frappe.utils.today()
	date = trip_delivery_date(date)
	after = str(frappe.utils.add_days(today, 2))
	waiting = {}
	for day in dict.fromkeys([date, after]):
		for k, n in _waiting_by_farm(day)[1].items():
			waiting[k] = waiting.get(k, 0) + n
	working = routed_vehicles(today)
	trucks = [
		{"name": v, "capacity": tc._vehicle_capacity(v), "routed": v in working}
		for v in frappe.get_all(
			"Vehicle", filters={"custom_is_internal_logistics_truck": 1}, pluck="name", order_by="name"
		)
	]
	trucks = [t for t in trucks if t["capacity"] > 0]
	farms = []
	for hub in tc.sales_farms():
		holders = tc.farm_holders(today, hub=hub)
		for farm in sorted({f for f, h in waiting if h == hub} | set(holders)):
			going = []
			for vehicle, trip, _w in holders.get(farm, []):
				room = tc.trip_room(trip)
				going.append(
					{"vehicle": vehicle, "trip": trip, "room": None if room is None else max(0, room)}
				)
			n = int(waiting.get((farm, hub)) or 0)
			if n or going:
				farms.append({"farm": farm, "sales_farm": hub, "buckets": n, "going": going})
	return {
		"date": date,
		"farms": farms,
		"trucks": trucks,
		"sales_farms": tc.sales_farms(),
	}


@frappe.whitelist()
def getFarmNeeds(date: str | None = None):
	"""The page's Trucks view: buckets each remote farm still has to send for `date`'s scheduled orders."""
	return farm_needs(date)


@frappe.whitelist(methods=["POST"])
@guard(roles=STAFF)
def addTruckForFarm(farm: str, vehicle: str, date: str | None = None, sales_farm: str | None = None):
	"""Send `vehicle` to `farm` today for `date`'s scheduled buckets: a trip (sales farm → farm → sales
	farm) on its route for today (made when it has none), then the scheduled orders are planned onto it."""
	# a truck out on the road takes the trip after the one it is on (appended: that one is untouched)
	res = truck_routes.add_farm_run(
		vehicle, farm, frappe.utils.today(), hub=sales_farm or None, while_on_road=True
	)
	if res.get("status") != "success":
		return res
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	out = distributeTrips(date)
	out["added"] = {"vehicle": vehicle, "farm": farm, "run": res.get("run"), "route": res.get("route")}
	return out


@frappe.whitelist(methods=["POST"])
def addTruckForFarms(
	farms: str | list,
	vehicle: str,
	date: str | None = None,
	combine: int | str = 0,
	sales_farm: str | None = None,
):
	"""Send `vehicle` to several farms today for `date`'s scheduled buckets: one trip per farm, in the order
	given, each made on the truck's route for today (made when it has none), then the scheduled orders are
	planned onto them. A farm refused (an open trip there still has room, no road) is reported and the rest
	still go."""
	if isinstance(farms, str):
		farms = frappe.parse_json(farms) if farms.strip().startswith("[") else [farms]
	# only a truck added for the day (Truck Routes > + Add truck) is sent
	if vehicle not in routed_vehicles(frappe.utils.today()):
		return {
			"status": "error",
			"message": "Add {0} for today on Truck Routes first.".format(vehicle),
			"refused": [],
		}
	added, refused = [], []
	farms = [f for f in farms or [] if f]
	today = frappe.utils.today()
	# A farm this truck already has an open trip to (not left the farm, room left) needs no new trip:
	# Distribute tops that trip up.
	going = []
	for farm in farms:
		held = tc.open_trip_to_farm(farm, today, hub=sales_farm or None)
		if held and held["vehicle"] == vehicle:
			going.append(farm)
			added.append(
				{
					"vehicle": vehicle,
					"farm": farm,
					"run": held.get("run"),
					"route": held.get("route"),
					"trip": held["trip"],
				}
			)
	farms = [f for f in farms if f not in going]
	if not farms:
		out = distributeTrips(date)
		out["added_runs"] = added
		out["refused"] = []
		return out
	# combine: one trip via every farm, back to the sales farm, instead of a trip per farm
	if frappe.utils.cint(combine) and len(farms) > 1:
		res = truck_routes.add_farms_run(vehicle, farms, today, hub=sales_farm or None, while_on_road=True)
		if res.get("status") != "success":
			return {
				"status": "error",
				"message": res.get("message") or "Could not plan the trip.",
				"refused": [],
			}
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		out = distributeTrips(date)
		out["added_runs"] = added + [
			{"vehicle": vehicle, "farm": " → ".join(farms), "run": res.get("run"), "route": res.get("route")}
		]
		out["refused"] = []
		return out
	for farm in farms:
		# a truck out on the road takes the trips after the one it is on (appended: that one is untouched)
		res = truck_routes.add_farm_run(vehicle, farm, today, hub=sales_farm or None, while_on_road=True)
		if res.get("status") == "success":
			added.append({"vehicle": vehicle, "farm": farm, "run": res.get("run"), "route": res.get("route")})
		else:
			refused.append({"farm": farm, "message": res.get("message") or res.get("reason") or ""})
	if not added:
		return {
			"status": "error",
			"message": "; ".join(r["message"] for r in refused) or "No farm chosen.",
			"refused": refused,
		}
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	out = distributeTrips(date)
	out["added_runs"] = added
	out["refused"] = refused
	return out


def _add_runs_for_waiting(window=None):
	"""A new run (packhouse → farm → packhouse) for every farm whose scheduled buckets
	no open trip has room for -- on a truck
	already going there today, else the biggest truck with a route today. A truck out on
	the road gets the run after its last one; one that can't take it hands it to the
	next truck serving the farm. Returns [{vehicle, farm, run}]."""
	today = frappe.utils.today()
	data, waiting = _waiting_by_farm(window)
	if not waiting:
		return []
	# Only trucks with a route made for today: one with none is not working today.
	working = routed_vehicles(today)
	routed = [v for v in data["vehicles"] if int(v.get("capacity_buckets") or 0) > 0 and v["name"] in working]
	if not routed:
		return []
	return _add_runs(routed, waiting, today)


def _waiting_by_farm(window=None):
	"""(the transfer schedule payload, {(farm, sales farm): buckets}) -- the scheduled orders' buckets
	at each remote farm, by the sales farm they go to, that no trip (planned, requested, released, or
	gone with them) covers yet."""
	today = frappe.utils.today()
	window = window or frappe.utils.add_days(today, 1)
	data = tc._transfer_schedule_payload(window, window)
	covered = {}
	for t in data["trips"]:
		if t["status"] in tc.ACTIVE_TRIP_STATUSES + ("Dispatched",) and not t.get("stale"):
			gone = t["status"] == "Dispatched"
			for r in t["orders"]:
				k = (r["order_pick_list"], r["farm"])
				# Left that farm: only what it loaded there is covered -- planned buckets
				# it left behind wait for a trip again.
				left = gone or r["farm"] in (t.get("departed_stops") or [])
				n = int(r.get("loaded_buckets") or 0) if left else int(r["buckets"] or 0)
				covered[k] = covered.get(k, 0) + n
	# A shared bucket a trip carries under another of its orders is covered for its lead too
	# (as _open_orders counts it): listed again here, it read as a bucket waiting for a truck.
	scheduled = [o["opl"] for o in data["orders"] if o.get("schedule")]
	for k, n in tc._shared_covered(scheduled, claims_of=lambda _opls: covered).items():
		covered[k] = covered.get(k, 0) + n
	waiting = {}
	default = tc.transfer_hub(required=False)
	for o in data["orders"]:
		# Quality B goes on the planned trucks with export (shelved at the sales farm like it)
		if not o.get("schedule"):
			continue
		hub = o.get("sales_farm") or default
		if not tc.is_sales_farm(hub):
			continue  # packed at its own sales farm (e.g. Karen unlisted): no remote transfer trips
		for f in o["farms"]:
			if not f.get("farm") or f["farm"] == hub:
				continue
			left = int(f["buckets"] or 0) - covered.get((o["opl"], f["farm"]), 0)
			if left > 0:
				waiting[(f["farm"], hub)] = waiting.get((f["farm"], hub), 0) + left
	return data, waiting


def _add_runs(routed, waiting, today):
	added = []
	holders_of = {}
	for farm, hub in sorted(waiting):
		if hub not in holders_of:
			holders_of[hub] = tc.farm_holders(today, hub=hub)
		# A new run only once every open trip to the farm is full (planned, requested or
		# released, not yet gone from the farm): one with room left is topped up first
		# (plan() fills it, and the next round adds a run if still short).
		if any(n > 0 for v in routed for _r, n in tc._open_run_room(v["name"], today, farm, hub=hub)):
			continue
		for pick in _run_candidates(routed, farm, holders_of[hub], hub=hub):
			frappe.db.savepoint("add_farm_run")
			res = truck_routes.add_farm_run(
				pick["name"], farm, today, enforce_room=True, while_on_road=True, new_route=False, hub=hub
			)
			if res.get("status") == "success":
				added.append(
					{"vehicle": pick["name"], "farm": farm, "sales_farm": hub, "run": res.get("run")}
				)
				frappe.db.commit()  # nosemgrep: frappe-manual-commit
				break
			# Refused (no road, a clash with its other routes, ...): nothing of it is kept.
			_undo_to_savepoint("add_farm_run")
			if res.get("reason") in ("has_room", "open_trip"):
				break  # a trip to the farm still has room: plan() fills it first
		else:
			# No truck could take a run there: said once a day, so it is seen and fixed.
			key = "upande_packhouse:auto_transfer:no_run:{0}:{1}:{2}".format(today, farm, hub)
			if not frappe.cache().get_value(key):
				frappe.cache().set_value(key, 1, expires_in_sec=86400)
				frappe.log_error(
					"Automatic scheduling: no truck for {0}".format(farm),
					"{0} bucket(s) at {1} for {2} have no trip and no truck could take a run there today.".format(
						waiting[(farm, hub)], farm, hub
					),
				)
	return added


#: MariaDB ER_SP_DOES_NOT_EXIST: "SAVEPOINT ... does not exist".
SAVEPOINT_GONE = 1305


def _undo_to_savepoint(name):
	"""Roll back to `name`. A commit since the savepoint (a finished trip settled while
	checking the truck) ended it, and with it anything to undo: that is not an error."""
	try:
		frappe.db.rollback(save_point=name)
	except frappe.db.OperationalError as e:
		if not (e.args and e.args[0] == SAVEPOINT_GONE):
			frappe.log_error("Automatic run: rollback to savepoint failed", frappe.get_traceback())
			raise


def _run_candidates(routed, farm, holders, hub=None):
	"""The trucks that may take a new run to `farm` for sales farm `hub`, in the order they are tried:
	those whose route today already goes there for that sales farm, then those collecting there now
	(farm_holders) -- biggest first in each -- then every other routed truck, biggest first. A run is
	made from the farm and the sales farm the buckets were requested for: earlier routes and saved
	routes (templates) never decide it."""
	by_cap = sorted(routed, key=lambda v: -int(v.get("capacity_buckets") or 0))
	on_route = [
		v
		for v in by_cap
		if any(
			farm in (r.get("stops") or []) and tc.hubs_share_trip(r.get("hub") or hub, hub) for r in v["runs"]
		)
	]
	holding = {v for v, _trip, _w in holders.get(farm, [])}
	out = list(on_route)
	out += [v for v in by_cap if v["name"] in holding and v not in out]
	return out + [v for v in by_cap if v not in out]


@frappe.whitelist(methods=["POST"])
def runNow():
	"""Re-plan immediately (the page's "Re-plan now" button)."""
	if not enabled():
		return {"status": "error", "message": "Automatic remote transfer scheduling is switched off."}
	_auto_schedule()
	if not routed_vehicles():
		return {"status": "error", "reason": "no_routes", "message": NO_ROUTES}
	summary = plan()
	if summary.get("status") == "success":
		_place_scheduled(summary)
	return summary


def replan():
	"""replan_soon's background job: plan, then every scheduled bucket still waiting gets
	a trip (_place_scheduled) -- the same as a timed run."""
	if not routed_vehicles():
		return {"status": "error", "reason": "no_routes", "message": NO_ROUTES}
	summary = plan()
	if summary.get("status") == "success":
		_place_scheduled(summary)
	return summary


def replan_soon(doc=None, method=None):
	"""An order was scheduled (or its waiting buckets changed): put it on a trip now,
	in the background, instead of waiting for the next timed run. Repeated triggers
	share one queued job; one landing mid-run makes that run plan again at its end."""
	if not enabled():
		return
	cache = frappe.cache()
	if cache.get(cache.make_key(LOCK_KEY)):
		cache.set(cache.make_key(RERUN_KEY), 1, ex=600)
	# A hint only (the 5-minute run plans it anyway): a queue hiccup -- rq's KeyError
	# b'created_at' on a stale job record -- must never fail the pick list's save.
	try:
		frappe.enqueue(
			"upande_packhouse.api.auto_transfer.replan",
			queue="short",
			job_id="upande_packhouse:auto_transfer:replan",
			deduplicate=True,
			enqueue_after_commit=True,
		)
	except Exception:
		frappe.log_error("Automatic re-plan not queued", frappe.get_traceback())


def order_pick_list_changed(doc, method=None):
	"""Re-plan when a picklist is new, changes team, or its buckets waiting at a farm change."""

	def waiting(d):
		return sorted(
			(r.get("bucket") or "", r.get("source_warehouse") or "")
			for r in d.get("table_ytkc") or []
			if r.get("bucket") and int(r.get("awaiting_transfer") or 0)
		)

	before = doc.get_doc_before_save()
	if before is None:
		if waiting(doc):
			replan_soon()
		return
	if (before.get("team") or "") != (doc.get("team") or "") or waiting(before) != waiting(doc):
		replan_soon()


def plan(window=None):
	cache = frappe.cache()
	# One run at a time — a manual "Re-plan now" can land while the cron run is going.
	if not cache.set(cache.make_key(LOCK_KEY), 1, ex=600, nx=True):
		cache.set(cache.make_key(RERUN_KEY), 1, ex=600)
		return {"status": "busy", "message": "Automatic scheduling is already running."}
	try:
		for _ in range(3):
			cache.delete(cache.make_key(RERUN_KEY))
			summary = _plan(window)
			if not cache.get(cache.make_key(RERUN_KEY)):
				break
	except Exception:
		frappe.db.rollback()
		frappe.log_error("Automatic remote transfer scheduling failed", frappe.get_traceback())
		summary = {"status": "error", "message": "The run failed — see Error Log."}
	finally:
		cache.delete(cache.make_key(LOCK_KEY))
	summary["at"] = str(frappe.utils.now())
	cache.set_value(LAST_RUN_KEY, summary, expires_in_sec=86400)
	return summary


# ============================================================
# THE RUN
# ============================================================
def _plan(window=None):
	hubs = tc.sales_farms()
	if not hubs:
		return {"status": "error", "message": "Set Remote Transfer Sales Farms in Production Settings."}

	today = frappe.utils.today()
	# Same delivery window the page opens on: tomorrow's orders are packed today.
	window = window or frappe.utils.add_days(today, 1)
	data = tc._transfer_schedule_payload(window, window)
	all_trucks = _fleet(data, today)
	# Only orders delivering in the window or later: one already due is never carried
	# into a new day's trips.
	_attach_sequence(data["orders"])
	all_orders = _open_orders(data)
	# The day after's orders only: its trips are today's, already in `data`. Never past the day after tomorrow:
	# trips are only for orders delivering tomorrow or the day after.
	day_after = frappe.utils.add_days(window, 1)
	last_day = frappe.utils.add_days(today, 2)
	all_later = (
		_open_orders({**data, "orders": _attach_sequence(tc.schedule_orders(day_after, day_after))})
		if frappe.utils.getdate(day_after) <= frappe.utils.getdate(last_day)
		else []
	)
	moving = _moving(data)

	# Each sales farm is planned on its own: its orders go on the runs of routes from it.
	loads, topped, graph = [], 0, None
	graphs = {}
	dist = {"unreachable": [], "held": [], "partial": [], "waiting": [], "step": None}
	for hub in hubs:
		graph = graphs[hub] = _RoadGraph(hub, data["distances"])
		# Farms other trucks already collect from today for this sales farm (its own drafts
		# are re-planned): one truck per farm at a time — see transfer_scheduling.farm_holders.
		# Only trips with room hold their farm: a full one lets another truck collect there.
		graph.holders = tc.farm_holders(today, skip_auto_drafts=True, with_room=True, hub=hub)
		trucks = [t for t in all_trucks if (t.get("hub") or hubs[0]) == hub]
		orders = [o for o in all_orders if (o.get("sales_farm") or hubs[0]) == hub]
		later = [o for o in all_later if (o.get("sales_farm") or hubs[0]) == hub]
		if not orders and not later:
			continue
		for t in trucks:
			t["_hub"] = hub
		if tc.MULTI_SALES_FARM_TRIPS and loads:
			# One trip per farm for every sales farm: this sales farm's buckets at a farm an earlier sales farm's
			# trip of this plan already collects at ride on that trip first, as far as it has room.
			topped += _ride_along(orders, loads, graphs)
			orders = [o for o in orders if o["open"] > 0]
		part = _distribute(orders, trucks, graph, moving=moving)
		for k in ("unreachable", "held", "partial", "waiting"):
			dist[k] += part[k]
		if part.get("step") is not None and (dist["step"] is None or part["step"] < dist["step"]):
			dist["step"] = part["step"]
		# A trip leaves the sales farm only full: every truck in use is topped up with what
		# is still waiting -- tomorrow's orders in schedule order, then the day after's.
		seen = {o["opl"] for o in orders}
		topped += _top_up(
			trucks,
			part["waiting"]
			+ part["held"]
			# the day after's orders in its sales farm's sequence too (numbered per delivery day)
			+ sorted(
				(o for o in later if o["opl"] not in seen), key=lambda o: (_seq(o), o.get("team") or "")
			),
			graph,
		)
		_consolidate(trucks, graph)
		loads += [t for t in trucks if t["rows"]]
	summary = {
		"status": "success",
		"window": str(window),
		"trips": [],
		"failed": [],
		"unreachable": [
			{"opl": o["opl"], "order_name": o["order_name"], "team": o["team"]} for o in dist["unreachable"]
		],
		"held": len(dist["held"]),
		"step": dist.get("step"),
		"partial": [p["order_name"] for p in dist["partial"]],
		"waiting": [
			{"order_name": w["order_name"], "team": w["team"], "why": w["why"]} for w in dist["waiting"]
		],
		"buckets": sum(r["buckets"] for t in loads for r in t["rows"]),
		"topped_up": topped,
		"filling": [
			{
				"vehicle": t["vehicle"],
				"run": t.get("run"),
				"buckets": t["cap"] - t["rem"],
				"capacity": t["cap"],
			}
			for t in loads
			if t["rem"] > 0
		],
	}

	if _signature(loads) == _current_signature(today):
		summary["unchanged"] = 1
		from upande_packhouse.api.remote_transfer.scheduler import rank_schedules

		rank_schedules(frappe.utils.add_days(window, -1), replan=False)
		return summary

	summary["trips"], summary["failed"] = _save_plan(
		loads, today, window, None, graph, planned={o["opl"] for o in all_orders}
	)
	# Each re-plan that changed the trips is its own entry on the page's Distributed list:
	# a record only -- a lock on its naming series (a Distribute running) never undoes the plan.
	frappe.db.savepoint("auto_plan_log")
	try:
		tc.log_distribution(window, [{**x, "trip": x["name"]} for x in summary["trips"]], source="Automatic")
	except Exception:
		_undo_to_savepoint("auto_plan_log")
		frappe.log_error("Distribution log not saved", frappe.get_traceback())
	# Each trip's orders take the next block of every team's sequence, trip after trip
	# (the schedule is kept on the processing day, the day before delivery).
	from upande_packhouse.api.remote_transfer.scheduler import rank_schedules

	rank_schedules(frappe.utils.add_days(window, -1), replan=False)
	return summary


def _fleet(data, today):
	"""Trucks this run may plan: internal logistics trucks with a capacity and a route
	made for today. Each open run of the route is a truck that only serves that run's
	farms, less what is already planned on it."""
	# A planned trip -- a person's, or a rejected request -- is topped up on its run
	# (their orders stay on it); a requested or released run is held below.
	manual = set()
	# A truck may run several routes a day; it serves every farm on its hand-made ones.
	routes = {}
	for r in data["routes"]:
		cur = routes.setdefault(r["vehicle"], {"auto_planned": 1, "farms": []})
		if not r.get("auto_planned"):
			cur["auto_planned"] = 0
			cur["farms"] = cur["farms"] + [f for f in r.get("farms") or [] if f not in cur["farms"]]
	trucks = []
	for v in data["vehicles"]:
		cap = int(v.get("capacity_buckets") or 0)
		if cap <= 0 or v["name"] in manual:
			continue
		route = routes.get(v["name"])
		if route and not route.get("auto_planned") and route.get("farms"):
			# A hand-set route: every run still open is a full truck that only serves
			# that run's farms (one trip per run). A run on the road is skipped.
			for r in v.get("runs") or []:
				# A run whose truck is gone (Dispatched, Received) is taken. A requested or
				# released one is only topped up -- its orders stay on it -- at the farms
				# it hasn't left: a later run never gets buckets an earlier one has room for.
				if r.get("trip_status") in ("Dispatched", "Received") or not r.get("stops"):
					continue
				used, stops = 0, set(r["stops"])
				if r.get("trip"):
					t = frappe.db.get_value(
						"Bucket Request Trip",
						r["trip"],
						[
							"name",
							"status",
							"total_buckets",
							"loaded_buckets",
							"auto_planned",
							"departed_stops",
						],
						as_dict=True,
					)
					stops -= set(tc._departed(t))
					if not stops:
						continue
					# Room on the run is what _save_trip will accept: its planned buckets,
					# unless it is one of this run's own drafts about to be replaced.
					used = (
						0
						if _replaceable(
							{
								"name": t.name,
								"status": t.status,
								"auto_planned": t.auto_planned,
								"loading": int(t.loaded_buckets or 0),
							}
						)
						else tc._trip_used(t.name)
					)
				if cap - used > 0:
					truck = _truck(
						v["name"],
						cap - used,
						stops,
						route=r["route"],
						run=r["run"],
						window=tc._trip_window(r["route"], today),
					)
					truck["hub"] = r.get("hub")
					if used:
						# One farm per trip: a kept trip only takes more of its own farm.
						truck["kept_farms"] = tc.trip_farms(r["trip"])
						# A kept trip already collects at its farms: it is filled there before
						# another truck or run collects at them (_fill_order, _clashes).
						truck["stops"] = sorted(
							set(
								frappe.get_all(
									"Bucket Request Trip Order",
									filters={"parent": r["trip"], "parenttype": "Bucket Request Trip"},
									pluck="farm",
								)
							)
							& stops
						)
					trucks.append(truck)
		# No route today = not working today (in the garage, or not needed): routes are
		# made for each day on the Truck routes tab, and only routed trucks are planned.
	# Biggest first, as the page's fleetSorted() does.
	trucks.sort(key=lambda t: -t["rem"])
	return trucks


def _truck(vehicle, rem, fixed, route=None, run=None, window=None):
	return {
		"vehicle": vehicle,
		"cap": rem,
		"window": window,  # (from, to) the run is out — for one truck per farm at a time
		"route": route,
		"run": run,
		"rem": rem,
		"fixed": fixed,
		"kept_farms": set(),  # the farm of the kept trip it tops up (one farm per trip)
		"stops": [],  # farms it collects from, in the order they were added
		"passes": set(),  # every farm on its roads (stops + on the way)
		"rows": [],
	}


def _open_orders(data):
	"""Scheduled orders with their still-open farm portions. Buckets on any planned trip
	today are covered, except this run's own drafts, which are about to be replaced
	(_own_drafts). One already loading is kept, so its planned buckets stay covered:
	planning them again made _save_trip refuse the whole trip as over-claimed."""
	covered = {}
	for t in data["trips"]:
		if t["status"] in tc.ACTIVE_TRIP_STATUSES and not t["stale"] and not _replaceable(t):
			for r in t["orders"]:
				key = (r["order_pick_list"], r["farm"])
				covered[key] = covered.get(key, 0) + int(r["buckets"] or 0)
	# A shared bucket a kept trip carries under another of its orders is covered for its
	# lead too: _save_trip counts by physical bucket and would refuse the run.
	scheduled = [o["opl"] for o in data["orders"] if o.get("schedule")]
	for key, n in tc._shared_covered(scheduled, claims_of=lambda _opls: covered).items():
		covered[key] = covered.get(key, 0) + n
	out = []
	for o in data["orders"]:
		# Quality B is planned onto the trips with export (shelved at the sales farm like it)
		if not o.get("schedule"):
			continue
		farms = []
		for f in o["farms"]:
			open_b = max(0, int(f["buckets"] or 0) - covered.get((o["opl"], f["farm"]), 0))
			if not open_b:
				continue
			farms.append(
				{
					"farm": f["farm"],
					"buckets": open_b,
					# Left behind by a truck that already came: planned first (_place_left_behind).
					"left_behind": min(open_b, int((f.get("left_behind") or {}).get("buckets") or 0)),
					# Quality-issue replacements requested ASAP: before anything else.
					"asap": min(open_b, int(f.get("asap") or 0)),
					"per_bucket": (f["stems"] / f["buckets"]) if f["buckets"] else 0,
					"varieties": ", ".join(v["variety"] for v in f["varieties"] if v["variety"]),
				}
			)
		if farms:
			out.append({**o, "open_farms": farms, "open": sum(f["buckets"] for f in farms)})
	return out


# ============================================================
# DISTRIBUTION ACROSS TEAMS  (port of computeDistribution)
# ============================================================
def _place_left_behind(orders, trucks, graph, key="left_behind"):
	"""Buckets a truck left behind go FIRST — before any team's queue — on the next
	trip to their farm. What fits comes off the order's open portions. With
	key="asap" the same for quality-issue replacements requested ASAP, which go
	before even those."""
	for o in orders:
		for f in o["open_farms"]:
			n = min(f["buckets"], f.get(key) or 0)
			if not n:
				continue
			for truck, k in _place_farm(trucks, f["farm"], n, graph):
				truck["rows"].append(
					{
						"order_pick_list": o["opl"],
						"order_name": o["order_name"],
						"customer": o.get("customer") or "",
						"farm": f["farm"],
						"varieties": f["varieties"],
						"buckets": k,
						"stems": round(f["per_bucket"] * k),
						"full_farm_buckets": f["buckets"],
						"is_partial": 1 if k < f["buckets"] else 0,
					}
				)
				f["buckets"] -= k
				o["open"] -= k
		o["open_farms"] = [f for f in o["open_farms"] if f["buckets"] > 0]


def _moving(data):
	"""opl -> {schedule, at_farms, on_road} for every scheduled order still moving
	(buckets at a farm or on the road): its sequence step hasn't arrived yet."""
	out = {}
	for o in data.get("orders") or []:
		k = _seq(o)
		at, road = int(o.get("total_buckets") or 0), int(o.get("on_road_buckets") or 0)
		if k and (at > 0 or road > 0):
			out[o["opl"]] = {"schedule": k, "at_farms": at, "on_road": road}
	return out


def _distribute(orders, trucks, graph, moving=None):
	"""Plan the scheduled orders onto the trucks, ONE SEQUENCE STEP AT A TIME: step k
	is the sales farm's packing sequence #k (_seq; orders it has not numbered after, by team
	step). The first step that hasn't fully arrived at the hub is planned -- its whole orders not on a truck yet, each on one truck where one can
	take it all -- and the next step waits until it has arrived, so the hub shelves
	one step while the line issues the one before. ASAP replacements go first, then
	left-behind buckets. `moving`: _moving(data)."""
	_place_left_behind(orders, trucks, graph, key="asap")
	_place_left_behind(orders, trucks, graph)
	return _distribute_steps(orders, trucks, graph, moving)


#: Orders the sales farm has not numbered come after every numbered one, in their team's step order.
SEQ_UNSET = 100000


def _attach_sequence(orders):
	"""Each order's place in its sales farm's packing sequence (Sales Order.custom_allocation_sequence, numbered
	per sales farm and delivery day; read only): o["sales_seq"]. Trips are filled in that sequence (_seq), so
	the buckets reach the sales farm in the order it packs them. Returns `orders`."""
	from upande_packhouse.api.remote_transfer.bucket_logistics import _sales_farm_sequence

	seq = _sales_farm_sequence({o.get("so") or o.get("sales_order") for o in orders or []})
	for o in orders or []:
		o["sales_seq"] = int(seq.get(o.get("so") or o.get("sales_order")) or 0)
	return orders


def _seq(o):
	"""The order's place in the trip filling order: its sales farm's sequence, else after every sequenced order
	by its team's step."""
	n = int(o.get("sales_seq") or 0)
	return n if n > 0 else SEQ_UNSET + int(o.get("schedule") or 0)


def _distribute_steps(orders, trucks, graph, moving):
	"""The sequence steps of _distribute, once the buckets that go first are placed."""
	orders = [o for o in orders if o["open"] > 0 and int(o.get("schedule") or 0) > 0]
	by_opl = {o["opl"]: o for o in orders}
	for o in orders:
		o["seq"] = _seq(o)
	unreachable = [
		o for o in orders if not any(_any_serves(trucks, f["farm"], graph) for f in o["open_farms"])
	]
	stuck = {o["opl"] for o in unreachable}
	# The step being worked on: the first with an order on the road, planned on a
	# truck, or still to plan on one that can reach it. An order no truck can reach
	# is reported but doesn't hold the next steps back -- one farm without a route
	# must never stop every team.
	steps = set()
	for opl, m in (moving or {}).items():
		o = by_opl.get(opl)
		if m["on_road"] > 0 or o is None or o["open"] < m["at_farms"] or opl not in stuck:
			steps.add(m["schedule"])
	for o in orders:
		if o["opl"] not in stuck:
			steps.add(o["seq"])
	if not steps:
		return {"unreachable": unreachable, "held": [], "partial": [], "waiting": [], "step": None}
	step = min(steps)
	held, waiting = [], []
	# A trip goes to its own farm(s) only, so orders are planned farm by farm: an order's
	# buckets at each farm are a portion for the trips to that farm. Every team's #step,
	# then every team's next step, and so on -- each portion on the first trip to its
	# farm with room (_place_in_trip_order), so a trip fills before the next one to that
	# farm gets anything. A team keeps its queue per farm: once one of its portions fits
	# on no trip, its later ones at that farm wait.
	blocked = set()

	def truck_room():
		return sum(max(0, int(t.get("rem") or 0)) for t in trucks)

	for k in sorted({o["seq"] for o in orders if o["seq"] >= step}):
		portions = [
			{**o, "open_farms": [f], "open": f["buckets"], "farm": f["farm"]}
			for o in orders
			if o["seq"] == k and o["opl"] not in stuck
			for f in o["open_farms"]
		]
		for o in sorted(portions, key=lambda o: o["open"]):
			# Each team keeps its sequence per farm: once one of its portions fits on no trip, its later ones there
			# wait; another team's are not held up.
			key = (o.get("team") or "", o["farm"])
			if key in blocked or truck_room() <= 0:
				blocked.add(key)
				o["why"] = "trucks full: waits for the next trip"
				(waiting if k == step else held).append(o)
				continue
			scratch = _clone(trucks)
			placed = _place_in_trip_order(scratch, o, graph)
			if placed >= o["open"]:
				_commit(trucks, scratch)
			else:
				# No partial loads: what doesn't fit whole waits for the next run.
				blocked.add(key)
				o["why"] = "truck room at {0}: {1} bkt needed, {2} fit".format(o["farm"], o["open"], placed)
				(waiting if k == step else held).append(o)
	return {"unreachable": unreachable, "held": held, "partial": [], "waiting": waiting, "step": step}


def _trip_rank(trucks, graph, farms):
	"""Sort key putting trips in the order they are filled: every truck's trip 1, then
	trip 2, ...; within one round the truck already collecting from `farms` (see
	_tier), then fleet order -- the first truck takes the sequence until it is full,
	and the next truck picks up from there with what is at the farms it can still
	collect from."""
	pos = {id(t): i for i, t in enumerate(trucks)}
	return lambda t: (
		int(t.get("run") or 1),
		sum(_tier(t, f, trucks, graph) for f in farms),
		pos[id(t)],
	)


def _fill_order(trucks, graph, farm):
	"""Sort key for the trips that may collect at `farm`, in the order they are filled:
	first the trips of a truck already collecting there (planned in this run or a kept
	trip, _tier -1), earliest run first, then the others by _trip_rank. A trip is filled
	before the next one gets anything -- a second truck or run collects at a farm only
	once the first is full."""
	pos = {id(t): i for i, t in enumerate(trucks)}

	def key(t):
		tier = _tier(t, farm, trucks, graph)
		return (0 if tier < 0 else 1, int(t.get("run") or 1), tier, pos[id(t)])

	return key


def _fill(trucks, farm, amount, graph, row=None, only=None):
	"""Put `amount` buckets of `farm` on trips in _fill_order, each as full as it can be
	before the next one. One farm per trip: a trip with another farm's buckets on it
	takes none. Eligibility is re-checked after each one: a truck clashing with
	another that collects there (_clashes) may take the rest once that one is full.
	`row(t, n)` records n buckets on t; `only(t)` limits the trips. Returns the buckets
	placed (MUTATES trucks)."""
	left = amount
	while left > 0:
		elig = [
			t
			for t in trucks
			if t["rem"] > 0
			and (only is None or only(t))
			and _one_farm(t, farm)
			and _serves(t, farm, graph)
			and not _clashes(t, farm, trucks, graph)
		]
		if not elig:
			break
		t = min(elig, key=_fill_order(trucks, graph, farm))
		take = min(t["rem"], left)
		_load(t, farm, take, graph)
		if row:
			row(t, take)
		left -= take
	return amount - left


def _one_farm(truck, farm):
	"""The trip may collect at `farm`: nothing on it yet, or only that farm's buckets -- unless its run
	was made to go via several farms (Add to truck, one trip), which collects at each of them."""
	fixed = set(truck.get("fixed") or ())
	if len(fixed) > 1 and farm in fixed:
		return True
	return set(truck["stops"]) <= {farm} and set(truck.get("kept_farms") or ()) <= {farm}


def _place_in_trip_order(trucks, order, graph):
	"""The order's portion at each farm on the trips collecting there, filling the trip
	already collecting at the farm (earliest run first) before another gets anything
	(_fill) -- a portion is split over trips only when the first is full. Returns the
	buckets placed (MUTATES trucks)."""
	placed = 0
	for f in order["open_farms"]:
		placed += _fill(
			trucks,
			f["farm"],
			f["buckets"],
			graph,
			row=lambda t, n, f=f: t["rows"].append(_trip_row(order, f, n)),
		)
	return placed


def _top_up(trucks, portions, graph):
	"""Fill every truck already in use to capacity from `portions` (orders or
	single-farm portions), in order, splitting the last one that fits only in part --
	the trip collecting at the farm first (_fill). A truck only takes farms on its own
	run. Returns the buckets added."""
	added = 0
	for o in portions:
		for f in o["open_farms"]:
			if f["buckets"] <= 0:
				continue
			n = _fill(
				trucks,
				f["farm"],
				f["buckets"],
				graph,
				row=lambda t, n, o=o, f=f: t["rows"].append(_trip_row(o, f, n)),
				only=lambda t: bool(t["rows"]),
			)
			f["buckets"] -= n
			added += n
	return added


def _consolidate(trucks, graph):
	"""Fill trips in the order they leave: buckets planned on a later trip move up to
	an earlier one that already collects from that farm (one farm per trip), so the
	first trips fill before later ones get anything."""
	order = sorted(trucks, key=_trip_rank(trucks, graph, []))
	for i, t in enumerate(order):
		for later in order[i + 1 :]:
			if t["rem"] <= 0:
				break
			for r in later["rows"]:
				if t["rem"] <= 0:
					break
				farm = r["farm"]
				if not r["buckets"] or farm not in t["stops"] or not _one_farm(t, farm):
					continue
				take = min(t["rem"], r["buckets"])
				per = r["stems"] / r["buckets"] if r["buckets"] else 0
				_load(t, farm, take, graph)
				t["rows"].append({**r, "buckets": take, "stems": round(per * take), "is_partial": 1})
				r["buckets"] -= take
				r["stems"] = round(per * r["buckets"])
				r["is_partial"] = 1
				later["rem"] += take
			later["rows"] = [r for r in later["rows"] if r["buckets"] > 0]
			if not later["rows"]:
				later["stops"], later["passes"] = [], set()
	# One row per (order, farm) on each trip.
	for t in trucks:
		merged = {}
		for r in t["rows"]:
			k = (r["order_pick_list"], r["farm"])
			if k in merged:
				merged[k]["buckets"] += r["buckets"]
				merged[k]["stems"] += r["stems"]
				merged[k]["is_partial"] = 1 if merged[k]["buckets"] < merged[k]["full_farm_buckets"] else 0
			else:
				merged[k] = dict(r)
		t["rows"] = list(merged.values())


def _ride_along(orders, loads, graphs):
	"""Put `orders`' open buckets at each farm on the trips in `loads` (planned for other sales farms) already
	collecting there, earliest-planned first, as far as each has room (MUTATES both). Returns the buckets placed."""
	placed = 0
	for o in orders:
		for f in o["open_farms"]:
			for t in loads:
				if f["buckets"] <= 0:
					break
				if t["rem"] <= 0 or f["farm"] not in t["stops"] or not _one_farm(t, f["farm"]):
					continue
				n = min(t["rem"], f["buckets"])
				t["rows"].append(_trip_row(o, f, n))
				_load(t, f["farm"], n, graphs.get(t.get("_hub")) or next(iter(graphs.values())))
				f["buckets"] -= n
				placed += n
		o["open_farms"] = [f for f in o["open_farms"] if f["buckets"] > 0]
		o["open"] = sum(f["buckets"] for f in o["open_farms"])
	return placed


def _trip_row(order, f, n):
	return {
		"order_pick_list": order["opl"],
		"order_name": order["order_name"],
		"customer": order.get("customer") or "",
		"farm": f["farm"],
		"varieties": f["varieties"],
		"buckets": n,
		"stems": round(f["per_bucket"] * n),
		"full_farm_buckets": f["buckets"],
		"is_partial": 1 if n < f["buckets"] else 0,
	}


def _place_farm(trucks, farm, amount, graph):
	"""Put `amount` buckets of `farm` on trucks; returns [(truck, n), ...]: the trip
	already collecting there first, filled before the next (_fill)."""
	if amount <= 0:
		return []
	out = []
	_fill(trucks, farm, amount, graph, row=lambda t, n: out.append((t, n)))
	return out


def _tier(truck, farm, trucks, graph):
	"""How well `truck` suits collecting from `farm` (lower is better): the vehicle
	already collecting there, then one that drives past it, one already on that branch
	of the road, an idle one, and last one going somewhere else."""
	holders = {v for v, _trip, _w in getattr(graph, "holders", {}).get(farm, [])}
	if truck["vehicle"] in holders or any(
		farm in t["stops"] and t["vehicle"] == truck["vehicle"] for t in trucks
	):
		return -1
	if truck["fixed"] is not None or farm in truck["passes"]:
		return 0  # already drives past it
	if truck["passes"] & (set(graph.path(graph.hub, farm)[1]) - {farm}):
		return 1  # already on this branch — just drives a little further
	return 2 if not truck["stops"] else 3


def _load(truck, farm, n, graph):
	truck["rem"] -= n
	if farm not in truck["stops"]:
		truck["stops"].append(farm)
		truck["passes"] |= set(graph.path(graph.hub, farm)[1]) | {farm}


def _clashes(truck, farm, trucks, graph):
	"""Another truck of this plan already collects from `farm` and still has room there:
	a second truck collects at a farm only once the first is full, whenever either is
	out. (A farm a SAVED trip already collects from is fine to plan: _save_trip puts
	those buckets on that trip, as far as it has room.)"""
	return any(t["vehicle"] != truck["vehicle"] and t["rem"] > 0 and farm in t["stops"] for t in trucks)


def _serves(truck, farm, graph):
	if truck["fixed"] is not None:
		return farm in truck["fixed"]
	return graph.reaches(farm)


def _any_serves(trucks, farm, graph):
	return any(_serves(t, farm, graph) for t in trucks)


def _clone(trucks):
	return [
		{**t, "stops": list(t["stops"]), "passes": set(t["passes"]), "rows": list(t["rows"])} for t in trucks
	]


def _commit(trucks, scratch):
	for i, t in enumerate(scratch):
		trucks[i] = t


# ============================================================
# ROAD NETWORK  (port of roadPath)
# ============================================================
class _RoadGraph:
	"""Farm Distance records flagged is_road_leg are the real roads (a tree rooted at
	the hub); every other record is a pairwise figure, never driven."""

	def __init__(self, hub, distances):
		self.hub = hub
		self.adj = {}
		for d in distances:
			a, b = d.get("a"), d.get("b")
			if not (a and b):
				continue
			if d.get("leg"):
				self.adj.setdefault(a, []).append((b, d["name"]))
				self.adj.setdefault(b, []).append((a, d["name"]))
		self._paths = {}

	def path(self, a, b):
		"""(leg names, farms passed excluding a / including b) along the road; ([], [])
		when no road joins them."""
		if a == b:
			return [], []
		key = (a, b)
		if key not in self._paths:
			self._paths[key] = self._bfs(a, b)
		return self._paths[key]

	def _bfs(self, a, b):
		seen, queue = {a}, deque([(a, [], [])])
		while queue:
			node, legs, farms = queue.popleft()
			for nxt, leg in self.adj.get(node, []):
				if nxt in seen:
					continue
				if nxt == b:
					return legs + [leg], [f for f in farms + [nxt] if f != self.hub]
				seen.add(nxt)
				queue.append((nxt, legs + [leg], farms + [nxt]))
		return [], []

	def reaches(self, farm):
		return farm == self.hub or bool(self.path(self.hub, farm)[0])


# ============================================================
# OWN PLAN — compare / replace
# ============================================================
def _signature(loads):
	return sorted(
		(
			t["vehicle"],
			tuple(sorted((r["order_pick_list"], r["farm"], r["buckets"]) for r in t["rows"])),
		)
		for t in _by_vehicle(loads)
	)


def _by_vehicle(loads):
	"""Run loads of one truck as one entry (the stored drafts are compared per truck)."""
	out = {}
	for t in loads:
		out.setdefault(t["vehicle"], {"vehicle": t["vehicle"], "rows": []})["rows"] += t["rows"]
	return list(out.values())


def _replaceable(trip):
	"""True for one of this scheduler's own drafts that _save_plan re-plans in place:
	auto-planned, still Draft, and nothing loaded on it yet."""
	if not trip.get("auto_planned") or trip.get("status") != "Draft" or trip.get("loading"):
		return False
	return not frappe.db.exists("Bucket Request Trip Bucket", {"parent": trip.get("name")})


def _own_drafts(today):
	# A draft whose truck is already being loaded is no longer the scheduler's to replace.
	return [
		t
		for t in frappe.get_all(
			"Bucket Request Trip",
			filters={"status": "Draft", "auto_planned": 1, "trip_date": ["<=", today]},
			fields=["name", "vehicle", "trip_date", "loaded_buckets"],
		)
		if not int(t.loaded_buckets or 0)
		and not frappe.db.exists("Bucket Request Trip Bucket", {"parent": t.name})
	]


def _current_signature(today):
	by_vehicle = {}
	for t in _own_drafts(today):
		if str(t.trip_date) != str(today):
			return None  # a stale draft from an earlier day — always replace
		rows = frappe.get_all(
			"Bucket Request Trip Order",
			filters={"parent": t.name, "parenttype": "Bucket Request Trip"},
			fields=["order_pick_list", "farm", "buckets"],
		)
		by_vehicle.setdefault(t.vehicle, []).extend(
			(r.order_pick_list, r.farm, int(r.buckets or 0)) for r in rows
		)
	return sorted((v, tuple(sorted(rows))) for v, rows in by_vehicle.items())


def _save_plan(loads, today, window, hub, graph, planned=None):
	"""Write the plan over this scheduler's own drafts. A draft keeps its name: its run's
	new plan is written into it in place (the farm app keeps the trip it has open), and
	only a draft whose run gets nothing, with nothing loaded, is deleted. Nothing is
	committed until the end. Each run is saved on its own: a refused run keeps its last
	plan (restored as far as its buckets are still free) and is reported, while the
	truck's other runs keep their new plan -- one run's refusal used to roll back the
	whole truck, leaving its farms' orders on no trip. A truck's runs are saved first to
	last, so a later run never gets buckets an earlier one has room for.
	`planned`: the orders this run plans in full (its window's). An order of another day on a draft -- the day
	after's, only topped up here -- that this run puts on no trip goes back on the draft it was on: a re-plan for
	tomorrow never takes a trip Distribute made for the day after apart (deleting it and making it again under
	another name, while the farm app had it open).
	Returns (saved trips, failed)."""
	tc._plan_lock()
	# Settle the trucks' finished trips now (_vehicle_on_road commits that): a commit
	# while a run is being saved would end its savepoint, and a refused run could then
	# not be rolled back to its last plan.
	for vehicle in {t["vehicle"] for t in loads}:
		tc._vehicle_on_road(vehicle)
	own = _own_drafts(today)
	draft_run = {
		t.name: (t.vehicle, int(frappe.db.get_value("Bucket Request Trip", t.name, "run") or 0)) for t in own
	}
	last = _empty_drafts([t.name for t in own])
	trips, failed, refused = [], [], []
	for t in sorted(loads, key=lambda t: (t["vehicle"], int(t.get("run") or 0))):
		frappe.db.savepoint("auto_plan_run")
		try:
			res = _save_load(t, today, window, hub, graph)
		except frappe.ValidationError as e:
			frappe.clear_last_message()
			res = {"status": "error", "message": str(e)}
		if res.get("status") != "success":
			# A commit since the savepoint (a trip settled while checking the truck) ended
			# it: _undo_to_savepoint doesn't fail the whole re-plan over that.
			_undo_to_savepoint("auto_plan_run")
			refused.append(t)
			failed.append(
				{
					"vehicle": t["vehicle"],
					"run": t.get("run"),
					"message": "{0} — {1}{2} keeps its last plan.".format(
						res.get("message") or "Refused",
						t["vehicle"],
						" run {0}".format(t["run"]) if t.get("run") else "",
					),
				}
			)
			continue
		for x in _saved_trips(t, res):
			same = next((y for y in trips if y["name"] == x["name"]), None)
			if same:
				same["buckets"] += x["buckets"]
				same["stems"] += x["stems"]
				same["orders"] = sorted(set(same["orders"]) | set(x["orders"]))
			else:
				trips.append(x)
	# Buckets a refused run was to take, or its draft had on its last plan, go back on
	# the drafts that carried them, as far as they are still free.
	keys = {(r["order_pick_list"], r["farm"]) for t in refused for r in t["rows"]}
	runs = {(t["vehicle"], int(t.get("run") or 0)) for t in refused}
	placed = {r["order_pick_list"] for t in loads if t not in refused for r in t["rows"]}
	others = (
		(lambda r: r["order_pick_list"] not in planned and r["order_pick_list"] not in placed)
		if planned is not None
		else None
	)
	_restore_drafts(
		{
			n: [
				r
				for r in rows
				if draft_run.get(n) in runs
				or (r["order_pick_list"], r["farm"]) in keys
				or (others is not None and others(r))
			]
			for n, rows in last.items()
		}
	)
	_drop_empty_drafts(list(last))
	_drop_own_routes(today)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the whole re-plan at once
	return trips, failed


def _saved_trips(t, res):
	"""The summary rows for every trip one planned load was saved into -- each run it
	was split over and each trip it topped up (redirected), not only res["name"]."""
	buckets, runs, vehicles = {}, {}, {}
	if res.get("runs"):
		for x in res["runs"]:
			buckets[x["trip"]] = int(x["buckets"] or 0)
			runs[x["trip"]] = x["run"]
	elif not res.get("names"):  # one trip written; "names" alone = all redirected
		buckets[res["name"]] = int(res.get("total_buckets") or 0)
		runs[res["name"]] = t.get("run")
	for r in res.get("redirected") or []:
		buckets[r["trip"]] = buckets.get(r["trip"], 0) + int(r.get("buckets") or 0)
		vehicles[r["trip"]] = r.get("vehicle") or t["vehicle"]
	farms = ", ".join(sorted({r.get("farm") for r in t["rows"] if r.get("farm")}))
	orders = sorted({r.get("order_name") or r.get("order_pick_list") for r in t["rows"]})
	stems = sum(int(r.get("stems") or 0) for r in t["rows"])
	out = []
	for name, n in buckets.items():
		run = runs[name] if name in runs else frappe.db.get_value("Bucket Request Trip", name, "run")
		out.append(
			{
				"name": name,
				"vehicle": vehicles.get(name, t["vehicle"]),
				"buckets": n,
				"run": run,
				"farms": farms,
				"stems": 0 if out else stems,  # the load's stems once, so totals still add up
				"orders": orders,
			}
		)
	return out


def _save_load(t, today, window, hub, graph):
	"""Save one planned truck run (not committed). Runs come from the trucks' routes
	(add_farm_run adds one to a farm), never a route made up here."""
	return tc._save_trip(
		name=None,
		vehicle=t["vehicle"],
		trip_date=today,
		status="Draft",
		notes="Auto-planned for deliveries on {0}.".format(window),
		collection_order="",
		farm="",
		rows=t["rows"],
		auto_planned=1,
		route=t.get("route"),
		run=t.get("run"),
		commit=False,
	)


def _empty_drafts(names):
	"""Take the plan rows off these drafts (kept, to be re-planned in place). Returns
	{draft: [its rows as they were, with its vehicle]}."""
	last = {}
	for name in names:
		vehicle = frappe.db.get_value("Bucket Request Trip", name, "vehicle")
		last[name] = [
			{**r, "vehicle": vehicle}
			for r in frappe.get_all(
				"Bucket Request Trip Order",
				filters={"parent": name, "parenttype": "Bucket Request Trip"},
				fields=[
					"order_pick_list",
					"order_name",
					"customer",
					"farm",
					"varieties",
					"buckets",
					"stems",
					"full_farm_buckets",
					"is_partial",
					"unscheduled",
				],
				order_by="idx asc",
			)
		]
		frappe.db.delete("Bucket Request Trip Order", {"parent": name, "parenttype": "Bucket Request Trip"})
		frappe.db.set_value(
			"Bucket Request Trip", name, {"total_buckets": 0, "total_stems": 0}, update_modified=False
		)
	return last


def _restore_drafts(rows_by_draft):
	"""Put rows back on the (emptied or re-planned) drafts they came from, each capped
	by what is still free of its (order, farm) and by the truck's room."""
	for name, rows in rows_by_draft.items():
		if not rows or not frappe.db.exists("Bucket Request Trip", name):
			continue
		opls = list({r["order_pick_list"] for r in rows})
		open_counts, claims = tc._open_counts(opls), tc._bucket_claims(opls)
		doc = frappe.get_doc("Bucket Request Trip", name)
		cap = tc._trip_capacity(doc)
		room = (cap - tc._live_planned(name)) if cap else 10**9
		back = 0
		for r in rows:
			key = (r["order_pick_list"], r["farm"] or "")
			take = min(int(r["buckets"] or 0), max(0, open_counts.get(key, 0) - claims.get(key, 0)), room)
			if take <= 0:
				continue
			claims[key] = claims.get(key, 0) + take
			room -= take
			back += take
			per = (int(r["stems"] or 0) / int(r["buckets"])) if int(r["buckets"] or 0) else 0
			same = next(
				(
					o
					for o in doc.orders
					if o.order_pick_list == r["order_pick_list"] and (o.farm or "") == key[1]
				),
				None,
			)
			if same:
				same.buckets = int(same.buckets or 0) + take
				same.stems = int(same.stems or 0) + round(per * take)
			else:
				row = {k: v for k, v in r.items() if k != "vehicle"}
				doc.append("orders", {**row, "buckets": take, "stems": round(per * take)})
		if back:
			doc.total_buckets = sum(int(o.buckets or 0) for o in doc.orders)
			doc.total_stems = sum(int(o.stems or 0) for o in doc.orders)
			doc.save(ignore_permissions=True)


def _drop_empty_drafts(names):
	"""Delete the drafts left with nothing planned and nothing loaded."""
	for name in names:
		if not frappe.db.exists("Bucket Request Trip", name):
			continue
		if frappe.db.exists(
			"Bucket Request Trip Order", {"parent": name, "parenttype": "Bucket Request Trip"}
		) or frappe.db.exists("Bucket Request Trip Bucket", {"parent": name}):
			continue
		if int(frappe.db.get_value("Bucket Request Trip", name, "loaded_buckets") or 0):
			continue
		frappe.delete_doc("Bucket Request Trip", name, ignore_permissions=True, force=1)


def _drop_own_routes(today):
	"""Delete today's routes this scheduler set -- except the route of a truck that is on
	the road or has a trip today."""
	for r in frappe.get_all(
		"Bucket Logistics Route",
		filters={"route_date": today, "auto_planned": 1},
		fields=["name", "vehicle"],
	):
		busy = tc._vehicle_on_road(r.vehicle) or frappe.db.exists(
			"Bucket Request Trip",
			{"vehicle": r.vehicle, "trip_date": today, "status": ["in", tc.ACTIVE_TRIP_STATUSES]},
		)
		if not busy:
			frappe.delete_doc("Bucket Logistics Route", r.name, ignore_permissions=True, force=1)
