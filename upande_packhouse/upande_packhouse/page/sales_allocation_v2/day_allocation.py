"""Sales Allocation v2: allocate every order of a delivery window in one go, then settle what is short
by moving buckets between orders of the same variety."""

import json
import math
import time
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cint, flt

from upande_packhouse import allocation_plan, bundles
from upande_packhouse.api.v2.allocation_teams import team_for, teams_by_crop
from upande_packhouse.box_groups import box_keys, mark_boxes
from upande_packhouse.permissions import ALLOCATORS, guard
from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa


def _farms(selected_farms):
	if isinstance(selected_farms, str):
		selected_farms = json.loads(selected_farms or "[]")
	return selected_farms or None


def _left(item):
	return flt(item.get("pending_stock_qty")) - flt(item.get("total_allocated_qty"))


def _hold_to_plan(items):
	"""The plan as a guide: the lengths each line was confirmed at, so a longer length the planner chose is
	used without a downgrade reason. Nothing is limited by it."""
	lengths = {}
	sois = [i["sales_order_item"] for i in items]
	if sois:
		for soi, rows in sa._ac_rows(sois).items():
			for c in rows:
				if c.length and c.status in allocation_plan.LIVE:
					lengths.setdefault((soi, c.variety), set()).add(c.length)
	for item in items:
		item["plan_lengths"] = lengths.get((item["sales_order_item"], item["item_code"])) or None
	# a spec's mono and mixed bunches are one box
	mark_boxes(items)


def _rules(location):
	"""The v2 switches, plus the teams by crop and by customer, for lines with no team of their own when the
	plan is not enforced."""
	rules = sa._v2_rules(location)
	if not rules["enforce_plan"]:
		by_crop = teams_by_crop(location=location)
		rules["by_crop"] = by_crop["teams"]
		rules["customer_teams"] = by_crop["customer_teams"]
		rules["crop_of"] = by_crop["crop_of"]
	return rules


def _per_box(item):
	"""Stems of this line in one box: its pack rate (the mix's per-box share for a mixed box or bunch), else
	its stems over its boxes -- the rule complete_boxes packs by."""
	mixed = cint(item.get("custom_mixed_box")) or cint(item.get("custom_mixed_bunch"))
	rate = flt(item.get("custom_packrate_mixed_box") if mixed else item.get("custom_packrate"))
	boxes = cint(item.get("custom_number_of_boxes")) or 1
	stems = flt(item.get("original_stock_qty"))
	# a variety added beside it left stems that do not divide by the boxes: the pack rate is their rounded share
	if mixed and rate and stems > 0 and abs(rate * boxes - stems) < boxes:
		return stems / boxes
	return rate or stems / boxes


def _units(members):
	"""A box's lines by slot, each slot's lines in order (its own variety first): a variety and the one added
	beside it (the same spec slot) are packed in the same bunches stem for stem, so a box counts them as one."""
	units = {}
	for it in sorted(members, key=lambda it: cint(it.get("idx"))):
		slot = it.get("slot_key") or (
			it.get("spec_slot") and "{0}|{1}".format(it.get("box_key"), it["spec_slot"])
		)
		units.setdefault(slot or it["sales_order_item"], []).append(it)
	return list(units.values())


def _box_key(item):
	"""Lines packed in the same box (box_groups): the key set on the line from its order's lines, else a
	mixed bunch's group, a mixed box's group, or the line on its own."""
	if item.get("_box"):
		return tuple(item["_box"])
	if cint(item.get("custom_mixed_bunch")) and item.get("custom_bunch_group"):
		return ("bunch", str(item["custom_bunch_group"]))
	if cint(item.get("custom_mixed_box")) and item.get("custom_mix_group"):
		return ("box", str(item["custom_mix_group"]))
	return ("line", item["sales_order_item"])


def _free(item, held, usable_only=False):
	"""Stems still free for this line once the proposal (`held`) has taken its buckets, in whole bunches of
	the line over all its buckets (a bunch takes its stems from as many buckets as it needs, oldest first);
	`usable_only`: without longer buckets still waiting for a downgrade reason."""
	per_bunch = flt(item.get("conversion_factor")) or 1
	total = 0
	for b in item.get("batches") or []:
		if usable_only and b.get("length_status") == "downgrade" and not _downgrade_ok(item, b):
			continue
		key = (b["bucket_id"], item["item_code"], b.get("stem_length") or "")
		total += max(0, flt(b.get("available_qty")) - held.get(key, 0))
	return math.floor(total / per_bunch + 1e-9) * per_bunch


def _trim_to_bunches(rows, slot_of=None, held=None):
	"""Each line's rows end on whole bunches of the line: the stems past its last whole bunch come off its last
	rows, the youngest buckets (rows are in FIFO order), so the oldest buckets are emptied first. A variety and
	the one added beside it fill the same bunches stem for stem: their stems end on whole bunches together
	(`slot_of`: {line: slot}, read from the orders when not given). `held`: {line: stems already on its pick
	lists}, counted with the rows, so stems that complete a part bunch already placed stay. Returns (rows kept,
	[(row, stems taken off)])."""
	if slot_of is None:
		slot_of = _slots_of_rows(rows)

	def key(r):
		return slot_of.get(r["sales_order_item"], r["sales_order_item"])

	total = defaultdict(float)
	for r in rows:
		total[key(r)] += flt(r.get("qty"))
	before = defaultdict(float)
	for soi, stems in (held or {}).items():
		before[slot_of.get(soi, soi)] += flt(stems)
	over = {}
	for r in rows:
		k = key(r)
		if k not in over:
			size = flt(r.get("conversion_factor")) or 1
			line = total[k] + before[k]
			over[k] = min(total[k], line - math.floor(line / size + 1e-9) * size)
	kept, off = [], []
	for r in reversed(rows):
		cut = min(over.get(key(r), 0), flt(r.get("qty")))
		if cut > 1e-9:
			over[key(r)] -= cut
			off.append((r, cut))
		if flt(r.get("qty")) - cut > 1e-9:
			kept.append({**r, "qty": flt(r.get("qty")) - cut} if cut > 1e-9 else r)
	kept.reverse()
	return kept, off


def _released_of(rows):
	"""{line: stems on its pick lists} for the lines of these rows."""
	return {soi: flt(sa._cumulative_allocated_stems(soi)) for soi in {r["sales_order_item"] for r in rows}}


def _slots_of_rows(rows):
	"""{line: slot} for the mix lines of these rows' orders that share a slot with another line (sa.order_slots);
	{} when none does."""
	sois = list({r["sales_order_item"] for r in rows if r.get("sales_order_item")})
	if not sois:
		return {}
	orders = frappe.get_all(
		"Sales Order Item",
		filters={"name": ("in", sois), "custom_mixed_box": 1},
		pluck="parent",
		distinct=True,
	)
	out = {}
	for so in orders:
		out.update(sa.order_slots(so))
	return out


def _whole_boxes(members, taken, ok):
	"""{sales_order_item: stems to add} so the lines end on whole boxes: a line takes only the boxes its
	stock fills, a mixed box or bunch only as many as its scarcest slot fills (a variety and the one added beside
	it counted together), and the last part box only when it completes the line."""
	boxes, rows = None, []
	for unit in _units(members):
		need = have = can = per = 0.0
		for item in unit:
			n_have = flt(item.get("total_allocated_qty"))
			n_need = n_have + _left(item)
			need += n_need
			have += n_have
			per += _per_box(item) if _per_box(item) > 0 else 0
			if ok(item):
				left = n_need - n_have
				can += left - _fifo_pick(item, left, dict(taken), whole_bunches=len(unit) == 1)[1]
		full = math.ceil(need / per - 1e-9) if per > 0 else 0
		if per > 0:
			fills = full if have + can >= need - 1e-9 else min(full, int((have + can) / per + 1e-6))
			boxes = fills if boxes is None else min(boxes, fills)
		rows.append((unit, need, have, per, full))
	out = {}
	for unit, need, have, per, full in rows:
		target = need if per <= 0 or boxes >= full else boxes * per
		gap = target - have
		# the slot's own variety first, the one added beside it the rest
		for item in unit:
			if gap <= 1e-9:
				break
			if not ok(item):
				continue
			add = min(max(0.0, _left(item)), gap)
			if add > 1e-9:
				out[item["sales_order_item"]] = add
				gap -= add
	return out


def _is_box(members):
	"""Several lines packed in one box (a mixed box or bunch), not a straight line on its own."""
	return len(members) > 1 or any(_is_mixed_line(m) for m in members)


def _box_adds(members, taken, ok):
	"""{sales_order_item: stems to add} for as many complete boxes of a mixed box or bunch as the shelves
	fill. The lines pick in turn from the same buckets, so two lines of one variety (a spec's mono bunch and
	its mixed bunch) split that variety box by box; taken line by line the first emptied it and not one box
	was complete. Only complete boxes are held (_save_pending), so stems that complete none are not taken:
	they stay free for the orders after this one. The last part box goes when it completes the line."""
	per = {it["sales_order_item"]: _per_box(it) for it in members}
	# a line with nothing in the box (its stems all moved to a substitute) neither fills nor limits it
	members = [it for it in members if per[it["sales_order_item"]] > 0]
	if not any(ok(it) for it in members):
		return {}
	# a variety and the one added beside it fill the same bunches: a box counts them together
	units = _units(members)

	def have(it):
		return flt(it.get("total_allocated_qty"))

	def u_per(u):
		return sum(per[it["sales_order_item"]] for it in u)

	def u_have(u):
		return sum(have(it) for it in u)

	def u_full(u):
		return math.ceil(sum(have(it) + max(0.0, _left(it)) for it in u) / u_per(u) - 1e-9)

	def plan(boxes):
		"""{line: stems} that make `boxes` complete boxes from the shelves, or None when they do not."""
		t, out = dict(taken), {}
		for u in units:
			if not any(ok(it) for it in u):
				continue
			need = sum(have(it) + max(0.0, _left(it)) for it in u)
			gap = (need if boxes >= u_full(u) else boxes * u_per(u)) - u_have(u)
			# the slot's own variety first, the one added beside it the rest -- stem for stem
			for it in u:
				if gap <= 1e-9:
					break
				if not ok(it):
					continue
				ask = min(max(0.0, _left(it)), gap)
				if ask <= 1e-9:
					continue
				got = ask - _fifo_pick(it, ask, t, whole_bunches=len(u) == 1)[1]
				if got > 1e-9:
					out[it["sales_order_item"]] = got
					gap -= got
			if gap > 1e-9:
				return None
		return out

	done = min(int(u_have(u) / u_per(u) + 1e-6) for u in units)
	lo, hi = done, max(u_full(u) for u in units)
	while lo < hi:
		mid = (lo + hi + 1) // 2
		if plan(mid) is not None:
			lo = mid
		else:
			hi = mid - 1
	if lo <= done:
		return {}
	return {k: v for k, v in (plan(lo) or {}).items() if v > 1e-9}


def _new_boxes(members, picked):
	"""Complete boxes the picks add to a box group: every line of a mix as far as its scarcest line goes."""

	def boxes(extra):
		counts = []
		for u in _units([m for m in members if _per_box(m) > 0]):
			per = sum(_per_box(m) for m in u)
			counts.append(int(sum(flt(m.get("total_allocated_qty")) + extra(m) for m in u) / per + 1e-6))
		return min(counts) if counts else 0

	return max(0, boxes(lambda m: picked.get(m["sales_order_item"], 0)) - boxes(lambda m: 0))


def _planned(item):
	return flt(item.get("confirmed_stems")) > 0


def _team(item, planned, rules):
	# the team Allocation Planning gave the line comes first: a pick list made earlier for another team (a
	# release that went to the wrong team) must not carry its team on, so an order planned for several teams
	# stays split from allocation to release
	team = item.get("planning_team") or planned.get(item["sales_order_item"]) or item.get("opl_team")
	if team or rules["enforce_plan"]:
		return team
	groups = rules.setdefault("item_groups", {})
	if item["item_code"] not in groups:
		groups[item["item_code"]] = frappe.get_cached_value("Item", item["item_code"], "item_group")
	crop = rules["crop_of"].get(groups[item["item_code"]])
	return team_for(item.get("customer"), crop, rules["by_crop"], rules["customer_teams"])


def _use_group(item_group, order_filters=None):
	"""The page's filters, which Allocate and Release follow: the item group (only orders with lines in it) and
	the order list's search, priority, box type and allocation stages (read from the request when not given)."""
	frappe.flags.sa2_item_group = (item_group or "").strip() or None
	if order_filters is None:
		order_filters = (getattr(frappe.local, "form_dict", None) or {}).get("order_filters")
	if isinstance(order_filters, str):
		try:
			order_filters = json.loads(order_filters or "{}")
		except ValueError:
			order_filters = {}
	f = order_filters if isinstance(order_filters, dict) else {}
	kept = {k: str(f.get(k) or "").strip() for k in ("search", "priority", "box_type")}
	kept = {k: v for k, v in kept.items() if v}
	stages = [cint(x) for x in (f.get("stages") or []) if cint(x) in (0, 1)]
	if f.get("stages") is not None and sorted(set(stages)) != [0, 1]:
		kept["stages"] = sorted(set(stages))
	frappe.flags.sa2_order_filters = kept or None


def _order_filters():
	return frappe.flags.sa2_order_filters or {}


def _scoped():
	"""The page is narrowed to some of the window's orders (an item group or a list filter)."""
	return bool(_group() or _order_filters())


def _scope_kw():
	"""The page's filters, for a job carrying on in the background."""
	return {"item_group": _group(), "order_filters": json.dumps(_order_filters())}


def _group():
	return frappe.flags.sa2_item_group


def _orders_in_group(names, group=None):
	"""Of these orders, those the page's filters keep: a line in `group` (the page's item group: a line's own
	group, or its parent when it has one, as the order list shows it), and the list's search, priority and box
	type, as the order list applies them."""
	names = _orders_matching(names)
	group = group or _group()
	if not group or not names:
		return set(names)
	return set(
		frappe.db.sql_list(
			"""SELECT DISTINCT soi.parent FROM `tabSales Order Item` soi
			LEFT JOIN `tabItem` it ON it.name = soi.item_code
			LEFT JOIN `tabItem Group` ig ON ig.name = it.item_group
			WHERE soi.parent IN %(n)s AND %(g)s IN (
				CASE WHEN IFNULL(ig.parent_item_group, '') IN ('', 'All Item Groups')
					THEN it.item_group ELSE ig.parent_item_group END, it.item_group)""",
			{"n": tuple(names), "g": group},
		)
	)


def _orders_matching(names):
	"""Of these orders, those the order list's search, priority and box type keep (one query)."""
	names = [n for n in names or [] if n]
	f = _order_filters()
	if not names or not (f.get("search") or f.get("priority") or f.get("box_type")):
		return set(names)
	cond, args = [], {"n": tuple(names)}
	if f.get("priority"):
		cond.append("IFNULL(NULLIF(so.custom_priority, ''), 'Low') = %(pri)s")
		args["pri"] = f["priority"]
	if f.get("box_type") == "mixed":
		cond.append(
			"EXISTS (SELECT 1 FROM `tabSales Order Item` m WHERE m.parent = so.name AND m.custom_mixed_box = 1)"
		)
	elif f.get("box_type") == "straight":
		cond.append(
			"EXISTS (SELECT 1 FROM `tabSales Order Item` m WHERE m.parent = so.name"
			" AND IFNULL(m.custom_mixed_box, 0) = 0)"
		)
	if f.get("search"):
		args["q"] = "%{0}%".format(f["search"].lower())
		cond.append(
			"""(LOWER(so.name) LIKE %(q)s OR LOWER(IFNULL(so.customer, '')) LIKE %(q)s
			OR LOWER(IFNULL(so.custom_order_name, '')) LIKE %(q)s
			OR EXISTS (SELECT 1 FROM `tabSales Order Item` q WHERE q.parent = so.name AND LOWER(q.item_code) LIKE %(q)s))"""
		)
	return set(
		frappe.db.sql_list(
			"SELECT so.name FROM `tabSales Order` so WHERE so.name IN %(n)s AND " + " AND ".join(cond),
			args,
		)
	)


def _stage(row):
	"""0 not allocated, 1 partly, 2 fully: by the stems allocated (proposals are not allocations)."""
	pct = flt(row.get("allocation_percentage"))
	return 0 if pct <= 0 else 1 if pct < 100 else 2


def _orders(location, delivery_start, delivery_end):
	"""The window's open orders still short (a fully allocated order is never planned again), in allocation
	order: Allocation Planning's sequence, every team's #1 first. Only those the page's filters keep: item
	group, search, priority, box type and the allocation stages toggled on."""
	rows = sa.get_pending_sales_orders(
		delivery_start=delivery_start, delivery_end=delivery_end or delivery_start, location=location
	)
	stages = _order_filters().get("stages") or (0, 1)
	rows = [r for r in rows if _stage(r) in stages]
	if _scoped():
		keep = _orders_in_group([r.name for r in rows])
		rows = [r for r in rows if r.name in keep]
	return rows


def _planned_longer(item, b):
	"""The plan confirmed the line at this longer length: the planner chose it, no reason is asked again."""
	return bool(item.get("plan_lengths")) and (b.get("stem_length") or "") in item["plan_lengths"]


def _downgrade_ok(item, b):
	return b.get("downgrade_approval") == "amber_expired" or _planned_longer(item, b)


def _downgrade_reason(item, b):
	if b.get("length_status") != "downgrade":
		return ""
	if _planned_longer(item, b):
		return _("Planned at {0}").format(b.get("stem_length"))
	return _("Amber time expired")


def _moves(item, b):
	"""The bucket has to travel for this line: on a remote farm, or on another sales farm than the one the line's
	planned team packs at (a Chepsito bucket for a Kapkolia team)."""
	if not cint(b.get("is_sales_shelf")):
		return True
	team = item.get("planning_team")
	if not team or not b.get("shelf_farm"):
		return False
	from upande_packhouse.api.v2.allocation_teams import team_sales_farms

	home = team_sales_farms().get(team)
	return bool(home) and home != b["shelf_farm"]


def _bundle_take(taken, key, team, bundle, avail, stems):
	"""Count `stems` more (or fewer, when negative) of a sales-shelf bucket for `team`: the bucket holds the
	team's stems up to its next whole bundle (bundles.py), as far as the bucket has them, so the stems past what
	the line needs stay the team's and no other team takes a part bundle."""
	got = max(0.0, taken.get(("team_stems", key, team), 0) + stems)
	hold = taken.get(("team_hold", key, team), 0)
	room = max(0.0, avail - taken.get(key, 0)) + hold
	new_hold = max(got, min(bundles.rounded(got, bundle), room)) if got > 0 else 0.0
	taken[key] = taken.get(key, 0) + new_hold - hold
	taken[("team_stems", key, team)] = got
	taken[("team_hold", key, team)] = new_hold
	teams = set(taken.get(("teams", key), set()))
	if got > 0:
		teams.add(team)
	else:
		teams.discard(team)
	taken[("teams", key)] = teams


def _bundle_back(taken, row, cut):
	"""Give back `cut` stems of a pick taken off by a later whole-bunch trim."""
	key = (row["bucket_id"], row["item_code"], row.get("stem_length") or "")
	bundle = taken.get(("bundle", key))
	if bundle is None:
		taken[key] = taken.get(key, 0) - cut
		return
	team = taken.get(("soi_team", row["sales_order_item"]), "")
	_bundle_take(taken, key, team, bundle, taken.get(("avail", key), 0), -cut)


def _fifo_pick(item, left, taken, whole_bunches=True):
	"""Oldest compatible buckets first (the order the page lists them in), each emptied before the next is
	touched; only the line's total is rounded down to whole bunches, off the youngest bucket. A longer bucket
	is used only when its amber time is up; one that still needs a downgrade reason is left for a person."""
	picks = []
	for b in item.get("batches") or []:
		if left <= 0:
			break
		if b.get("length_status") == "downgrade" and not _downgrade_ok(item, b):
			continue
		# the first pass takes the line's own length (or the longer one its plan chose) only
		if (
			frappe.flags.sa2_exact_only
			and b.get("length_status") == "downgrade"
			and not _planned_longer(item, b)
		):
			continue
		key = (b["bucket_id"], item["item_code"], b.get("stem_length") or "")
		# a bucket that travels is requested whole: once one order takes it, no other order does, and it is not
		# sent off for an order when another has stems of it already
		owner = ("remote_owner", b["bucket_id"])
		remote = item.get("sales_order") and _moves(item, b)
		if remote and taken.get(owner, item["sales_order"]) != item["sales_order"]:
			continue
		if remote and taken.get(("takers", b["bucket_id"]), {item["sales_order"]}) - {item["sales_order"]}:
			continue
		free = flt(b.get("available_qty")) - taken.get(key, 0)
		# a sales-shelf bucket is shared out in whole bundles: the team's own held stems past what it took are
		# its to use, and a bucket another team draws on gives only whole bundles more
		bundle = 0 if remote else bundles.bundle_stems(item["item_code"])
		if bundle:
			team = item.get("planning_team") or ""
			free += taken.get(("team_hold", key, team), 0) - taken.get(("team_stems", key, team), 0)
			if taken.get(("teams", key), set()) - {team}:
				free = math.floor(free / bundle + 1e-9) * bundle
		if free <= 0:
			continue
		# a remote bucket gives what the line needs too: the truck carries the whole bucket to the sales farm
		qty = min(free, left)
		if qty <= 0:
			continue
		left -= qty
		picks.append(
			{
				"item_code": item["item_code"],
				"bucket_id": b["bucket_id"],
				"qty": qty,
				"sales_order_item": item["sales_order_item"],
				"stem_length": b.get("stem_length") or "",
				"warehouse": b.get("warehouse") or "",
				"uom": item.get("uom") or "",
				"stock_uom": item.get("stock_uom") or "",
				"conversion_factor": item.get("conversion_factor") or 1,
				"length_status": b.get("length_status") or "exact",
				"downgrade_reason": _downgrade_reason(item, b),
				"available_exact_stems": 0,
				"_remote": remote,
				"_bundle": bundle,
				"_avail": flt(b.get("available_qty")),
			}
		)
	if whole_bunches:
		picks, off = _trim_to_bunches(picks, {}, held=_released_of(picks))
		left += sum(cut for _r, cut in off)
	team = item.get("planning_team") or ""
	for p in picks:
		key = (p["bucket_id"], p["item_code"], p["stem_length"])
		bundle, avail = p.pop("_bundle"), p.pop("_avail")
		if bundle:
			taken[("bundle", key)], taken[("avail", key)] = bundle, avail
			taken[("soi_team", item["sales_order_item"])] = team
			_bundle_take(taken, key, team, bundle, avail, flt(p["qty"]))
		else:
			taken[key] = taken.get(key, 0) + flt(p["qty"])
		# a new set each time: a group's working copy of `taken` must not change the run's own
		taken[("takers", p["bucket_id"])] = taken.get(("takers", p["bucket_id"]), set()) | {
			item["sales_order"]
		}
		if p.pop("_remote"):
			taken[("remote_owner", p["bucket_id"])] = item["sales_order"]
	return picks, left


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def auto_allocate_day(
	location: str,
	delivery_start: str,
	delivery_end: str | None = None,
	selected_farms: str | list | None = None,
	bypass_orders: str | list | None = None,
	box_type: str | None = None,
	item_group: str | None = None,
):
	"""Propose an allocation for every open order delivering in the window, FIFO, in whole boxes, in
	Allocation Planning's sequence. Nothing is saved: the proposal is kept for this user until it is
	confirmed (confirm_day_allocation). Progress and the result reach the user over realtime as
	`sa2_day_allocation`."""
	_use_group(item_group)
	if not location or not delivery_start:
		frappe.throw(_("Location and delivery date are required."))
	_lock(location)
	# Proposing is quick (no stock moves): it runs now, in this request, so it never waits behind the
	# background worker. Progress still reaches the page over realtime while it runs.
	# the result also comes back with the request, so the page finishes even if a realtime message is missed
	if isinstance(bypass_orders, str):
		bypass_orders = json.loads(bypass_orders or "[]")
	return _run_day(
		location,
		delivery_start,
		delivery_end,
		_farms(selected_farms),
		frappe.session.user,
		set(bypass_orders or ()),
		box_type if box_type in ("straight", "mixed") else None,
	)


#: Release starts at once, in the request, and goes on there for up to this many seconds (each order posts
#: stock entries and a pick list, a few seconds each); the orders left after that go to the background worker,
#: and so do the closing shortages when the orders alone used the budget up (the request must end in time).
RELEASE_BUDGET = 60


#: A run that has reported nothing for this long is taken as dead (its request was killed, or the server
#: restarted under it): its lock no longer holds the location.
RUN_SILENT_SEC = 300


def _run_dead(location):
	"""The location's run stopped reporting: clear its lock and state so the page and a new run go on."""
	state = frappe.cache.get_value(f"sa2_day_state:{location}") or {}
	if state.get("job_id"):
		return False
	if state.get("at") and time.time() - flt(state["at"]) < RUN_SILENT_SEC:
		return False
	frappe.cache.delete_value(f"sa2_day_allocation:{location}")
	frappe.cache.delete_value(f"sa2_day_state:{location}")
	return True


class RunCancelled(BaseException):
	"""The planner cancelled the run: it stops where it is (a BaseException, so no `except Exception` on the way
	swallows it)."""


def _cancelled(location):
	return bool(frappe.cache.get_value(f"sa2_day_cancel:{location}"))


def _stop_if_cancelled(location):
	if _cancelled(location):
		raise RunCancelled


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def cancel_day_run(location: str):
	"""Stop the Allocate all or Release running at this location. Allocate all is undone (nothing it proposed
	is kept); a release stops after the order it is on (the orders already released stay released)."""
	if not location:
		frappe.throw(_("Location is required."))
	frappe.cache.set_value(f"sa2_day_cancel:{location}", frappe.session.user, expires_in_sec=1800)
	return {"cancelling": True}


def _lock(location, phase="propose"):
	lock = f"sa2_day_allocation:{location}"
	if frappe.cache.get_value(lock) and not _run_dead(location):
		frappe.throw(_("Orders at {0} are already being allocated.").format(location))
	frappe.cache.set_value(lock, frappe.session.user, expires_in_sec=1800)
	frappe.cache.delete_value(f"sa2_day_done:{location}")
	frappe.cache.delete_value(f"sa2_day_cancel:{location}")
	# not started yet: the bar shows from the start, also after a refresh
	_set_state(location, {"phase": phase, "progress": 0, "total": 1, "order": ""})


def _set_state(location, state):
	frappe.cache.set_value(f"sa2_day_state:{location}", {**state, "at": time.time()}, expires_in_sec=1800)


PENDING = "Pending Allocation"


def _window(delivery_start, delivery_end, farms=None):
	return [delivery_start, delivery_end or delivery_start]


def _proposal(location, delivery_start=None, delivery_end=None, farms=None, user=None):
	"""Every open Pending Allocation (allocated, waiting confirmation) at this location for the window, as
	{"orders": [{sales_order, ..., allocations, teams}]}, or None when there is none."""
	filters = {"status": "Pending", "location": location}
	if delivery_start:
		filters["delivery_date"] = ("between", _window(delivery_start, delivery_end))
	if _scoped():
		pending = frappe.get_all(PENDING, filters=filters, pluck="sales_order")
		filters["sales_order"] = ("in", list(_orders_in_group(pending)) or [""])
	# one proposal per order: a second one saved for it (two saves racing) is a copy of the same stems, and
	# released after the first it went out as nothing ("No complete box yet") -- the latest is the one kept
	latest = {}
	for row in frappe.get_all(PENDING, filters=filters, fields=["name", "sales_order"], order_by="creation"):
		latest[row.sales_order] = row.name
	names = list(latest.values())
	orders = []
	for name in names:
		doc = frappe.get_doc(PENDING, name)
		rows = [
			{
				"item_code": r.item_code,
				"bucket_id": r.bucket_id,
				"qty": flt(r.qty),
				"sales_order_item": r.sales_order_item,
				"stem_length": r.stem_length or "",
				"warehouse": r.warehouse or "",
				"uom": r.uom or "",
				"stock_uom": r.stock_uom or "",
				"conversion_factor": flt(r.conversion_factor) or 1,
				"length_status": r.length_status or "exact",
				"downgrade_reason": r.downgrade_reason or "",
				"available_exact_stems": 0,
			}
			for r in doc.allocations
		]
		orders.append(
			{
				"name": doc.name,
				"sales_order": doc.sales_order,
				"location": location,
				"order_name": frappe.db.get_value("Sales Order", doc.sales_order, "custom_order_name") or "",
				"customer": doc.customer,
				"delivery_date": str(doc.delivery_date or ""),
				"sequence": 0,
				"source": doc.source,
				"boxes": cint(doc.boxes),
				"stems": flt(doc.stems),
				"allocations": rows,
				"teams": {r.sales_order_item: r.team for r in doc.allocations if r.team},
			}
		)
	return {"orders": orders} if orders else None


def _save_pending(location, sales_order, allocations, teams, boxes, source, order=None):
	"""Write (or replace) an order's open Pending Allocation at the location, holding only the rows that complete
	boxes; none left when no box is complete. `order` ({customer, delivery_date}, already read) spares looking the
	links up again."""
	name = frappe.db.get_value(
		PENDING, {"sales_order": sales_order, "location": location, "status": "Pending"}, "name"
	)
	# only complete boxes are held: a straight line's full boxes, a mixed box or bunch once every variety in
	# it fills it. Stems short of a box stay with the planner's page, not on the buckets.
	if allocations:
		allocations, _rest, by_box = _split_release(sales_order, allocations)
		boxes = sum(by_box.values())
	if not allocations:
		if name:
			frappe.delete_doc(PENDING, name, ignore_permissions=True, force=True)
		return None
	# each line's team: the one chosen, else the team Allocation Planning assigned it, else the order's other
	# lines' (_fill_teams) -- the release, its pick lists and the packing app then carry that team
	teams = {k: v for k, v in (teams or {}).items() if v}
	teams.update(
		{
			k: v
			for k, v in _fill_teams(
				{
					"sales_order": sales_order,
					"allocations": allocations,
					"teams": teams,
					"location": location,
				},
				location,
			).items()
			if not teams.get(k)
		}
	)
	doc = frappe.get_doc(PENDING, name) if name else frappe.new_doc(PENDING)
	was = defaultdict(float)
	for r in doc.get("allocations") or []:
		was[r.sales_order_item] += flt(r.qty)
	doc.update(
		{
			"sales_order": sales_order,
			"location": location,
			"source": source,
			"status": "Pending",
			"boxes": cint(boxes),
			"stems": sum(flt(a.get("qty")) for a in allocations),
		}
	)
	doc.set("allocations", [])
	for a in allocations:
		doc.append(
			"allocations",
			{
				"sales_order_item": a["sales_order_item"],
				"item_code": a["item_code"],
				"bucket_id": a["bucket_id"],
				"stem_length": a.get("stem_length") or "",
				"qty": flt(a.get("qty")),
				"team": (teams or {}).get(a["sales_order_item"]),
				"length_status": a.get("length_status") or "exact",
				"downgrade_reason": a.get("downgrade_reason") or "",
				"warehouse": a.get("warehouse") or "",
				"uom": a.get("uom") or "",
				"stock_uom": a.get("stock_uom") or "",
				"conversion_factor": flt(a.get("conversion_factor")) or 1,
			},
		)
	if order:
		doc.customer = order["customer"]
		doc.delivery_date = order["delivery_date"]
		doc.flags.ignore_links = True
	doc.flags.ignore_permissions = True
	doc.save()
	# one open proposal per order and location: a copy left by a save racing this one goes
	for other in frappe.get_all(
		PENDING,
		filters={
			"sales_order": sales_order,
			"location": location,
			"status": "Pending",
			"name": ("!=", doc.name),
		},
		pluck="name",
	):
		frappe.delete_doc(PENDING, other, ignore_permissions=True, force=True)
	_log_proposal(sales_order, location, source, allocations, teams, was)
	return doc.name


def _log_proposal(sales_order, location, source, allocations, teams, was):
	"""Allocation Log: what each line is proposed (Allocate / Allocate all), waiting for the release."""
	from upande_packhouse.allocation_log import log

	by_line = defaultdict(list)
	for a in allocations:
		by_line[a["sales_order_item"]].append(a)
	for soi, rows in by_line.items():
		stems = sum(flt(r.get("qty")) for r in rows)
		if abs(stems - was.get(soi, 0.0)) < 0.5 and soi in was:
			continue
		buckets = sorted({str(r["bucket_id"]) for r in rows})
		log(
			"Proposed",
			"{0} stems on {1} bucket(s) {2} ({3}){4}".format(
				int(stems),
				len(buckets),
				", ".join(buckets[:12]) + (" ..." if len(buckets) > 12 else ""),
				source or "allocation",
				", was {0}".format(int(was[soi])) if soi in was else "",
			),
			sales_order=sales_order,
			sales_order_item=soi,
			item_code=rows[0].get("item_code"),
			stem_length=rows[0].get("stem_length"),
			team=(teams or {}).get(soi),
			farm=location,
			stems_before=was.get(soi, 0.0),
			stems_after=stems,
			bucket_id=buckets[0] if len(buckets) == 1 else None,
			details={"buckets": {str(r["bucket_id"]): flt(r.get("qty")) for r in rows}},
		)


def _line_locations(sales_order):
	"""{order line: the sales farm that processes it}: its planned team's sales farm (Packing Teams > Sales Farm),
	else the order's own -- as the order's lines are listed (sa.processing_farms). One order can have lines, or a
	mix, at two sales farms: each is allocated at its own."""
	lines = frappe.get_all("Sales Order Item", filters={"parent": sales_order}, pluck="name")
	return sa.processing_farms(sales_order, lines)


def _check_location(sales_order, location, allocations=None):
	"""Locations stand alone: a line is allocated only at the sales farm that processes it (its team's,
	_line_locations). With `allocations`, every line they allocate must be this location's; without, the order
	needs a line here."""
	from upande_packhouse.api.v2.allocation_teams import sales_farm_for_location

	here = sales_farm_for_location(location) if location else None
	if not here:
		return
	where = _line_locations(sales_order)
	lines = {a.get("sales_order_item") for a in allocations or [] if a.get("sales_order_item")}
	if lines:
		other = {n for n in lines if where.get(n) and where[n] != here}
		if other:
			items = sorted(
				{
					a.get("item_code") or a["sales_order_item"]
					for a in allocations
					if a.get("sales_order_item") in other
				}
			)
			frappe.throw(
				_("{0}: {1} is processed at {2}, not {3}.").format(
					sales_order, ", ".join(items), ", ".join(sorted({where[n] for n in other})), here
				)
			)
		return
	if where and all(v and v != here for v in where.values()):
		frappe.throw(
			_("{0} belongs to {1}, not {2}.").format(
				sales_order, ", ".join(sorted(set(where.values()))), here
			)
		)


def _row_key(r):
	return (r["sales_order_item"], r["bucket_id"], r.get("stem_length") or "", round(flt(r["qty"]), 3))


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def save_pending(
	location: str,
	sales_order: str,
	allocations: str | list | None = None,
	teams: str | dict | None = None,
	boxes: int = 0,
):
	"""Hold an order's hand-picked stems as a Pending Allocation (the buckets are held for it) until confirmed;
	no stems cancels it. A save that deadlocks with another (two planners on the same buckets) is tried again:
	it replaces the order's whole allocation waiting release, so running it twice holds nothing twice."""
	for attempt in range(SAVE_ATTEMPTS):
		try:
			return _save_pending_once(location, sales_order, allocations, teams, boxes)
		except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
			frappe.db.rollback()
			if attempt + 1 >= SAVE_ATTEMPTS:
				frappe.log_error(
					f"Sales Allocation v2: saving {sales_order} kept deadlocking", frappe.get_traceback()
				)
				frappe.throw(
					_(
						"{0} was not saved: another allocation was saving the same buckets. Save again."
					).format(sales_order)
				)
			time.sleep(0.5 * (attempt + 1))


#: tries of a save that meets another save's lock
SAVE_ATTEMPTS = 3


def _save_pending_once(location, sales_order, allocations, teams, boxes):
	if isinstance(allocations, str):
		allocations = json.loads(allocations or "[]")
	if isinstance(teams, str):
		teams = json.loads(teams or "{}")
	if allocations:
		_check_location(sales_order, location, allocations)
	# stems another order holds or has been allocated since must not be held twice: every row of a bucket
	# together, against what its shelf has less what is allocated and waiting release elsewhere (this order's
	# own waiting rows are what this save replaces, so they stay free for it)
	if allocations:
		asked = defaultdict(float)
		for a in allocations:
			asked[(a["bucket_id"], a["item_code"], a.get("stem_length") or "")] += flt(a.get("qty"))
		left = _left_on_buckets(asked.keys())
		holds = sa.pending_holds({k[0] for k in asked})
		for key, qty in asked.items():
			mine = sum(flt(q) for so, q in holds.get(key, []) if so == sales_order)
			if qty > left.get(key, 0) + mine + 1e-6:
				frappe.throw(
					_("Bucket {0} has {1} stems free for this order, not {2}. Please refresh.").format(
						key[0], int(left.get(key, 0) + mine), int(qty)
					)
				)
	# an Allocate all proposal reopened and saved unchanged stays Allocate all; any change makes it Picked
	source = "Picked"
	name = frappe.db.get_value(
		PENDING, {"sales_order": sales_order, "location": location, "status": "Pending"}, "name"
	)
	if name and allocations:
		before = sorted(
			_row_key(r)
			for r in frappe.get_all(
				"Pending Allocation Row",
				filters={"parent": name, "parenttype": PENDING},
				fields=["sales_order_item", "bucket_id", "stem_length", "qty"],
			)
		)
		if before == sorted(_row_key(a) for a in allocations):
			source = frappe.db.get_value(PENDING, name, "source") or source
	return {"name": _save_pending(location, sales_order, allocations or [], teams, boxes, source)}


def _release_from(required):
	"""Complete boxes an order needs before its boxes go out: Production Settings > Release From (Boxes), or 1
	box when the order has fewer boxes than that (the rule Start Packing From (Boxes) follows)."""
	need = max(1, cint(frappe.get_cached_doc("Production Settings").get("partial_allocation_min_boxes")))
	return 1 if cint(required) < need else need


def _release_ok(boxes, full_before, required):
	"""Whether an order's complete boxes go out now. Partial allocation off: only once every box is complete.
	On: once its complete boxes after the release reach Production Settings > Release From (Boxes)."""
	if boxes <= 0:
		return False
	required = cint(required)
	if not required:
		return True
	after = min(required, cint(full_before) + cint(boxes))
	ps = frappe.get_cached_doc("Production Settings")
	allow = ps.get("allow_partial_allocation")
	if allow is not None and not cint(allow):
		return after >= required
	return after >= _release_from(required)


def _hold_reason(split, full_before, required):
	"""Why an order with this allocation sends nothing out: no complete box at all, or complete boxes the
	release rule (Production Settings) holds back -- partial allocation off, or below the release percentage."""
	release, _keep, boxes = split
	complete = sum(boxes.values()) if release else 0
	required = cint(required)
	if complete <= 0:
		return _("No complete box yet ({0} of {1} boxes complete).").format(
			min(required, cint(full_before)), required
		)
	after = min(required, cint(full_before) + complete)
	ps = frappe.get_cached_doc("Production Settings")
	allow = ps.get("allow_partial_allocation")
	if allow is not None and not cint(allow):
		return _(
			"{0} of {1} boxes would be complete; partial allocation is off, so it goes out only when all are."
		).format(after, required)
	return _(
		"{0} of {1} boxes would be complete; it is released from {2} boxes, so its mixed boxes wait."
	).format(after, required, _release_from(required))


def _drop_gone_buckets(o, location):
	"""Take off an order's allocation the rows whose bucket is no longer on a shelf with that variety and length
	(issued to another pick list, cleared, or the label reused since): the order's other rows still release.
	Saves the trimmed allocation waiting release and returns the buckets taken off."""
	rows = o.get("allocations") or []
	buckets = list({a.get("bucket_id") for a in rows if a.get("bucket_id")})
	if not buckets:
		return []
	on_shelf = {
		(r.bucket_id, r.variety, r.stem_length or "")
		for r in frappe.db.sql(
			"""SELECT si.bucket_id, si.variety, IFNULL(si.stem_length, '') AS stem_length
			   FROM `tabShelf Item` si WHERE si.bucket_id IN %(b)s AND IFNULL(si.stem_qty, 0) > 0""",
			{"b": tuple(buckets)},
			as_dict=True,
		)
	}
	gone = [
		a
		for a in rows
		if (a.get("bucket_id"), a.get("item_code"), a.get("stem_length") or "") not in on_shelf
	]
	if not gone:
		return []
	o["allocations"] = [a for a in rows if a not in gone]
	if o["allocations"]:
		_save_pending(
			location,
			o["sales_order"],
			o["allocations"],
			o.get("teams") or {},
			_pending_boxes(o["allocations"]),
			o.get("source") or "Picked",
		)
	else:
		sa.close_pending(o["sales_order"], location)
	frappe.db.commit()  # nosemgrep -- the trimmed allocation stands whatever the release does next
	return sorted({a["bucket_id"] for a in gone})


def _gate_release(release, keep, boxes, full_before, required):
	"""(release, keep, boxes) as the release sends it out. With partial allocation on (Production Settings), a
	straight line is one variety: its complete boxes always go out, each straight line a pick list of its own.
	The release percentage holds back only the mixed boxes and bunches, until the order reaches it. With partial
	allocation off the order goes out only once every box is complete. A part box never goes out."""
	if not release or _release_ok(sum(boxes.values()), full_before, required):
		return release, keep, boxes
	# partial allocation off: the order goes out only whole
	allow = frappe.get_cached_doc("Production Settings").get("allow_partial_allocation")
	if allow is not None and not cint(allow):
		return [], keep + release, {}
	straight = {k[1] for k in boxes if k[0] == "line" and boxes[k] > 0}
	out = [a for a in release if a["sales_order_item"] in straight]
	if not out:
		return [], keep + release, {}
	return (
		out,
		keep + [a for a in release if a["sales_order_item"] not in straight],
		{k: v for k, v in boxes.items() if k[0] == "line" and k[1] in straight},
	)


def _bucket_farms(allocations):
	"""{(bucket, variety, length): farm} of the shelves these allocation rows take from (the farm the stems
	come from), read once for all of them."""
	buckets = tuple({a["bucket_id"] for a in allocations if a.get("bucket_id")})
	if not buckets:
		return {}
	out = {}
	for b, v, ln, farm in frappe.db.sql(
		"""SELECT si.bucket_id, si.variety, IFNULL(si.stem_length, ''), s.farm
		FROM `tabShelf Item` si JOIN `tabShelf` s ON s.name = si.parent
		WHERE si.parenttype = 'Shelf' AND si.bucket_id IN %(b)s""",
		{"b": buckets},
	):
		out.setdefault((b, v, ln), farm)
		out.setdefault((b, v, None), farm)
	return out


def _farms_of(rows, where):
	"""{farm: stems} of these allocation rows (`where`: _bucket_farms), most stems first."""
	stems = defaultdict(float)
	for a in rows:
		k = (a.get("bucket_id"), a.get("item_code"))
		farm = where.get(k + (a.get("stem_length") or "",)) or where.get(k + (None,)) or ""
		stems[farm or _("Unknown")] += flt(a.get("qty"))
	return dict(sorted(stems.items(), key=lambda x: -x[1]))


def _summary(p):
	orders = p["orders"] if p else []
	# each order's boxes: how many it needs, and how many will be full once this is released -- counted
	# exactly as the release counts them, so a box it would hold back never shows as full
	rows = [frappe._dict(name=o["sales_order"]) for o in orders]
	sa._attach_boxes(rows)
	for o, r in zip(orders, rows, strict=True):
		split = _split_release(o["sales_order"], o["allocations"])
		o["_release"], _keep, o["_box_groups"] = _gate_release(*split, r.boxes_full, r.boxes_required)
		# why nothing goes out, for the page to say per order
		o["held_reason"] = "" if o["_release"] else _hold_reason(split, r.boxes_full, r.boxes_required)
		o["boxes"] = sum(o["_box_groups"].values())
		o["order_boxes"] = cint(r.boxes_required)
		o["full_before"] = min(cint(r.boxes_required), cint(r.boxes_full))
		o["full_after"] = min(cint(r.boxes_required), cint(r.boxes_full) + cint(o["boxes"]))
		o["releasable"] = 1 if o["_release"] else 0
		# the order lines (a straight line, a mixed box or bunch) whose complete boxes this release sends
		o["release_lines"] = sum(1 for v in o["_box_groups"].values() if v > 0)
		# the release shows only what goes out: the complete boxes and their stems
		o["release_stems"] = sum(flt(a.get("qty")) for a in o["_release"])
	where = _bucket_farms([a for o in orders for a in o["_release"]])
	return {
		"orders": [
			{
				**{k: v for k, v in o.items() if k not in ("_box_groups", "_release")},
				# the farms the released stems come from: {farm: stems}
				"farms": _farms_of(o["_release"], where),
				"lines": _line_stems(o["_release"]),
				"team_names": _team_names(o),
				# each line shows the team release gives it: chosen, planned, the order's other pick lists,
				# else the sales farm's only team -- nobody has to add a team where there is just one
				"groups": [
					g
					for g in _release_groups(
						{**o, "allocations": o["_release"], "teams": _fill_teams(o)}, o["_box_groups"]
					)
					if g.get("boxes")
				],
			}
			for o in orders
		],
		"boxes": sum(o["boxes"] for o in orders),
		"stems": sum(o["stems"] for o in orders),
	}


def _split_release(sales_order, allocations):
	"""(release, keep, boxes): the allocation rows that complete boxes -- a straight line's own boxes, a mixed
	box (its mono and mixed bunches, box_groups) only as many as its scarcest line completes, counting what is
	already on pick lists -- the rest, which stays allocated waiting for the stock that completes them, and
	{box group key: boxes the release completes}. Stems a line no longer needs (already on its pick lists)
	are in neither."""
	items = frappe.get_all(
		"Sales Order Item",
		filters={"parent": sales_order},
		fields=[
			"name",
			"parent",
			"stock_qty",
			"qty",
			"conversion_factor",
			"custom_ordered_quantity",
			"custom_number_of_boxes",
			"custom_packrate",
			"custom_packrate_mixed_box",
			"custom_mixed_box",
			"custom_mix_group",
			"custom_mix_name",
			"custom_line",
			"custom_length",
			"custom_mixed_bunch",
			"custom_bunch_group",
			"item_code",
			"idx",
		],
	)
	keys = box_keys(items)
	# a variety and the one added beside it fill the same bunches: a box counts their stems together
	slot_of = sa._slot_keys(items)
	asked = defaultdict(float)
	for a in allocations:
		asked[a["sales_order_item"]] += flt(a.get("qty"))
	per, placed, boxes_of, still = {}, {}, {}, {}
	for it in items:
		n = cint(it.custom_number_of_boxes) or 1
		per[it.name] = sa._line_capacity(it) / n
		placed[it.name] = sa._placed_stems(it.name) if asked.get(it.name) or keys[it.name][0] != "line" else 0
		boxes_of[it.name] = n
		# what the line can still take: its boxes (or what was ordered, when that is more) less its pick lists
		still[it.name] = max(0.0, max(sa._line_capacity(it), flt(it.stock_qty)) - placed[it.name])
	groups = defaultdict(list)
	for it in items:
		groups[keys[it.name]].append(it.name)

	ordered = {it.name: flt(it.stock_qty) for it in items}

	def boxes_for(u, have):
		p = sum(per[n] for n in u)
		if p <= 0:
			return boxes_of[u[0]]
		# the last part box goes when it completes the line: 95 stems in 5 boxes of 20 is 4 full boxes and a
		# fifth of 15, and the line is done -- counting whole boxes only left those 15 waiting forever
		want = sum(ordered[n] for n in u)
		if want > 0 and have >= want - 1e-6:
			return boxes_of[u[0]]
		return min(boxes_of[u[0]], int(have / p + 1e-6))

	def units_of(names):
		units = defaultdict(list)
		for n in sorted(names, key=lambda n: idx_of[n]):
			units[slot_of.get(n, n) if per[n] > 0 else n].append(n)
		return list(units.values())

	def filled(names, extra):
		return min(boxes_for(u, sum(placed[n] + extra(n) for n in u)) for u in units_of(names))

	idx_of = {it.name: cint(it.idx) for it in items}
	room, boxes = {}, {}
	for key, names in groups.items():
		if not any(asked.get(n) for n in names):
			continue
		full = filled(names, lambda n: min(asked.get(n, 0), still[n]))
		boxes[key] = max(0, full - filled(names, lambda n: 0))
		for u in units_of(names):
			if sum(per[n] for n in u) <= 0:
				for n in u:
					room[n] = asked.get(n, 0)
				continue
			if len(u) == 1:
				room[u[0]] = max(0.0, full * per[u[0]] - placed[u[0]])
				continue
			# the slot's stems for those boxes, its own variety (the earlier line) first
			budget = full * sum(per[n] for n in u) - sum(placed[n] for n in u)
			for n in u:
				room[n] = max(0.0, min(min(asked.get(n, 0), still[n]), math.floor(budget + 1e-6)))
				budget -= room[n]
	# rows in FIFO order: the oldest buckets go first, each in full, and only the line's total is rounded down
	# to whole bunches (off its youngest bucket)
	release, rest_of = [], []
	for a in allocations:
		soi = a["sales_order_item"]
		qty = flt(a.get("qty"))
		take = min(qty, max(0.0, room.get(soi, 0)))
		if take > 1e-9:
			release.append({**a, "qty": take})
			room[soi] = room.get(soi, 0) - take
		rest_of.append((a, qty - take))
	release, off = _trim_to_bunches(
		release,
		{n: k for n, k in slot_of.items() if k[0] != "line"},
		held={n: placed[n] for n in asked},
	)
	back = defaultdict(float)
	for r, cut in off:
		back[(r["sales_order_item"], r["bucket_id"], r.get("stem_length") or "")] += cut
	for r in release:
		still[r["sales_order_item"]] = still.get(r["sales_order_item"], 0) - flt(r["qty"])
	keep = []
	for a, left in rest_of:
		k = (a["sales_order_item"], a["bucket_id"], a.get("stem_length") or "")
		left += back.pop(k, 0.0)
		rest = min(left, max(0.0, still.get(a["sales_order_item"], 0)))
		if rest > 1e-9:
			keep.append({**a, "qty": rest})
			still[a["sales_order_item"]] = still.get(a["sales_order_item"], 0) - rest
	return release, keep, boxes


def _release_groups(order, boxes=None):
	"""What the order releases, as it is packed: one entry per mixed box or bunch (its varieties together,
	in the complete boxes its scarcest variety fills) and one per straight line. Each: {kind, label, boxes,
	stems, lines: [{variety, length, stems, boxes}]}. `boxes` ({box group key: boxes}, from _split_release)
	are the boxes the release completes."""
	stems = _line_stems(order["allocations"])
	if not stems:
		return []
	lines = frappe.get_all(
		"Sales Order Item",
		filters={"parent": order["sales_order"]},
		fields=[
			"name",
			"parent",
			"idx",
			"item_code",
			"custom_length",
			"stock_qty",
			"custom_number_of_boxes",
			"custom_packrate",
			"custom_packrate_mixed_box",
			"custom_mixed_box",
			"custom_mix_group",
			"custom_mix_name",
			"custom_mixed_bunch",
			"custom_bunch_group",
			"custom_line",
			"conversion_factor",
		],
		order_by="idx",
	)
	keys = box_keys(lines)
	lines = [ln for ln in lines if ln.name in stems]
	# each mixed line's bunch on its spec, the way the box is packed (Bunch 1 mixed, Bunch 4 mono ...)
	spec_rows = [
		{
			"sales_order_item": ln.name,
			"idx": ln.idx,
			"item_code": ln.item_code,
			"specification": ln.custom_line,
			"custom_mixed_box": ln.custom_mixed_box,
			"custom_mixed_bunch": ln.custom_mixed_bunch,
			"custom_bunch_group": ln.custom_bunch_group,
			"custom_mix_group": ln.custom_mix_group,
			"box_key": "|".join(str(k) for k in keys.get(ln.name, ())),
		}
		for ln in lines
		if cint(ln.custom_mixed_box) or cint(ln.custom_mixed_bunch)
	]
	sa._spec_bunches(spec_rows)
	bunch_of = {r["sales_order_item"]: r for r in spec_rows}
	groups = {}
	for ln in lines:
		key = keys[ln.name]
		per = _per_box({**ln, "original_stock_qty": ln.stock_qty}) or 0
		if key[0] == "line":
			label = "{0} {1}".format(ln.item_code, ln.custom_length or "").strip()
		elif key[0] == "box":
			label = ln.custom_mix_name or _("Mixed box {0}").format(key[1])
		else:
			label = ln.custom_mix_name or _("Mixed bunch {0}").format(str(key[1]).rsplit("::", 1)[-1])
		g = groups.setdefault(
			key,
			{
				"kind": key[0],
				"label": label,
				"stems": 0.0,
				"lines": [],
				"sois": [],
				"key": key,
				"idx": ln.idx,
				"_fills": [],
			},
		)
		g["sois"].append(ln.name)
		s = flt(stems.get(ln.name))
		# boxes as the proposal counts them: a part box that completes the line counts
		fills = math.ceil(s / per - 1e-9) if per > 0 else 0
		g["stems"] += s
		g["_fills"].append(fills)
		sb = bunch_of.get(ln.name) or {}
		if sb.get("spec_bunch"):
			part, pos = "s:" + str(sb["spec_bunch"]), sb.get("spec_bunch_pos") or 0
		elif cint(ln.custom_mixed_bunch):
			part, pos = "b:" + str(ln.custom_bunch_group or ""), 1e8
		else:
			part, pos = "m", 1e9
		g["lines"].append(
			{
				"variety": ln.item_code,
				"length": ln.custom_length or "",
				"stems": s,
				"boxes": fills,
				"part": part,
				"_pos": pos,
				"_idx": ln.idx,
				"_per": per,
				"_bunch": flt(ln.conversion_factor) or 1,
				"_slot": sb.get("spec_slot") or ln.name,
				"_bid": sb.get("spec_bunch"),
				"_type": sb.get("spec_bunch_type")
				or ("Mixed Bunch" if cint(ln.custom_mixed_bunch) else "Mono Bunch"),
			}
		)
	out = []
	for g in sorted(groups.values(), key=lambda x: x["idx"]):
		_bunch_parts(g)
		fills = g.pop("_fills")
		g.pop("idx")
		# every variety of a mix shares the same boxes
		key = g.pop("key")
		g["boxes"] = (boxes or {}).get(key, 0) if boxes is not None else (max(fills) if fills else 0)
		# the group's team: the one its lines go to ("" while any of them has none)
		teams = {(order.get("teams") or {}).get(x) or "" for x in g["sois"]}
		g["team"] = teams.pop() if len(teams) == 1 else ""
		out.append(g)
	return out


def _bunch_parts(g):
	"""Order a mix's released lines bunch by bunch, as the box is packed, and give each bunch its heading
	(`parts`: {part: "Bunch 1 · mixed · 12 stems a bunch · 9 bunches a box"}) when the box has more than one."""
	lines = sorted(g["lines"], key=lambda ln: (ln["_pos"], ln["part"], ln["_idx"]))
	order = list(dict.fromkeys(ln["part"] for ln in lines))
	heads = {}
	if g["kind"] != "line" and (len(order) > 1 or any(ln["_bid"] for ln in lines)):
		for p in order:
			members = [ln for ln in lines if ln["part"] == p]
			slots = {}
			for ln in members:
				x = slots.setdefault(ln["_slot"], [0.0, ln["_bunch"]])
				x[0] += ln["_per"]
			bunches = max((round(st / b, 2) for st, b in slots.values()), default=0)
			stems = sum(ln["_per"] for ln in members) / bunches if bunches else 0
			shape = _("{0} stems a bunch · {1} bunches a box").format(_num(round(stems, 2)), _num(bunches))
			first = members[0]
			if first["_bid"]:
				kind = _("mono") if first["_type"] == "Mono Bunch" else _("mixed")
				heads[p] = "{0} · {1} · {2}".format(_("Bunch {0}").format(first["_bid"]), kind, shape)
			elif p == "m":
				heads[p] = _("Mono bunches")
			else:
				heads[p] = "{0} · {1}".format(_("Mixed bunch {0}").format(p.rsplit("::", 1)[-1]), shape)
	for ln in lines:
		for k in ("_pos", "_idx", "_per", "_bunch", "_slot", "_bid", "_type"):
			ln.pop(k, None)
	g["lines"] = lines
	g["parts"] = heads


def _fill_teams(order, location=None):
	"""{sales_order_item: team} for every line the order releases: the one chosen for the line, else its
	planned team, else the team most of the order's other lines go to (one order is packed by one team) --
	among these lines, else among every line Allocation Planning planned -- else the team packing its other
	pick lists, else its sales farm's packing team when it has just one.
	A line is left out only when no line of the order has a team."""
	lines = list(dict.fromkeys(a["sales_order_item"] for a in order["allocations"]))
	chosen = {k: v for k, v in (order.get("teams") or {}).items() if v}
	planned = allocation_plan.planned_teams([x for x in lines if not chosen.get(x)])
	teams = {x: chosen.get(x) or planned.get(x) for x in lines if chosen.get(x) or planned.get(x)}
	if not teams and order.get("sales_order"):
		# none of these lines planned: the team Allocation Planning planned the order's other lines for (one
		# order is packed by one team) -- the most stems first
		from collections import Counter

		others = frappe.get_all("Sales Order Item", filters={"parent": order["sales_order"]}, pluck="name")
		by_team = Counter(t for t in allocation_plan.planned_teams(others).values() if t)
		if by_team:
			teams = {x: by_team.most_common(1)[0][0] for x in lines}
	if not teams and order.get("sales_order"):
		# nothing chosen or planned: the team already packing the order's other pick lists
		from collections import Counter

		had = Counter(
			t
			for t in frappe.get_all(
				"Order Pick List",
				filters={"sales_order": order["sales_order"], "docstatus": ["<", 2]},
				pluck="team",
			)
			if t
		)
		if had:
			teams = {x: had.most_common(1)[0][0] for x in lines}
	if not teams and order.get("sales_order"):
		# still none: the one packing team of the order's sales farm (Packing Teams > Sales Farm)
		from upande_packhouse.api.remote_transfer.transfer_scheduling import order_hub
		from upande_packhouse.api.v2.allocation_teams import team_sales_farms

		farm = order_hub(order["sales_order"], location or order.get("location"))
		here = [t for t, f in team_sales_farms().items() if farm and f == farm]
		if len(here) == 1:
			teams = {x: here[0] for x in lines}
	if teams and len(teams) < len(lines):
		from collections import Counter

		main = Counter(teams.values()).most_common(1)[0][0]
		teams.update({x: main for x in lines if x not in teams})
	return teams


def _team_names(order):
	"""The teams the order's lines are released to (_fill_teams); "" at the end when a line has none."""
	teams = _fill_teams(order)
	lines = {a["sales_order_item"] for a in order["allocations"]}
	return sorted(set(teams.values())) + ([""] if len(teams) < len(lines) else [])


def _line_stems(allocations):
	out = {}
	for a in allocations:
		out[a["sales_order_item"]] = out.get(a["sales_order_item"], 0) + flt(a["qty"])
	return out


def _pending(p):
	"""({sales_order_item: stems}, {sales_order: {(bucket, variety, length): stems}}) the pending allocations
	hold. Other orders' holds are already taken off the buckets each order sees, so only its own count here."""
	lines, held = {}, {}
	for o in p["orders"] if p else []:
		mine = held.setdefault(o["sales_order"], {})
		for a in o["allocations"]:
			lines[a["sales_order_item"]] = lines.get(a["sales_order_item"], 0) + flt(a["qty"])
			key = (a["bucket_id"], a["item_code"], a.get("stem_length") or "")
			mine[key] = mine.get(key, 0) + flt(a["qty"])
	return lines, held


#: What the realtime "done" message carries: the counts. The proposal and the shortages (hundreds of
#: kilobytes on a busy day) come back with the request, or the page reloads them.
LIGHT = (
	"error",
	"errors",
	"saved",
	"boxes",
	"stems",
	"new_orders",
	"new_boxes",
	"new_stems",
	"waiting",
	"held_back",
	"notes",
)


def _light(result):
	return {k: result[k] for k in LIGHT if k in result} | {"orders_count": len(result.get("orders") or [])}


def _publish(user, location, **msg):
	"""Tell the page how the job is going, and keep where it is so a page opened or refreshed while it runs
	picks the bar up again (get_day_state)."""
	key = f"sa2_day_state:{location}"
	if msg.get("done"):
		frappe.cache.delete_value(key)
		# the page also asks (get_day_state) instead of waiting on realtime, which a web page may not have
		frappe.cache.set_value(f"sa2_day_done:{location}", dict(msg), expires_in_sec=600)
	else:
		_set_state(
			location, {k: msg.get(k) for k in ("phase", "stage", "progress", "total", "order", "planned")}
		)
	frappe.publish_realtime("sa2_day_allocation", msg, user=user)


@frappe.whitelist(methods=["POST"])
def clear_page_cache(location: str):
	"""The page's Refresh: what is kept for this location between requests is read again -- the shortages and
	the Allocate all steps (kept up to SHORTAGES_KEPT, and their stamp does not see every master they read:
	specifications, items, settings), the last run's answer, the cached Production Settings and the planning
	reads shared between requests. A run still going is left alone; one that stopped reporting lets go of its
	lock."""
	if not location:
		return {"ok": False}
	frappe.cache.delete_keys(f"sa2_shortages:{location}:")
	frappe.cache.delete_keys(f"sa2_step_*:{location}:")
	frappe.cache.delete_value(f"sa2_day_done:{location}")
	if frappe.cache.get_value(f"sa2_day_allocation:{location}"):
		_run_dead(location)
	frappe.clear_document_cache("Production Settings", "Production Settings")
	frappe.cache.set_value("allocation_planning_gen", frappe.generate_hash(length=10))
	return {"ok": True}


@frappe.whitelist()
def get_day_state(location: str, since: str | None = None):
	"""Where a running Allocate all or Release at this location is ({phase, progress, total, order}), or None.
	With `since` (the page's own run), a run that has finished answers {done, ...counts} instead."""
	if not frappe.cache.get_value(f"sa2_day_allocation:{location}") or _run_dead(location):
		if since:
			done = frappe.cache.get_value(f"sa2_day_done:{location}")
			# "*": the page that sent the run follows it, whatever run id it had (one in the request has none)
			if done and (since == "*" or str(done.get("run") or "") == since):
				return done
		return None
	state = frappe.cache.get_value(f"sa2_day_state:{location}") or {"progress": 0, "total": 1, "order": ""}
	if state.get("job_id"):
		state.update(_queue_place(state["job_id"]))
	return state


def _queue_place(job_id):
	"""{"queued": True, "ahead": jobs before it} while the background job has not started, else {}."""
	from frappe.utils.background_jobs import create_job_id, get_redis_conn
	from rq.job import Job

	try:
		job = Job.fetch(create_job_id(job_id), connection=get_redis_conn())
	except Exception:
		return {}
	if job.get_status() != "queued":
		return {}
	# jobs before it in the queue (0: it is next)
	return {"queued": True, "ahead": job.get_position() or 0}


def _is_mixed_line(it):
	return bool(cint(it.get("custom_mixed_box")) or cint(it.get("custom_mixed_bunch")))


def _release_parts(release):
	"""The rows a release sends out, split so each part is allocated on its own: the straight lines together,
	then the mixed boxes and bunches together."""
	lines = {
		r.name: r
		for r in frappe.get_all(
			"Sales Order Item",
			filters={"name": ("in", list({a["sales_order_item"] for a in release}) or [""])},
			fields=["name", "custom_mixed_box", "custom_mixed_bunch"],
		)
	}
	straight = [a for a in release if not _is_mixed_line(lines.get(a["sales_order_item"]) or {})]
	mixed = [a for a in release if _is_mixed_line(lines.get(a["sales_order_item"]) or {})]
	return [part for part in (straight, mixed) if part]


def _planned_orders(sales_orders):
	"""The orders among these that Allocation Planning confirmed (a live, fulfilled or allocated plan)."""
	if not sales_orders:
		return set()
	return set(
		frappe.db.sql_list(
			"""SELECT DISTINCT sales_order FROM `tabAllocation Confirmation`
			WHERE sales_order IN %(s)s
			  AND (status IN %(kept)s OR (status = 'Released' AND release_reason = 'Allocated'))""",
			{"s": tuple(sales_orders), "kept": (*allocation_plan.LIVE, "Fulfilled")},
		)
	)


def _run_day(
	location, delivery_start, delivery_end, farms, user, bypass_orders=(), box_type=None, only_planned=False
):
	"""`box_type` "straight" or "mixed": only those lines are allocated; the other type's rows of earlier
	Allocate all proposals are kept as they were (their buckets stay theirs). `only_planned`: only orders
	Allocation Planning confirmed (the automatic runs)."""
	steps = {"total": 1}

	# allocating is the first half of the bar, the shortages check the second
	def plan_progress(done, total, order, planned=None):
		_stop_if_cancelled(location)
		steps["total"] = 2 * total + 1
		_publish(
			user,
			location,
			phase="propose",
			stage="allocate",
			progress=done,
			total=steps["total"],
			order=order,
			planned=planned or {},
		)

	def short_progress(done, total, order):
		_stop_if_cancelled(location)
		_publish(
			user,
			location,
			phase="propose",
			stage="shortages",
			progress=total + 1 + done,
			total=2 * total + 1,
			order=order,
		)

	# a cancel undoes only this run: what it saved (and committed) goes, the rest the rollback restores
	ran = {"saved": [], "committed": False}
	try:
		_publish(user, location, phase="propose", stage="prepare", progress=0, total=1, order="")
		# Allocate is a fresh allocation: it replaces every proposal of the window waiting release, hand picks
		# included, and plans every order from what is saved (never skipping one that held picks)
		stale_filters = {
			"status": "Pending",
			"location": location,
			"delivery_date": ("between", _window(delivery_start, delivery_end)),
		}
		if _scoped():
			# filtered: only the orders the page's filters keep have their last proposal replaced
			stale_filters["sales_order"] = (
				"in",
				list(_orders_in_group(frappe.get_all(PENDING, filters=stale_filters, pluck="sales_order")))
				or [""],
			)
		stale = frappe.get_all(PENDING, filters=stale_filters, pluck="name")
		# one box type only: the other type's rows of those proposals are kept, and their buckets are not offered
		kept, kept_taken = defaultdict(list), {}
		if box_type and stale:
			rows = frappe.get_all(
				"Pending Allocation Row",
				filters={"parent": ("in", stale), "parenttype": PENDING},
				fields=[
					"parent",
					"sales_order_item",
					"item_code",
					"bucket_id",
					"stem_length",
					"qty",
					"team",
					"length_status",
					"downgrade_reason",
					"warehouse",
					"uom",
					"stock_uom",
					"conversion_factor",
				],
			)
			flags = {
				r.name: r
				for r in frappe.get_all(
					"Sales Order Item",
					filters={"name": ("in", list({r.sales_order_item for r in rows}) or [""])},
					fields=["name", "parent", "custom_mixed_box", "custom_mixed_bunch"],
				)
			}
			for r in rows:
				line = flags.get(r.sales_order_item)
				if not line or (_is_mixed_line(line) == (box_type == "mixed")):
					continue
				kept[line.parent].append(dict(r))
				k = (r.bucket_id, r.item_code, r.stem_length or "")
				kept_taken[k] = kept_taken.get(k, 0.0) + flt(r.qty)
		if stale:
			# nothing links to a proposal: its rows and itself go in two statements
			frappe.db.delete("Pending Allocation Row", {"parent": ("in", stale), "parenttype": PENDING})
			frappe.db.delete(PENDING, {"name": ("in", stale)})
		window_orders = _orders(location, delivery_start, delivery_end)
		if only_planned:
			planned = _planned_orders([o.name for o in window_orders])
			window_orders = [o for o in window_orders if o.name in planned]
		# the orders the planner confirmed take buckets of any cut stage; the rest only their own
		was_type, frappe.flags.sa2_box_type = frappe.flags.sa2_box_type, box_type
		try:
			orders, errors, lines, taken = _plan_day(
				location,
				delivery_start,
				delivery_end,
				farms,
				plan_progress,
				(),
				window_orders,
				taken=kept_taken,
				bypass_orders=bypass_orders,
			)
		finally:
			frappe.flags.sa2_box_type = was_type
		_publish(
			user,
			location,
			phase="propose",
			stage="save",
			progress=len(window_orders),
			total=steps["total"],
			order="",
		)
		for k, o in enumerate(orders, 1):
			_stop_if_cancelled(location)
			_publish(
				user,
				location,
				phase="propose",
				stage="save",
				progress=len(window_orders),
				total=steps["total"],
				order="{0}/{1} · {2}".format(k, len(orders), o.get("order_name") or o["sales_order"]),
			)
			other = kept.pop(o["sales_order"], [])
			ran["saved"].append(
				_save_pending(
					location,
					o["sales_order"],
					o["allocations"] + other,
					{
						**{r["sales_order_item"]: r.get("team") for r in other if r.get("team")},
						**(o["teams"] or {}),
					},
					o["boxes"],
					"Allocate all",
					order=o,
				)
			)
		# the other type's boxes of orders this run gave nothing to
		for so, rows in kept.items():
			ran["saved"].append(
				_save_pending(
					location,
					so,
					rows,
					{r["sales_order_item"]: r.get("team") for r in rows if r.get("team")},
					0,
					"Allocate all",
				)
			)
		# the proposal is what the planner reviews next: it must outlive the job
		frappe.db.commit()  # nosemgrep
		ran["committed"] = True
		p = _proposal(location, delivery_start, delivery_end)
		result = {
			**_summary(p),
			"new_orders": len(orders),
			"new_boxes": sum(o["boxes"] for o in orders),
			"new_stems": sum(o["stems"] for o in orders),
			"shortages": _shortages(
				location,
				delivery_start,
				delivery_end,
				farms,
				errors,
				_pending(p),
				orders=window_orders,
				lines=lines,
				held_all=taken,
				progress=short_progress,
			),
		}
		_keep_shortages(location, delivery_start, delivery_end, farms, result["shortages"])
		# the steps that follow (cut stage, substitutes, downgrades) are read in the background, so this
		# request ends as soon as the allocation is saved and the steps open at once when they are ready
		frappe.enqueue(
			f"{__name__}._precompute_job",
			queue="short",
			enqueue_after_commit=True,
			location=location,
			delivery_start=delivery_start,
			delivery_end=delivery_end,
			farms=farms,
			**_scope_kw(),
		)
	except RunCancelled:
		# undone: nothing this run wrote is kept. Before its save is committed the rollback is enough (the earlier
		# proposals come back with it); after it, the proposals this run saved go (their buckets are free again)
		frappe.db.rollback()
		if ran["committed"]:
			for name in [n for n in ran["saved"] if n]:
				if frappe.db.exists(PENDING, name):
					frappe.delete_doc(PENDING, name, ignore_permissions=True, force=True)
			frappe.db.commit()  # nosemgrep -- the undo must outlive the request
		result = {"cancelled": True}
	except Exception as e:
		frappe.log_error("Sales Allocation v2: auto-allocate all failed", frappe.get_traceback())
		result = {"error": str(e)}
	finally:
		frappe.cache.delete_value(f"sa2_day_allocation:{location}")
		frappe.cache.delete_value(f"sa2_day_cancel:{location}")
	_publish(user, location, phase="propose", done=True, **_light(result))
	return {"phase": "propose", "done": True, **result}


def _own_pending_by_bucket(sales_orders):
	"""{(sales order, bucket, variety, length): stems} its own proposal waiting release holds."""
	if not sales_orders:
		return {}
	return {
		(so, bucket, variety, length): flt(qty)
		for so, bucket, variety, length, qty in frappe.db.sql(
			"""SELECT p.sales_order, r.bucket_id, r.item_code, IFNULL(r.stem_length, ''), SUM(r.qty)
			FROM `tabPending Allocation Row` r
			JOIN `tabPending Allocation` p ON p.name = r.parent AND r.parenttype = 'Pending Allocation'
			WHERE p.status = 'Pending' AND p.sales_order IN %(so)s
			GROUP BY p.sales_order, r.bucket_id, r.item_code, IFNULL(r.stem_length, '')""",
			{"so": tuple(sales_orders)},
		)
	}


def _downgrade_options(lines, proposed, taken):
	"""_downgrade_offers, leaving out every mixed box the downgrades still cannot complete: its lines get no
	longer stems (they would sit on a box that never closes), and what they would have taken goes to the lines
	after them. Read again until no box is left out."""
	skip = set()
	for _pass in range(6):
		out = _downgrade_offers(lines, proposed, taken, skip)
		dead = _boxes_left_open(lines, proposed, out) - skip
		if not dead:
			return out
		skip |= dead
	return [o for o in out if o["sales_order_item"] not in skip]


def _boxes_left_open(lines, proposed, offers):
	"""{sales_order_item} of the mixed boxes that the offered downgrades add no complete box to: each slot
	counted with what it holds, the stems its own length (or a longer one it may take without a reason) has
	free, and the downgrades offered to it."""
	dg = defaultdict(float)
	for o in offers:
		dg[o["sales_order_item"]] += flt(o["stems"])
	out = set()
	for _so, (_order, items) in lines.items():
		groups = defaultdict(list)
		for item in items:
			groups[_box_key(item)].append(item)
		for members in groups.values():
			members = [m for m in members if _per_box(m) > 0]
			if not _is_box(members) or not any(dg.get(m["sales_order_item"]) for m in members):
				continue

			def have(m):
				return flt(m.get("total_allocated_qty")) + flt(proposed.get(m["sales_order_item"], 0))

			def can(m):
				own = sum(
					flt(b.get("available_qty"))
					for b in m.get("batches") or []
					if b.get("length_status") != "downgrade" or _downgrade_ok(m, b)
				)
				return min(
					max(0.0, _left(m) - flt(proposed.get(m["sales_order_item"], 0))),
					own + dg.get(m["sales_order_item"], 0),
				)

			held = possible = None
			for u in _units(members):
				per = sum(_per_box(m) for m in u)
				h = int(sum(have(m) for m in u) / per + 1e-6)
				p_ = int(sum(have(m) + can(m) for m in u) / per + 1e-6)
				held = h if held is None else min(held, h)
				possible = p_ if possible is None else min(possible, p_)
			if possible is not None and possible <= held:
				out |= {m["sales_order_item"] for m in members}
	return out


def _downgrade_offers(lines, proposed, taken, skip=()):
	"""Every line still short after both passes that longer stems on the shelves could fill: [{sales_order,
	order_name, customer, sales_order_item, variety, ordered_length, length, stems, buckets: [{bucket_id,
	qty}], shorts: [{order_name, stems}]}]. `shorts`: the orders that ordered that longer length themselves
	and would be left short if it went to this line (what the longer length has beyond their own need is
	given first)."""
	free, need_at = {}, defaultdict(float)
	# each order's view of a bucket leaves out what the other orders' proposals hold, not its own: a bucket is
	# only as free as its tightest view, each less its own order's proposal -- the view of the order holding it
	# would offer it to another order, and apply_downgrades (reading that order's view) would find no room
	own = _own_pending_by_bucket(list(lines))
	for so, (order, items) in lines.items():
		for item in items:
			left = _left(item) - proposed.get(item["sales_order_item"], 0)
			if left > 1e-9:
				need_at[(item["item_code"], item.get("required_length") or "")] += left
			for b in item.get("batches") or []:
				key = (b["bucket_id"], item["item_code"], b.get("stem_length") or "")
				here = max(0.0, flt(b.get("available_qty")) - own.get((so, *key), 0) - taken.get(key, 0))
				free[key] = min(free[key], here) if key in free else here
	# what each longer length has left once the orders that ordered it are covered
	stock_at = defaultdict(float)
	for (_b, v, length), q in free.items():
		stock_at[(v, length)] += q
	spare = {k: max(0.0, q - need_at.get(k, 0)) for k, q in stock_at.items()}
	who_at = defaultdict(list)
	for _so, (order, items) in lines.items():
		for item in items:
			left = _left(item) - proposed.get(item["sales_order_item"], 0)
			if left > 1e-9:
				who_at[(item["item_code"], item.get("required_length") or "")].append(
					(order.get("custom_order_name") or order.name, left)
				)
	out, used = [], defaultdict(float)
	# a remote farm's bucket is requested whole: it goes to one order only
	remote_owner = {k[1]: v for k, v in taken.items() if isinstance(k, tuple) and k[0] == "remote_owner"}
	# the longest length ordered first: what a longer length has left goes to the next longest before the shortest
	ranked = sorted(
		((order, item) for _so, (order, items) in lines.items() for item in items),
		key=lambda x: -(sa._parse_cm(x[1].get("required_length")) or 0),
	)
	for order, item in ranked:
		if item["sales_order_item"] in skip:
			continue
		left = _left(item) - proposed.get(item["sales_order_item"], 0)
		if left <= 1e-9:
			continue
		per_bunch = flt(item.get("conversion_factor")) or 1
		lengths = sorted(
			{
				b.get("stem_length") or ""
				for b in item.get("batches") or []
				if b.get("length_status") == "downgrade" and b.get("downgrade_approval") != "amber_expired"
			},
			key=lambda x: sa._parse_cm(x) or 0,
		)
		for length in lengths:
			if left <= 1e-9:
				break
			buckets, got = [], 0.0
			for b in item.get("batches") or []:
				if b.get("length_status") != "downgrade" or (b.get("stem_length") or "") != length:
					continue
				remote = _moves(item, b)
				if remote and remote_owner.get(b["bucket_id"], order.name) != order.name:
					continue
				key = (b["bucket_id"], item["item_code"], length)
				avail = free.get(key, 0) - used[key]
				take = min(avail, left - got)
				if take <= 0:
					continue
				buckets.append({"bucket_id": b["bucket_id"], "qty": take, "_key": key, "_remote": remote})
				got += take
				if got >= left - 1e-9:
					break
			stems = math.floor(got / per_bunch + 1e-9) * per_bunch
			if stems <= 0:
				continue
			# trim the buckets to whole bunches
			over = got - stems
			while over > 1e-9 and buckets:
				cut = min(over, buckets[-1]["qty"])
				buckets[-1]["qty"] -= cut
				over -= cut
				if buckets[-1]["qty"] <= 1e-9:
					buckets.pop()
			for x in buckets:
				used[x.pop("_key")] += x["qty"]
				if x.pop("_remote"):
					remote_owner[x["bucket_id"]] = order.name
			k = (item["item_code"], length)
			short_by = max(0.0, stems - spare.get(k, 0))
			spare[k] = max(0.0, spare.get(k, 0) - stems)
			shorts = []
			if short_by > 0:
				rest = short_by
				for name, n in who_at.get(k, []):
					if rest <= 0:
						break
					shorts.append({"order_name": name, "stems": min(n, rest), "length": length})
					rest -= min(n, rest)
			out.append(
				{
					"sales_order": order.name,
					"order_name": order.get("custom_order_name") or order.name,
					"customer": order.customer,
					"sales_order_item": item["sales_order_item"],
					"variety": item["item_code"],
					"ordered_length": item.get("required_length") or "",
					"length": length,
					"stems": stems,
					"buckets": buckets,
					"shorts": shorts,
				}
			)
			left -= stems
	return out


def _cut_stage_options(more, lines):
	"""The orders the cut-stage pass could fill, each line with the stems it would take and the cut stages
	of those buckets against the one its specification asks for: [{sales_order, order_name, customer, boxes,
	stems, lines: [{variety, length, cut_stage, stages, stems}], allocations}]."""
	stage_of = {}
	for _so, (_order, items) in lines.items():
		for item in items:
			for b in item.get("batches") or []:
				stage_of[b["bucket_id"]] = b.get("cut_stage") or ""
	out = []
	for o in more:
		order, items = lines.get(o["sales_order"], (None, []))
		by_line = {i["sales_order_item"]: i for i in items}
		per = defaultdict(lambda: {"stems": 0.0, "stages": set()})
		for a in o["allocations"]:
			x = per[a["sales_order_item"]]
			x["stems"] += flt(a["qty"])
			if stage_of.get(a["bucket_id"]):
				x["stages"].add(stage_of[a["bucket_id"]])
		out.append(
			{
				"sales_order": o["sales_order"],
				"order_name": (order or {}).get("custom_order_name") or o["sales_order"],
				"customer": o["customer"],
				"boxes": o["boxes"],
				"stems": o["stems"],
				"lines": [
					{
						"sales_order_item": soi,
						"variety": (by_line.get(soi) or {}).get("item_code") or "",
						"length": (by_line.get(soi) or {}).get("required_length") or "",
						"cut_stage": (by_line.get(soi) or {}).get("custom_cut_stage") or "",
						"stages": sorted(x["stages"]),
						"stems": x["stems"],
					}
					for soi, x in per.items()
				],
				"allocations": o["allocations"],
			}
		)
	return out


def _free_for(location, sales_order, bypass=True, farms=None):
	"""{(bucket, variety, length): stems still free for this order's lines} as allocation reads it now, from
	the farms the run took stock from (`farms`; the location's sales farms when none)."""
	return {
		(b["bucket_id"], i["item_code"], b.get("stem_length") or ""): flt(b.get("available_qty"))
		for i in sa.get_sales_order_items_with_buckets(
			sales_order, location, selected_farms=farms, bypass_cut_stage=1 if bypass else 0
		)
		or []
		for b in i.get("batches") or []
	}


def _left_on_buckets(keys):
	"""{(bucket, variety, length): stems no one holds}: on the shelf, less outstanding allocations and every
	allocation waiting release -- this order's own included. The order's own view (get_sales_order_items_
	with_buckets) leaves its own waiting rows in, so a step adding to an order counted them twice."""
	keys = {k for k in keys if k and k[0]}
	if not keys:
		return {}
	buckets = tuple({k[0] for k in keys})
	shelf = defaultdict(float)
	for b, v, ln, q in frappe.db.sql(
		"""SELECT si.bucket_id, si.variety, IFNULL(si.stem_length, ''), SUM(si.stem_qty) FROM `tabShelf Item` si
		WHERE si.parenttype = 'Shelf' AND si.bucket_id IN %(b)s GROUP BY si.bucket_id, si.variety, IFNULL(si.stem_length, '')""",
		{"b": buckets},
	):
		shelf[(b, v, ln)] += flt(q)
	held = defaultdict(float)
	for b, v, ln, q in frappe.db.sql(
		"""SELECT bas.bucket_id, bas.item_code, IFNULL(bas.stem_length, ''), SUM(ba.quantity_allocated)
		FROM `tabBucket Allocations` ba JOIN `tabBucket Allocation Status` bas ON bas.name = ba.parent
		WHERE bas.bucket_id IN %(b)s AND ba.cancelled = 0 AND IFNULL(ba.issued, 0) = 0
		GROUP BY bas.bucket_id, bas.item_code, IFNULL(bas.stem_length, '')""",
		{"b": buckets},
	):
		held[(b, v, ln)] += flt(q)
	for key, rows in sa.pending_holds(set(buckets)).items():
		held[key] += sum(flt(q) for _so, q in rows)
	return {k: max(0.0, shelf.get(k, 0) - held.get(k, 0)) for k in keys}


def _add_checked(location, sales_order, rows, farms=None, whole_bunches=True):
	"""Add allocation rows to an order's Allocate all proposal, each cut to what its bucket still has free
	(something taken since is not taken twice). Returns the stems added."""
	# read from the same farms the rows were planned on: the sales farms alone left out every remote bucket
	free, keep = _free_for(location, sales_order, farms=farms), []
	left = _left_on_buckets(free.keys())
	free = {k: min(v, left.get(k, 0)) for k, v in free.items()}
	for r in rows:
		key = (r["bucket_id"], r["item_code"], r.get("stem_length") or "")
		qty = min(flt(r.get("qty")), free.get(key, 0))
		if qty <= 0:
			continue
		free[key] -= qty
		keep.append({**r, "qty": qty})
	if whole_bunches:
		keep, _off = _trim_to_bunches(keep, held=_released_of(keep))
	if keep:
		_add_pending(location, sales_order, keep, {}, source="Allocate all")
	return sum(flt(r["qty"]) for r in keep)


def _bypass_plan(location, delivery_start, delivery_end, farms, only=None):
	"""After Allocate all is saved: what buckets of any cut stage add to the window's orders on top of their
	proposal (`only`: just these orders). An order holding hand picks goes on from them: they count as
	allocated (prior), never skipped."""
	orders = [o for o in _orders(location, delivery_start, delivery_end) if only is None or o.name in only]
	prior = defaultdict(float)
	# every line's stems waiting release, in one read
	for soi, qty in frappe.db.sql(
		"""SELECT r.sales_order_item, SUM(r.qty)
		FROM `tabPending Allocation Row` r
		JOIN `tabPending Allocation` p ON p.name = r.parent AND r.parenttype = %(pending)s
		JOIN `tabSales Order Item` soi ON soi.name = r.sales_order_item
		WHERE p.status = 'Pending' AND soi.parent IN %(orders)s
		GROUP BY r.sales_order_item""",
		{"pending": PENDING, "orders": tuple(o.name for o in orders) or ("",)},
	):
		prior[soi] = flt(qty)
	out, _errors, lines, _taken = _plan_day(
		location, delivery_start, delivery_end, farms, None, (), orders, bypass=True, prior=prior
	)
	# only buckets of another cut stage than the line asks for: stock at the right cut stage is the normal
	# allocation's, never something to bypass for
	stage_of, want = {}, {}
	for _so, (_order, items) in lines.items():
		for item in items:
			# spec_cut_stage: the line's cut stage where it applies (Standard Roses only)
			want[item["sales_order_item"]] = item.get("spec_cut_stage") or ""
			for b in item.get("batches") or []:
				stage_of[b["bucket_id"]] = b.get("cut_stage") or ""
	kept = []
	for o in out:
		o["allocations"] = [
			a
			for a in o["allocations"]
			if want.get(a["sales_order_item"])
			and not sa._cut_stage_fits(
				stage_of.get(a["bucket_id"], want[a["sales_order_item"]]), want[a["sales_order_item"]]
			)
		]
		if o["allocations"]:
			o["stems"] = sum(flt(a["qty"]) for a in o["allocations"])
			kept.append(o)
	return kept, lines


@frappe.whitelist()
def get_cut_stage_candidates(
	location: str,
	delivery_start: str,
	delivery_end: str | None = None,
	selected_farms: str | list | None = None,
	sales_orders: str | list | None = None,
	item_group: str | None = None,
):
	"""After Allocate all: the orders still short that buckets of another cut stage would fill, for the
	planner to confirm. Nothing is saved. `sales_orders`: just these (Auto-allocate order)."""
	_use_group(item_group)
	farms = _farms(selected_farms)
	only = _only(sales_orders)
	if only:
		return _cut_stage_candidates(location, delivery_start, delivery_end, farms, only)
	return _kept_step(
		"cutstage",
		location,
		delivery_start,
		delivery_end,
		farms,
		lambda: _cut_stage_candidates(location, delivery_start, delivery_end, farms),
	)


def _kept_step(step, location, delivery_start, delivery_end, farms, compute):
	"""A step of Allocate all, read by the Allocate all job itself once it has saved and kept until anything
	it reads changes (the same stamp as the shortages): the step opens at once."""
	key = _shortages_key(location, delivery_start, delivery_end, farms).replace(
		"sa2_shortages:", f"sa2_step_{step}:", 1
	)
	kept = frappe.cache.get_value(key)
	if kept is not None:
		return kept
	out = compute()
	frappe.cache.set_value(key, out, expires_in_sec=SHORTAGES_KEPT)
	return out


def _precompute_job(location, delivery_start, delivery_end, farms=None, item_group=None, order_filters=None):
	_use_group(item_group, order_filters or {})
	_precompute_steps(location, delivery_start, delivery_end, farms, lambda _stage: None)


def _precompute_steps(location, delivery_start, delivery_end, farms, publish):
	"""Read the steps that follow Allocate all (cut stage, substitutes, downgrades) while its job still
	runs, so each opens at once. A step that cannot be read here is read when it opens."""
	try:
		_read_steps(location, delivery_start, delivery_end, farms, publish)
	except Exception:
		frappe.log_error("Sales Allocation v2: reading the Allocate all steps failed", frappe.get_traceback())


def _read_steps(location, delivery_start, delivery_end, farms, publish):
	publish("cutcheck")
	_kept_step(
		"cutstage",
		location,
		delivery_start,
		delivery_end,
		farms,
		lambda: _cut_stage_candidates(location, delivery_start, delivery_end, farms),
	)
	publish("substitutes")
	lines = _window_lines(location, delivery_start, delivery_end, farms=farms)
	_kept_step(
		"substitutes",
		location,
		delivery_start,
		delivery_end,
		farms,
		lambda: _substitute_candidates(location, lines),
	)
	publish("downgrades")
	_kept_step(
		"downgrades",
		location,
		delivery_start,
		delivery_end,
		farms,
		lambda: _downgrade_options(lines, {}, {}),
	)


def _only(sales_orders):
	"""The orders a step is scoped to, or None for the whole window."""
	if isinstance(sales_orders, str):
		sales_orders = json.loads(sales_orders or "[]")
	return set(sales_orders) if sales_orders else None


def _cut_stage_candidates(location, delivery_start, delivery_end, farms, only=None):
	more, lines = _bypass_plan(location, delivery_start, delivery_end, farms, only)

	def other_stage(line):
		want = line["cut_stage"]
		return want and any(not sa._cut_stage_fits(st, want) for st in line["stages"])

	return [
		{k: v for k, v in o.items() if k != "allocations"}
		for o in _cut_stage_options(more, lines)
		if any(other_stage(line) for line in o["lines"])
	]


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def apply_cut_stage(
	location: str,
	delivery_start: str,
	delivery_end: str | None = None,
	sales_orders: str | list | None = None,
	selected_farms: str | list | None = None,
	item_group: str | None = None,
):
	"""Allocate buckets of any cut stage to the orders the planner confirmed, on top of their Allocate all
	proposal."""
	_use_group(item_group)
	if isinstance(sales_orders, str):
		sales_orders = json.loads(sales_orders or "[]")
	want = set(sales_orders or [])
	if not want:
		return {"stems": 0, "orders": 0}
	farms = _farms(selected_farms)
	more, _lines = _bypass_plan(location, delivery_start, delivery_end, farms, want)
	added, n = 0.0, 0
	for o in more:
		got = _add_checked(location, o["sales_order"], o["allocations"], farms)
		added += got
		n += 1 if got else 0
	frappe.db.commit()  # nosemgrep
	return {"stems": added, "orders": n}


def _window_lines(location, delivery_start, delivery_end, bypass=True, farms=None):
	"""{sales_order: (order, its lines)} of the window with what is waiting release counted as allocated:
	the state after Allocate all, for the steps that follow it, from the farms it took stock from. An order
	holding hand picks is read too: its picks count as allocated, so the steps go on from where they reached."""
	out = {}
	# shelf stock only, as Allocate all reads it: what is still arriving and downgrade conflicts are the
	# page's own view, and no step reads them
	was_planning, frappe.flags.sa2_planning = frappe.flags.sa2_planning, True
	try:
		orders = _orders(location, delivery_start, delivery_end)
		sa.prefetch_orders([o.name for o in orders], location, farms)
		read = {
			o.name: sa.get_sales_order_items_with_buckets(
				o.name, location, selected_farms=farms, bypass_cut_stage=1 if bypass else 0
			)
			or []
			for o in orders
		}
		# still in the pass: the stems waiting release come from what it read for every line
		for order in orders:
			items = read[order.name]
			for item in items:
				item["customer"] = order.customer
				item["total_allocated_qty"] = flt(item.get("total_allocated_qty")) + _pending_stems(
					item["sales_order_item"]
				)
			_hold_to_plan(items)
			out[order.name] = (order, items)
	finally:
		frappe.flags.sa2_planning = was_planning
		if not was_planning:
			sa.end_planning_memo()
	return out


@frappe.whitelist()
def get_substitute_candidates(
	location: str,
	delivery_start: str,
	delivery_end: str | None = None,
	selected_farms: str | list | None = None,
	item_group: str | None = None,
):
	"""Every line of the window still short once Allocate all's proposal is counted, that another variety
	(the specification's, or the same colour) has free stock for: [{sales_order, order_name, sales_order_item,
	variety, length, short, mixed, options: [{variety, free, color}], ...the line's numbers}]."""
	_use_group(item_group)
	farms = _farms(selected_farms)
	return _kept_step(
		"substitutes",
		location,
		delivery_start,
		delivery_end,
		farms,
		lambda: _substitute_candidates(
			location, _window_lines(location, delivery_start, delivery_end, farms=farms)
		),
	)


@frappe.whitelist()
def get_order_substitute_candidates(
	location: str, sales_order: str, selected_farms: str | list | None = None
):
	"""The substitutes step for one order, read again after one of its lines changed."""
	order = frappe.db.get_value(
		"Sales Order", sales_order, ["name", "customer", "custom_order_name"], as_dict=True
	)
	if not order:
		return []
	was_planning, frappe.flags.sa2_planning = frappe.flags.sa2_planning, True
	try:
		items = (
			sa.get_sales_order_items_with_buckets(
				sales_order, location, selected_farms=_farms(selected_farms), bypass_cut_stage=1
			)
			or []
		)
	finally:
		frappe.flags.sa2_planning = was_planning
		if not was_planning:
			sa.end_planning_memo()
	for item in items:
		item["customer"] = order.customer
		item["total_allocated_qty"] = flt(item.get("total_allocated_qty")) + _pending_stems(
			item["sales_order_item"]
		)
	_hold_to_plan(items)
	return _substitute_candidates(location, {sales_order: (order, items)})


def _sub_memo():
	"""What reading many lines' substitutes at once reads only once (stock, crops, allocated stems), or None
	outside such a read."""
	return getattr(frappe.local, "sa2_sub_memo", None)


def _stock_of(farms, varieties):
	"""Stock rows of these varieties on these farms: once per farm set while a memo is open."""
	from upande_packhouse.api.v2.core import stock

	memo = _sub_memo()
	if memo is None:
		return stock.bucket_rows(farms=farms, varieties=varieties) if varieties else []
	key = ("stock", tuple(sorted(farms or [])))
	if key not in memo:
		by = defaultdict(list)
		rows = stock.bucket_rows(farms=farms)
		for row in rows:
			by[row.variety].append(row)
		memo[key] = by
		# the remote buckets' owners in one read, not line by line
		_owned_elsewhere([r for r in rows if flt(r.allocatable) > 0], None)
	return [row for v in varieties or [] for row in memo[key].get(v, [])]


def _waiting_release():
	"""{(bucket, variety, length): stems} that allocations waiting release hold: still free on the shelf, but
	no other line can take them."""
	memo = _sub_memo()
	if memo is not None and "waiting" in memo:
		return memo["waiting"]
	out = defaultdict(float)
	for bucket, variety, length, qty in frappe.db.sql(
		"""SELECT r.bucket_id, r.item_code, IFNULL(r.stem_length, ''), SUM(r.qty)
		FROM `tabPending Allocation Row` r
		JOIN `tabPending Allocation` p ON p.name = r.parent AND r.parenttype = 'Pending Allocation'
		WHERE p.status = 'Pending'
		GROUP BY r.bucket_id, r.item_code, IFNULL(r.stem_length, '')"""
	):
		out[(bucket, variety, length)] += flt(qty)
	if memo is not None:
		memo["waiting"] = out
	return out


def _free_now(row, owned=(), waiting=None):
	"""A stock row's allocatable stems less what allocations waiting release hold of it; none of a remote
	bucket another order holds (`owned`: it is requested whole). `waiting`: _waiting_release() read once
	by a caller going over many rows."""
	if row.bucket_id in owned:
		return 0.0
	if waiting is None:
		waiting = _waiting_release()
	return max(
		0.0, flt(row.allocatable) - waiting.get((row.bucket_id, row.variety, row.stem_length or ""), 0)
	)


def _owned_elsewhere(rows, sales_order):
	"""Remote farm buckets among `rows` that another order holds: requested whole, nothing of them is free."""
	memo = _sub_memo()
	if memo is not None:
		sales = memo.get("sales_shelf_farms")
		if sales is None:
			farm_config = sa._get_production_config()["farm_config"]
			sales = memo["sales_shelf_farms"] = {f for f, c in farm_config.items() if c.get("sales_shelf")}
		remote = {r.bucket_id for r in rows if r.shelf_farm not in sales}
	else:
		farm_config = sa._get_production_config()["farm_config"]
		remote = {r.bucket_id for r in rows if not farm_config.get(r.shelf_farm, {}).get("sales_shelf")}
	if not remote:
		return set()
	if memo is None:
		owners = sa.remote_bucket_owners(remote)
	else:
		# each bucket's owners read once over all the lines
		known = memo.setdefault("owners", {})
		ask = [b for b in remote if b not in known]
		if ask:
			found = sa.remote_bucket_owners(ask)
			for b in ask:
				known[b] = found.get(b) or set()
		return {b for b in remote if known[b] and known[b] != {sales_order}}
	return {b for b, sos in owners.items() if sos - {sales_order}}


def _crops():
	from upande_packhouse.api.v2.allocation_teams import crop_of_groups

	memo = _sub_memo()
	if memo is None:
		return crop_of_groups()
	if "crops" not in memo:
		memo["crops"] = crop_of_groups()
	return memo["crops"]


def _held_stems(soi):
	"""Released plus waiting release for a line."""
	memo = _sub_memo()
	if memo is not None and ("held", soi) in memo:
		return memo[("held", soi)]
	v = flt(sa._cumulative_allocated_stems(soi)) + _pending_stems(soi)
	if memo is not None:
		memo[("held", soi)] = v
	return v


def _substitute_candidates(location, lines):
	frappe.local.sa2_sub_memo = {}
	# a read-only pass over the window: each line's allocations and waiting stems read once for all of them
	was_planning, frappe.flags.sa2_planning = frappe.flags.sa2_planning, True
	try:
		sa.prefetch_orders(list(lines), location, stock=False)
		memo = frappe.local.sa2_sub_memo
		sois = [i["sales_order_item"] for _o, items in lines.values() for i in items]
		memo["soi"] = {
			r.name: r
			for r in frappe.get_all(
				"Sales Order Item",
				filters={"name": ("in", sois or [""])},
				fields=[
					"name",
					"parent",
					"item_code",
					"custom_length",
					"custom_line",
					"item_group",
					"stock_qty",
					"custom_number_of_boxes",
					"conversion_factor",
					"custom_mixed_box",
					"custom_mixed_bunch",
				],
			)
		}
		memo["customer"] = {so: o.customer for so, (o, _items) in lines.items()}
		order_lines = {}
		for r in frappe.db.sql(
			"SELECT * FROM `tabSales Order Item` WHERE parent IN %(p)s ORDER BY parent, idx",
			{"p": tuple(lines) or ("",)},
			as_dict=True,
		):
			order_lines.setdefault(r.parent, []).append(r)
		memo["order_lines"] = order_lines
		return _substitute_candidates_now(location, lines)
	finally:
		frappe.local.sa2_sub_memo = None
		frappe.flags.sa2_planning = was_planning
		if not was_planning:
			sa.end_planning_memo()


def _substitute_candidates_now(location, lines):
	out = []
	for so, (order, items) in lines.items():
		for item in items:
			short = _left(item)
			if short <= 1e-9:
				continue
			sub = get_shortage_substitutes(item["sales_order_item"], location)
			opts = [o for o in sub["options"] if o["free"] > 0]
			if not opts:
				continue
			out.append(
				{
					"sales_order": so,
					"order_name": order.get("custom_order_name") or so,
					"customer": order.customer,
					"sales_order_item": item["sales_order_item"],
					"short": short,
					# a line in a mix: which mix and how many boxes it has, so two mixes of one order read apart
					"mix": (item.get("custom_mix_name") or _("Mix {0}").format(item.get("custom_mix_group")))
					if cint(item.get("custom_mixed_box")) and item.get("custom_mix_group")
					else (
						_("Bunch mix {0}").format(item.get("custom_bunch_group"))
						if cint(item.get("custom_mixed_bunch")) and item.get("custom_bunch_group")
						else ""
					),
					"boxes": cint(item.get("custom_number_of_boxes")),
					"mix_group": (
						f"box:{item.get('custom_mix_group')}"
						if cint(item.get("custom_mixed_box")) and item.get("custom_mix_group")
						else f"bunch:{item.get('custom_bunch_group')}"
						if cint(item.get("custom_mixed_bunch")) and item.get("custom_bunch_group")
						else ""
					),
					**{
						k: sub[k]
						for k in (
							"variety",
							"length",
							"needed",
							"allocated",
							"held",
							"own_free",
							"per_box",
							"splittable",
							# the specification(s) the options are approved by, shown on the line
							"source",
							"spec",
							"specs",
						)
					},
					"options": opts,
					"add_stems": sub["add_stems"],
				}
			)
	return out


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def allocate_orders(
	location: str,
	delivery_start: str,
	delivery_end: str | None = None,
	sales_orders: str | list | None = None,
	selected_farms: str | list | None = None,
	bypass_cut_stage: int | str | None = None,
	item_group: str | None = None,
):
	"""Allocate these orders again (after their varieties changed), adding to their Allocate all proposal.
	bypass_cut_stage: their buckets are taken whatever their cut stage (the page's Bypass cut stage)."""
	_use_group(item_group)
	if isinstance(sales_orders, str):
		sales_orders = json.loads(sales_orders or "[]")
	added, n = _allocate_more(
		location,
		delivery_start,
		delivery_end,
		set(sales_orders or []),
		_farms(selected_farms),
		frappe.utils.cint(bypass_cut_stage),
	)
	frappe.db.commit()  # nosemgrep
	return {"stems": added, "orders": n}


def _allocate_more(location, delivery_start, delivery_end, want, farms, bypass=False, given=None):
	"""Plan these orders again on top of what they hold waiting release, adding to their proposal: a mixed
	box a downgrade or another variety has just made fillable gets its other lines. `given` {sales order:
	rows}: rows a person chose (downgrades with their reason), planned as already held and saved with the
	rest of their box -- saved alone first, a box they do not complete by themselves was dropped (only
	complete boxes are held) before its other lines were planned. (stems added, orders)."""
	given = {so: rows for so, rows in (given or {}).items() if rows}
	want = set(want or ()) | set(given)
	if not want:
		return 0.0, 0
	orders = [o for o in _orders(location, delivery_start, delivery_end) if o.name in want]
	# an order opened from outside the dates shown: read on its own delivery day
	for so in want - {o.name for o in orders}:
		day = str(frappe.db.get_value("Sales Order", so, "delivery_date") or "")
		orders += [o for o in _orders(location, day, day) if o.name == so]
	prior, taken = defaultdict(float), {}
	for o in orders:
		for soi in frappe.get_all("Sales Order Item", filters={"parent": o.name}, pluck="name"):
			prior[soi] = _pending_stems(soi)
	for rows in given.values():
		for r in rows:
			prior[r["sales_order_item"]] += flt(r["qty"])
			key = (r["bucket_id"], r["item_code"], r.get("stem_length") or "")
			taken[key] = taken.get(key, 0.0) + flt(r["qty"])
	out, _errors, _lines, _taken = _plan_day(
		location,
		delivery_start,
		delivery_end,
		farms,
		None,
		(),
		orders,
		prior=prior,
		taken=taken,
		bypass_orders=want if bypass else (),
	)
	planned = {o["sales_order"]: o["allocations"] for o in out}
	added, n = 0.0, 0
	for so in list(dict.fromkeys([*given, *planned])):
		got = _add_checked(location, so, list(given.get(so) or []) + list(planned.get(so) or []), farms)
		added += got
		n += 1 if got > 0 else 0
	return added, n


@frappe.whitelist()
def get_downgrade_options(
	location: str,
	delivery_start: str,
	delivery_end: str | None = None,
	sales_orders: str | list | None = None,
	selected_farms: str | list | None = None,
	item_group: str | None = None,
):
	"""The downgrade step, on the proposal as it stands now (after the cut stage and substitutes).
	`sales_orders`: just these (Auto-allocate order)."""
	_use_group(item_group)
	only = _only(sales_orders)
	farms = _farms(selected_farms)
	if only:
		lines = {
			k: v
			for k, v in _window_lines(location, delivery_start, delivery_end, farms=farms).items()
			if k in only
		}
		return {
			"options": _downgrade_options(lines, {}, {}),
			"reasons": frappe.get_all("Downgrade Reason", pluck="name", order_by="reason asc"),
		}
	return {
		"options": _kept_step(
			"downgrades",
			location,
			delivery_start,
			delivery_end,
			farms,
			lambda: _downgrade_options(
				_window_lines(location, delivery_start, delivery_end, farms=farms), {}, {}
			),
		),
		"reasons": frappe.get_all("Downgrade Reason", pluck="name", order_by="reason asc"),
	}


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def apply_downgrades(
	location: str,
	delivery_start: str,
	delivery_end: str | None = None,
	picks: str | list | None = None,
	selected_farms: str | list | None = None,
	bypass_cut_stage: int | str | None = None,
):
	"""Add the downgrades the planner chose ([{sales_order_item, bucket_id, length, qty}]) to their orders'
	allocations waiting release, as longer stems with their reason. Only the stems a line still needs are
	downgraded, never the whole bucket; a bucket gives its free stems once, whichever orders it is picked for,
	and one another line has taken since gives only what it still has free."""
	if isinstance(picks, str):
		picks = json.loads(picks or "[]")
	by_order, added = defaultdict(list), 0.0
	free, remote, remote_owner = {}, {}, {}
	# stems of each (bucket, variety, length) given in this run, across every order
	used = defaultdict(float)
	# stems each line can still take: ordered, less released and waiting release, less what this run gave it
	need = {}
	farms = _farms(selected_farms)
	reasons = set(frappe.get_all("Downgrade Reason", pluck="name"))
	for pk in picks or []:
		if pk.get("reason") and pk["reason"] not in reasons:
			frappe.throw(_("{0} is not a downgrade reason.").format(pk["reason"]))
		line = frappe.db.get_value(
			"Sales Order Item",
			pk["sales_order_item"],
			["parent", "item_code", "uom", "stock_uom", "conversion_factor"],
			as_dict=True,
		)
		if not line:
			continue
		if line.parent not in free:
			view = {}
			# the step offered these buckets whatever their cut stage (_window_lines): read them the same way
			for i in (
				sa.get_sales_order_items_with_buckets(
					line.parent, location, selected_farms=farms, bypass_cut_stage=1
				)
				or []
			):
				for b in i.get("batches") or []:
					view[(b["bucket_id"], i["item_code"], b.get("stem_length") or "")] = flt(
						b.get("available_qty")
					)
					if not cint(b.get("is_sales_shelf")):
						remote[b["bucket_id"]] = True
			left = _left_on_buckets(view.keys())
			free[line.parent] = {k: min(v, left.get(k, 0)) for k, v in view.items()}
		# a remote farm's bucket is requested whole: one order only
		if (
			remote.get(pk["bucket_id"])
			and remote_owner.setdefault(pk["bucket_id"], line.parent) != line.parent
		):
			continue
		key = (pk["bucket_id"], line.item_code, pk.get("length") or "")
		size = flt(line.conversion_factor) or 1
		soi = pk["sales_order_item"]
		if soi not in need:
			need[soi] = max(0.0, sa._required_stems_for_so_item(soi) - _held_stems(soi))
		room = max(0.0, free[line.parent].get(key, 0) - used[key])
		qty = min(flt(pk.get("qty")), room, need[soi])
		if qty <= 0:
			continue
		used[key] += qty
		need[soi] -= qty
		by_order[line.parent].append(
			{
				"item_code": line.item_code,
				"bucket_id": pk["bucket_id"],
				"qty": qty,
				"sales_order_item": pk["sales_order_item"],
				"stem_length": pk.get("length") or "",
				"warehouse": "",
				"uom": line.uom,
				"stock_uom": line.stock_uom,
				"conversion_factor": size,
				"length_status": "downgrade",
				"downgrade_reason": pk.get("reason") or _("Downgraded at Allocate all"),
				"available_exact_stems": 0,
			}
		)
	for so, rows in list(by_order.items()):
		by_order[so], off = _trim_to_bunches(rows, held=_released_of(rows))
		for r, cut in off:
			used[(r["bucket_id"], r["item_code"], r["stem_length"])] -= cut
		added += sum(flt(r["qty"]) for r in by_order[so])
	# Allocate all left out every mixed box it could not fill whole: the downgrade fills the short line, and
	# the box's other lines are planned on top of it and saved with it, or the box stays empty
	held, n = _allocate_more(
		location,
		delivery_start,
		delivery_end,
		set(),
		farms,
		cint(bypass_cut_stage),
		given=by_order,
	)
	frappe.db.commit()  # nosemgrep
	p = _proposal(location, delivery_start, delivery_end)
	return {
		"stems": held,
		"downgraded": added,
		"orders": n,
		"proposal": _summary(p),
	}


def _plan_day(
	location,
	delivery_start,
	delivery_end,
	farms,
	progress=None,
	skip=(),
	orders=None,
	bypass=False,
	prior=None,
	taken=None,
	bypass_orders=(),
):
	"""([{sales_order, ..., allocations, teams, boxes, stems}] for every order that can take whole boxes,
	{sales_order_item: why} for lines whose box the plan refuses, {sales_order: (order, its lines)} as read,
	{(bucket, variety, length): stems} taken). Buckets taken for one order are not offered to the next. A line
	with no packing team is allocated all the same: the team is chosen when it is released."""
	rules = _rules(location)
	if orders is None:
		orders = _orders(location, delivery_start, delivery_end)
	was_planning, frappe.flags.sa2_planning = frappe.flags.sa2_planning, True
	try:
		# every order first takes its own length only: a longer stem goes to the order that ordered that length
		# before a shorter line is downgraded onto it
		was_exact, frappe.flags.sa2_exact_only = frappe.flags.sa2_exact_only, True
		try:
			out, errors, lines, taken = _plan_orders(
				location, farms, progress, skip, orders, bypass, prior, taken, bypass_orders, rules
			)
		finally:
			frappe.flags.sa2_exact_only = was_exact
		# then the downgrades, on top of it: the orders still short, the longest length ordered first, so what
		# a longer length has left goes to the next longest before the shortest
		picked = defaultdict(float)
		for o in out:
			for a in o["allocations"]:
				picked[a["sales_order_item"]] += flt(a.get("qty"))
		after = defaultdict(float, prior or {})
		for soi, qty in picked.items():
			after[soi] += qty
		short = _downgrade_order(orders, lines, picked, skip)
		if not short:
			return out, errors, lines, taken
		more, more_errors, _lines, taken = _plan_orders(
			location, farms, None, skip, short, bypass, after, taken, bypass_orders, rules
		)
		errors.update(more_errors)
		return _merge_plans(orders, out, more), errors, lines, taken
	finally:
		frappe.flags.sa2_planning = was_planning
		if not was_planning:
			sa.end_planning_memo()


def _downgrade_order(orders, lines, picked, skip):
	"""The orders a downgrade could still add to (a short line with a longer bucket on the shelves), the one
	ordering the longest length first, in allocation order within a length."""

	def longest(order):
		best = None
		for item in (lines.get(order.name) or (None, []))[1]:
			if _left(item) - picked.get(item["sales_order_item"], 0) <= 1e-9:
				continue
			if not any(b.get("length_status") == "downgrade" for b in item.get("batches") or []):
				continue
			cm = sa._parse_cm(item.get("required_length")) or 0
			best = cm if best is None else max(best, cm)
		return best

	ranked = [(longest(o), i, o) for i, o in enumerate(orders) if o.name not in skip]
	return [o for cm, _i, o in sorted((x for x in ranked if x[0] is not None), key=lambda x: (-x[0], x[1]))]


def _merge_plans(orders, out, more):
	"""The exact-length plan with what the downgrade pass added to it, per order, in allocation order."""
	by = {o["sales_order"]: o for o in out}
	for m in more:
		o = by.get(m["sales_order"])
		if o is None:
			by[m["sales_order"]] = m
			continue
		o["allocations"] = o["allocations"] + m["allocations"]
		o["teams"] = {**(o.get("teams") or {}), **(m.get("teams") or {})}
		o["boxes"] = cint(o["boxes"]) + cint(m["boxes"])
		o["stems"] = flt(o["stems"]) + flt(m["stems"])
	rank = {o.name: i for i, o in enumerate(orders)}
	return sorted(by.values(), key=lambda o: rank.get(o["sales_order"], len(rank)))


def _plan_orders(location, farms, progress, skip, orders, bypass, prior, taken, bypass_orders, rules):
	"""_plan_day's work, with frappe.flags.sa2_planning set."""
	# `bypass`: a second pass that takes buckets of any cut stage, on top of the first pass's picks (`prior`
	# {sales_order_item: stems}, its buckets in `taken`)
	taken, out, errors, lines = dict(taken or {}), [], {}, {}
	prior = prior or {}
	# every order's stock read at once: each order below is read from it
	sa.prefetch_orders([o.name for o in orders if o.name not in skip], location, farms)

	for n, order in enumerate(orders, 1):
		if progress:
			# the boxes planned so far, so the page's order cards fill as the run goes
			progress(
				n - 1,
				len(orders),
				order.get("custom_order_name") or order.name,
				{o["sales_order"]: o["boxes"] for o in out},
			)
		if order.name in skip:
			continue
		items = (
			sa.get_sales_order_items_with_buckets(
				order.name,
				location,
				selected_farms=farms,
				bypass_cut_stage=1
				if bypass or order.name in bypass_orders or sa.bypass_cut_stage_default()
				else 0,
			)
			or []
		)
		# Allocate all for one box type: the other type's lines are left as they are
		if frappe.flags.sa2_box_type:
			items = [i for i in items if _is_mixed_line(i) == (frappe.flags.sa2_box_type == "mixed")]
		for item in items:
			item["customer"] = order.customer
			item["sales_order"] = order.name
			if prior.get(item["sales_order_item"]):
				item["total_allocated_qty"] = (
					flt(item.get("total_allocated_qty")) + prior[item["sales_order_item"]]
				)
		_hold_to_plan(items)
		lines[order.name] = (order, items)
		planned = sa._planned_teams([i["sales_order_item"] for i in items]) if items else {}
		mine, allocations, teams, order_boxes = dict(taken), [], {}, 0

		def ok(item):
			if _left(item) <= 0:
				return False
			if not rules["enforce_plan"]:
				return True
			return bool(_planned(item) and _team(item, planned, rules))

		groups = {}
		for item in items:
			groups.setdefault(_box_key(item), []).append(item)
		for members in groups.values():
			if rules["partial_allocation"]:
				# as many complete boxes as the shelves fill (the last part box when it completes the line): only
				# complete boxes are held (_save_pending), so stems short of a box stay free for the orders after
				# this one. A mixed box or bunch picks every line of each box together -- lines sharing a variety
				# share its buckets box by box
				adds = _box_adds(members, mine, ok)
			else:
				adds = _whole_boxes(members, mine, ok)
				if any(adds.get(it["sales_order_item"], 0) < _left(it) - 1e-9 for it in members if ok(it)):
					continue
			group_boxes, group_taken, group_picks, group_teams = 0, dict(mine), [], {}
			picked = defaultdict(float)
			# a variety and the one added beside it fill the same bunches: they end on whole bunches together
			slot_of = {it["sales_order_item"]: id(u) for u in _units(members) if len(u) > 1 for it in u}
			for item in members:
				add = adds.get(item["sales_order_item"], 0)
				if add <= 0:
					continue
				picks, _short = _fifo_pick(
					item, add, group_taken, whole_bunches=item["sales_order_item"] not in slot_of
				)
				if picks:
					group_picks += picks
					picked[item["sales_order_item"]] += sum(flt(p["qty"]) for p in picks)
					# no team is guessed: it is chosen when the order is released (the plan's, when it is enforced)
					# every line carries its own planned team into the proposal, so the release splits the
					# order per team; a line never planned gets one when it is released (_fill_teams)
					team = (
						_team(item, planned, rules)
						if rules["enforce_plan"]
						else item.get("planning_team") or planned.get(item["sales_order_item"]) or None
					)
					if team:
						group_teams[item["sales_order_item"]] = team
			if slot_of and group_picks:
				group_picks, off = _trim_to_bunches(group_picks, slot_of)
				for r, cut in off:
					_bundle_back(group_taken, r, cut)
					picked[r["sales_order_item"]] -= cut
			if not group_picks:
				continue
			group_boxes = _new_boxes(members, picked)
			# the plan's checks run per box: a box the plan refuses stays out, the rest of the order goes on
			if rules["enforce_plan"]:
				try:
					sa._check_against_plan(group_picks, group_teams)
				except Exception as e:
					frappe.clear_messages()
					errors.update({it["sales_order_item"]: str(e) for it in members})
					continue
			mine = group_taken
			allocations += group_picks
			teams.update(group_teams)
			order_boxes += group_boxes
		if not allocations:
			continue
		taken = mine
		out.append(
			{
				"sales_order": order.name,
				"customer": order.customer,
				"delivery_date": str(order.delivery_date),
				"sequence": cint(order.get("planning_sequence")),
				"boxes": order_boxes,
				"stems": sum(flt(a["qty"]) for a in allocations),
				"allocations": allocations,
				"teams": teams,
			}
		)

	if progress:
		progress(len(orders), len(orders), "", {o["sales_order"]: o["boxes"] for o in out})
	return out, errors, lines, taken


@frappe.whitelist()
def get_day_proposal(
	location: str,
	delivery_start: str,
	delivery_end: str | None = None,
	selected_farms: str | list | None = None,
	item_group: str | None = None,
):
	_use_group(item_group)
	return _summary(_proposal(location, delivery_start, delivery_end, _farms(selected_farms)))


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def discard_day_proposal(
	location: str,
	delivery_start: str | None = None,
	delivery_end: str | None = None,
	sales_orders: str | list | None = None,
	item_group: str | None = None,
):
	"""Cancel these orders' Pending Allocations (every open one in the window when none are named): their
	buckets are free again."""
	_use_group(item_group)
	if isinstance(sales_orders, str):
		sales_orders = json.loads(sales_orders or "[]")
	filters = {"status": "Pending", "location": location}
	if sales_orders:
		filters["sales_order"] = ("in", sales_orders)
	elif delivery_start:
		filters["delivery_date"] = ("between", _window(delivery_start, delivery_end))
	if _scoped() and not sales_orders:
		filters["sales_order"] = (
			"in",
			list(_orders_in_group(frappe.get_all(PENDING, filters=filters, pluck="sales_order"))) or [""],
		)
	names = frappe.get_all(PENDING, filters=filters, fields=["name", "sales_order", "stems"])
	from upande_packhouse.allocation_log import log

	for p in names:
		frappe.delete_doc(PENDING, p.name, ignore_permissions=True, force=True)
		log(
			"Proposal discarded",
			"{0} proposed stems discarded: the buckets are free again".format(int(flt(p.stems))),
			sales_order=p.sales_order,
			farm=location,
			stems_before=p.stems,
			stems_after=0,
		)
	return {"discarded": len(names)}


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def confirm_day_allocation(
	location: str,
	delivery_start: str,
	delivery_end: str | None = None,
	selected_farms: str | list | None = None,
	sales_orders: str | list | None = None,
	item_group: str | None = None,
):
	"""Save the proposal of these orders (all of it when none are named), each order on its own, reporting
	over `sa2_day_allocation`: at once in this request, the rest in the background past RELEASE_BUDGET."""
	_use_group(item_group)
	farms = _farms(selected_farms)
	p = _proposal(location, delivery_start, delivery_end)
	if not p:
		frappe.throw(_("Nothing to release."))
	if isinstance(sales_orders, str):
		sales_orders = json.loads(sales_orders or "[]")
	_lock(location, "confirm")
	args = {
		"location": location,
		"delivery_start": delivery_start,
		"delivery_end": delivery_end,
		"farms": farms,
		"sales_orders": sales_orders or None,
		"user": frappe.session.user,
		**_scope_kw(),
	}
	# never queued behind other jobs: the release starts now, and only what is left past the budget goes on
	# in the background
	return _run_confirm(**args, budget=RELEASE_BUDGET)


#: Seconds a hand-on of a release (its orders left, who took it) is kept.
RELEASE_HANDOFF_SEC = 1800


def _continue_release(args, chosen, n, offset, total, carried):
	"""The orders of a release left after its time budget, under a new token: kept, then queued for the
	background worker. The page open on the release asks for the same token at once (continue_release), so
	the pick lists go on being made without waiting for a free worker; whichever asks first takes it
	(_claim_release) and the other leaves it, and a closed page leaves it to the job."""
	token = f"sa2_release:{args['location']}:{frappe.generate_hash(length=10)}"
	payload = {
		**args,
		"sales_orders": [o["sales_order"] for o in chosen[n:]],
		"offset": offset + n,
		"total": total,
		"carried": carried,
		# every order released: what is left only reads the shortages and reports the run done
		"finish_only": n >= len(chosen),
	}
	# kept before anyone can hear of the token: the job is queued after commit, the page gets it in the reply
	frappe.cache.set_value(_handoff_key(token), payload, expires_in_sec=RELEASE_HANDOFF_SEC)
	_set_state(
		args["location"],
		{"phase": "confirm", "progress": offset + n, "total": total, "order": "", "job_id": token},
	)
	frappe.enqueue(
		f"{__name__}._release_job",
		queue="short",
		at_front=True,
		timeout=1800,
		enqueue_after_commit=True,
		job_id=token,
		token=token,
	)
	return {"queued": True, "run": token}


def _handoff_key(token):
	return f"sa2_release_handoff:{token}"


def _claim_release(token, who):
	"""Take a hand-on of a release: atomic (Redis SET NX), so of the page and the worker -- or two pages --
	exactly one gets it. The rest leave it."""
	key = frappe.cache.make_key(f"sa2_release_claim:{token}")
	# nosemgrep: frappe-cache-breaks-multitenancy -- the key is built with make_key, so it carries the site's prefix
	return bool(frappe.cache.set(key, who, nx=True, ex=RELEASE_HANDOFF_SEC))


def _release_job(token):
	"""The background half of a release hand-on: goes on with it unless the page took it first."""
	payload = frappe.cache.get_value(_handoff_key(token))
	if not payload or not _claim_release(token, "job"):
		return None
	return _run_confirm(**payload, run=token)


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def continue_release(location: str, run: str):
	"""The open page goes on with a release hand-on in its own requests (each up to RELEASE_BUDGET), so the
	pick lists do not wait for a free background worker. {"claimed": False} when the worker (or another page)
	already has it: the page then only follows the bar."""
	if not (run or "").startswith(f"sa2_release:{location}:"):
		frappe.throw(_("Not a release of {0}.").format(location))
	payload = frappe.cache.get_value(_handoff_key(run))
	if not payload:
		return {"claimed": False}
	if not _claim_release(run, "page:" + frappe.session.user):
		return {"claimed": False}
	return _run_confirm(**payload, run=run, budget=RELEASE_BUDGET)


def _still_pending(o):
	"""Lock the order's proposal until this order is committed, and say whether it is still waiting release:
	two runs reaching the same order at once (the page and the worker) release it once."""
	return bool(
		frappe.db.sql(
			"SELECT name FROM `tabPending Allocation` WHERE name = %s AND status = 'Pending' FOR UPDATE",
			o["name"],
		)
	)


def _why(e):
	"""A failure as the planner reads it: the message, else the kind of error (never an empty line)."""
	msg = frappe.utils.strip_html(str(e) or "").strip()
	return msg or _("{0} (no message)").format(type(e).__name__)


def _log_release_failure(sales_order, why=None, location=None):
	"""The full error stays in the Error Log for whoever looks into it; the page gets its message, and the
	order's Allocation Log the reason."""
	frappe.log_error(f"Sales Allocation v2: release of {sales_order} failed", frappe.get_traceback())
	if why:
		from upande_packhouse.allocation_log import log

		log("Release failed", why, sales_order=sales_order, farm=location)


def _run_confirm(
	location,
	delivery_start,
	delivery_end,
	farms,
	sales_orders,
	user,
	run=None,
	budget=None,
	offset=0,
	total=None,
	carried=None,
	finish_only=False,
	item_group=None,
	order_filters=None,
):
	import time

	_use_group(item_group, order_filters or {})

	started = time.monotonic()
	handed_on = None
	carried = carried or {}
	args = {
		"location": location,
		"delivery_start": delivery_start,
		"delivery_end": delivery_end,
		"farms": farms,
		"sales_orders": sales_orders,
		"user": user,
		**_scope_kw(),
	}

	def hand_on(chosen, n):
		queued = _continue_release(
			args,
			chosen,
			n,
			offset,
			total,
			{
				"saved": cint(carried.get("saved")) + len(saved),
				"boxes": flt(carried.get("boxes")) + sum(x["boxes"] for x in saved),
				"stems": flt(carried.get("stems")) + sum(x["stems"] for x in saved),
				"errors": errors,
				"waiting": waiting,
				"held_back": held_back,
				"notes": notes,
				"taken_off": taken_off,
				"freed": freed,
			},
		)
		frappe.db.commit()  # nosemgrep -- the job is queued after commit
		# only once queued: a failed commit leaves the lock to be cleared below
		return queued

	try:
		p = _proposal(location, delivery_start, delivery_end) or {"orders": []}
		chosen = (
			[]
			if finish_only
			else [o for o in p["orders"] if not sales_orders or o["sales_order"] in sales_orders]
		)
		total = total or len(chosen)
		rules = sa._v2_rules(location)
		saved, errors, waiting = [], dict(carried.get("errors") or {}), list(carried.get("waiting") or [])
		taken_off = dict(carried.get("taken_off") or {})
		freed = dict(carried.get("freed") or {})
		# why an order did not go out (it stays allocated, or went back to the shelf), and what a release left
		# out of an order that did: the page shows both, so nothing is skipped without a word
		held_back = dict(carried.get("held_back") or {})
		notes = dict(carried.get("notes") or {})

		def hold(o, why):
			waiting.append(o["sales_order"])
			held_back[o["sales_order"]] = why
			from upande_packhouse.allocation_log import log

			log("Held back", "Not released: {0}".format(why), sales_order=o["sales_order"], farm=location)

		def clear(o, stems):
			"""A release leaves nothing waiting: the order's allocation waiting release is closed whatever went
			out, and the stems that did not go out are free on the shelf again."""
			sa.close_pending(o["sales_order"], location)
			frappe.db.commit()  # nosemgrep -- each order stands on its own
			if stems > 1e-9:
				freed[o["sales_order"]] = flt(freed.get(o["sales_order"])) + stems

		for n, o in enumerate(chosen):
			# cancelled: the orders already released stay; the rest wait for the next release
			if _cancelled(location):
				for x in chosen[n:]:
					hold(x, _("The release was stopped before this order."))
				break
			if budget and n and time.monotonic() - started > budget:
				handed_on = hand_on(chosen, n)
				return handed_on
			_publish(
				user,
				location,
				phase="confirm",
				stage="release",
				progress=offset + n,
				total=total,
				order=o.get("order_name") or o["sales_order"],
			)
			# an order another run already released (its proposal closed) is left: never released twice
			if not _still_pending(o):
				continue
			# a bucket gone from the shelves since it was allocated comes off; the rest of the order goes on
			gone = _drop_gone_buckets(o, location)
			if gone:
				taken_off[o["sales_order"]] = gone
				if not o["allocations"]:
					clear(o, 0)
					hold(
						o,
						_("Every bucket allocated to it has left the shelf: {0}.").format(", ".join(gone)),
					)
					continue
			held = sum(flt(a.get("qty")) for a in o["allocations"])
			if frappe.db.get_value("Sales Order", o["sales_order"], "docstatus") != 1:
				clear(o, held)
				held_back[o["sales_order"]] = _(
					"The sales order is no longer submitted (cancelled or amended): its stems went back to the shelf."
				)
				continue
			frappe.db.savepoint("confirm_day_order")
			try:
				_check_location(o["sales_order"], location, o["allocations"])
				if rules["enforce_plan"]:
					sa._check_against_plan(o["allocations"], o["teams"])
				o["teams"] = _fill_teams(o, location)
				# a pick list with no packing team can't be scheduled, so its buckets never get a trip:
				# such an order waits until its team is chosen (the page asks for it)
				if not o["teams"]:
					frappe.db.rollback(save_point="confirm_day_order")
					clear(o, held)
					hold(o, _("No packing team is chosen for it."))
					continue
				# only complete boxes go out; what does not complete a box goes back to the shelf
				row = frappe._dict(name=o["sales_order"])
				sa._attach_boxes([row])
				# below the release percentage only the straight lines' complete boxes go out
				split = _split_release(o["sales_order"], o["allocations"])
				release, keep, boxes = _gate_release(*split, row.boxes_full, row.boxes_required)
				o["boxes"] = sum(boxes.values())
				if not release:
					frappe.db.rollback(save_point="confirm_day_order")
					clear(o, held)
					hold(o, _hold_reason(split, row.boxes_full, row.boxes_required))
					continue
				# straight lines first, then the mixed boxes and bunches, each on its own: a mix that cannot go
				# out never holds back the straight lines that can
				failed = []
				gone_out = 0
				for part in _release_parts(release):
					frappe.db.savepoint("confirm_day_part")
					try:
						out = sa._allocate_stock_with_buckets_impl(
							o["sales_order"], part, location, o["teams"]
						)
						gone_out += 1
						left_out = (out or {}).get("fit_notes") or []
						if left_out:
							notes.setdefault(o["sales_order"], []).extend(left_out)
					except Exception as e:
						frappe.db.rollback(save_point="confirm_day_part")
						frappe.clear_messages()
						failed.append((part, _why(e)))
						_log_release_failure(o["sales_order"], failed[-1][1], location)
				if not gone_out:
					raise frappe.ValidationError(failed[0][1] if failed else _("Nothing was released."))
			except Exception as e:
				frappe.db.rollback(save_point="confirm_day_order")
				frappe.clear_messages()
				errors[o["sales_order"]] = _why(e)
				_log_release_failure(o["sales_order"], errors[o["sales_order"]], location)
				clear(o, held)
				continue
			if failed:
				errors[o["sales_order"]] = "; ".join(msg for _part, msg in failed)
			# each order stands on its own: a later failure must not roll back the ones already saved
			clear(
				o,
				sum(flt(a.get("qty")) for a in keep)
				+ sum(flt(a.get("qty")) for part, _msg in failed for a in part),
			)
			saved.append(o)
		# the orders used the budget up: the shortages (seconds more) are read in the background
		if budget and chosen and time.monotonic() - started > budget:
			handed_on = hand_on(chosen, len(chosen))
			return handed_on
		_publish(user, location, phase="confirm", progress=total, total=total, order="")
		p = _proposal(location, delivery_start, delivery_end)
		result = {
			"saved": cint(carried.get("saved")) + len(saved),
			"boxes": flt(carried.get("boxes")) + sum(o["boxes"] for o in saved),
			"stems": flt(carried.get("stems")) + sum(o["stems"] for o in saved),
			"errors": errors,
			"waiting": waiting,
			"held_back": held_back,
			"notes": notes,
			"taken_off": taken_off,
			"freed": freed,
			"proposal": _summary(p),
		}
		# the shortages read every order of the window again (seconds more): in the background, so the release
		# answers as soon as its pick lists are made; the page reads them (get_day_shortages) once it is done
		frappe.enqueue(
			f"{__name__}._warm_shortages",
			queue="short",
			enqueue_after_commit=True,
			location=location,
			delivery_start=delivery_start,
			delivery_end=delivery_end,
			farms=farms,
			errors=errors,
			**_scope_kw(),
		)
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error("Sales Allocation v2: confirm allocated orders failed", frappe.get_traceback())
		result = {"error": str(e)}
	finally:
		# handed on: the lock stays with the run, which goes on in the background
		if not handed_on:
			frappe.cache.delete_value(f"sa2_day_allocation:{location}")
			frappe.cache.delete_value(f"sa2_day_cancel:{location}")
	_publish(user, location, phase="confirm", done=True, run=run or "", **_light(result))
	return {"phase": "confirm", "done": True, **result}


def _warm_shortages(
	location, delivery_start, delivery_end, farms=None, errors=None, item_group=None, order_filters=None
):
	"""After a release: the window's shortages read and kept, so the Shortages list opens at once."""
	_use_group(item_group, order_filters or {})
	p = _proposal(location, delivery_start, delivery_end)
	_keep_shortages(
		location,
		delivery_start,
		delivery_end,
		farms,
		_shortages(location, delivery_start, delivery_end, farms, errors, _pending(p)),
	)


@frappe.whitelist()
def get_day_shortages(
	location: str,
	delivery_start: str,
	delivery_end: str | None = None,
	selected_farms: str | list | None = None,
	item_group: str | None = None,
):
	"""The window's shortages. Reading them takes seconds, so they are kept until anything they read changes
	(proposals, allocations, shelves, pick lists, orders, stock entries, plans) or for ten minutes."""
	_use_group(item_group)
	farms = _farms(selected_farms)
	key = _shortages_key(location, delivery_start, delivery_end, farms)
	kept = frappe.cache.get_value(key)
	if kept is not None:
		return kept
	p = _proposal(location, delivery_start, delivery_end, farms)
	out = _shortages(location, delivery_start, delivery_end, farms, pending=_pending(p))
	frappe.cache.set_value(key, out, expires_in_sec=SHORTAGES_KEPT)
	return out


SHORTAGES_KEPT = 600


def _shortages_key(location, delivery_start, delivery_end, farms):
	"""Cache key for a window's shortages: the window plus a stamp of the state they are read from, so any
	change there makes a new key."""
	import hashlib

	stamp = frappe.db.sql(
		"""SELECT
			(SELECT MAX(modified) FROM `tabPending Allocation`), (SELECT COUNT(*) FROM `tabPending Allocation Row`),
			(SELECT MAX(modified) FROM `tabBucket Allocation Status`), (SELECT MAX(modified) FROM `tabBucket Allocations`),
			(SELECT COUNT(*) FROM `tabBucket Allocations`), (SELECT SUM(quantity_allocated) FROM `tabBucket Allocations`),
			(SELECT MAX(modified) FROM `tabShelf Item`), (SELECT COUNT(*) FROM `tabShelf Item`),
			(SELECT SUM(stem_qty) FROM `tabShelf Item`),
			(SELECT MAX(modified) FROM `tabPick List Item`), (SELECT COUNT(*) FROM `tabPick List Item`),
			(SELECT MAX(modified) FROM `tabSales Order`), (SELECT MAX(creation) FROM `tabStock Entry`),
			(SELECT MAX(modified) FROM `tabAllocation Confirmation`)"""
	)
	mark = hashlib.md5(repr(stamp).encode(), usedforsecurity=False).hexdigest()
	return "sa2_shortages:{0}:{1}:{2}:{3}:{4}:{5}:{6}".format(
		location,
		delivery_start,
		delivery_end or delivery_start,
		",".join(sorted(farms or [])),
		_group() or "",
		json.dumps(_order_filters(), sort_keys=True) if _order_filters() else "",
		mark,
	)


def _keep_shortages(location, delivery_start, delivery_end, farms, shortages):
	"""Keep shortages just read (by Allocate all or a release) for the Shortages tab to open with."""
	frappe.cache.set_value(
		_shortages_key(location, delivery_start, delivery_end, farms),
		shortages,
		expires_in_sec=SHORTAGES_KEPT,
	)


def _box_cover(items, proposed, held):
	"""({box key: {"needed", "covered", "coverable"}}, the same summed for the order): boxes each line (a mix
	once) needs, the whole boxes its allocated and proposed stems cover, and the whole boxes it could reach
	with the buckets still free for it -- a mix only as many as its scarcest line reaches."""
	groups = {}
	for item in items:
		groups.setdefault(_box_key(item), []).append(item)
	out = {}
	for key, members in groups.items():
		needed = max(
			math.ceil(flt(m.get("pending_stock_qty")) / _per_box(m) - 1e-9) if _per_box(m) > 0 else 0
			for m in members
		)
		covered = coverable = needed
		for m in members:
			per_box = _per_box(m)
			if per_box > 0:
				have = flt(m.get("total_allocated_qty")) + proposed.get(m["sales_order_item"], 0)
				covered = min(covered, int(have / per_box + 1e-9))
				reach = have + _free(m, held, usable_only=True)
				if reach < flt(m.get("pending_stock_qty")) - 1e-9:
					coverable = min(coverable, int(reach / per_box + 1e-9))
		out[key] = {"needed": needed, "covered": covered, "coverable": max(covered, coverable)}
	return out, {k: sum(g[k] for g in out.values()) for k in ("needed", "covered", "coverable")}


def _shortage_lines(location, delivery_start, delivery_end, farms, orders, lines):
	"""(order, its lines, read by the plan) for every open order of the window: the lines Allocate all just
	read are used again, the others are read now."""
	if orders is None:
		orders = _orders(location, delivery_start, delivery_end)
	for order in orders:
		if lines is not None and order.name in lines:
			items = lines[order.name][1]
			if items:
				yield order, items, True
			continue
		items = sa.get_sales_order_items_with_buckets(order.name, location, selected_farms=farms) or []
		if items:
			yield order, items, False


def _shortages(*args, **kwargs):
	"""_shortages_read with the donors of each variety read once for every short line."""
	was = frappe.flags.sa2_donor_memo
	frappe.flags.sa2_donor_memo = {}
	try:
		return _shortages_read(*args, **kwargs)
	finally:
		frappe.flags.sa2_donor_memo = was


def _shortages_read(
	location,
	delivery_start,
	delivery_end,
	farms,
	errors=None,
	pending=None,
	orders=None,
	lines=None,
	held_all=None,
	progress=None,
):
	"""Every line of the window still short once the proposal (`pending`) is counted in, with why, and the
	buckets other orders hold of its variety that would fit it. `lines` (with `held_all`, every stem Allocate
	all took) are the lines it read before proposing: their buckets do not have the proposal taken off yet."""
	errors = errors or {}
	proposed, held = pending or ({}, {})
	rules = _rules(location)
	location_farms = sa._get_production_config()["farms_by_location"].get(location) or []
	order_names = dict(
		frappe.db.sql(
			"""SELECT name, IFNULL(custom_order_name, '') FROM `tabSales Order`
			WHERE delivery_date BETWEEN %s AND %s""",
			(delivery_start, delivery_end or delivery_start),
		)
	)
	out, box_memo = [], {}
	if orders is None:
		orders = _orders(location, delivery_start, delivery_end)
	for n, (order, items, read_before) in enumerate(
		_shortage_lines(location, delivery_start, delivery_end, farms, orders, lines), 1
	):
		if progress and n % 5 == 0:
			progress(n, len(orders), order.get("custom_order_name") or order.name)
		planned = allocation_plan.planned_teams([i["sales_order_item"] for i in items])
		if read_before:
			mine = held_all or {}
		else:
			_hold_to_plan(items)
			mine = held.get(order.name, {})
		boxes, order_boxes = _box_cover(items, proposed, mine)
		for item in items:
			item["customer"] = order.customer
			short = _left(item) - proposed.get(item["sales_order_item"], 0)
			if short <= 1e-9:
				continue
			# the line's own team only (its pick list's or the plan's): none is guessed for it
			team = item.get("opl_team") or item.get("planning_team") or planned.get(item["sales_order_item"])
			free = _free(item, mine)
			usable = _free(item, mine, usable_only=True)
			per_box = _per_box(item)
			if errors.get(item["sales_order_item"]) or errors.get(order.name):
				why = errors.get(item["sales_order_item"]) or errors[order.name]
			elif rules["enforce_plan"] and not _planned(item):
				why = _("Not in the allocation plan")
			elif rules["enforce_plan"] and not team:
				why = _("No packing team")
			elif (
				usable >= short - 1e-9
				and boxes[_box_key(item)]["coverable"] >= boxes[_box_key(item)]["needed"]
			):
				why = _("Ready to allocate")
			elif usable > 0 and not rules["partial_allocation"] and usable < short:
				why = _("Not enough for the whole line")
			elif usable > 0 and _box_key(item)[0] != "line":
				why = _("Rest of the mix is short")
			elif usable > 0:
				why = _("Partly in stock")
			elif free > 0:
				why = _("Longer stems need a downgrade reason")
			else:
				why = _("No stock")
			out.append(
				{
					"sales_order": order.name,
					"order_name": order.get("custom_order_name") or order_names.get(order.name) or "",
					"per_bunch": flt(item.get("conversion_factor")) or 1,
					"customer": order.customer,
					"delivery_date": order.delivery_date,
					"sequence": cint(order.get("planning_sequence")),
					"sales_order_item": item["sales_order_item"],
					"item_code": item["item_code"],
					"item_name": item.get("item_name") or item["item_code"],
					"length": item.get("required_length") or "",
					"team": team or "",
					"needed": flt(item.get("pending_stock_qty")),
					"allocated": flt(item.get("total_allocated_qty"))
					+ proposed.get(item["sales_order_item"], 0),
					"short": short,
					"per_box": per_box,
					"boxes_short": math.ceil(short / per_box - 1e-9) if per_box > 0 else 0,
					# the line's box (its mix's, for a mixed box or bunch): boxes needed and whole boxes covered
					"group_boxes": boxes[_box_key(item)],
					"order_boxes": order_boxes,
					# a mixed box or bunch is one box across its varieties: count it once per order
					"box_group": "{0}:{1}".format(*_box_key(item)),
					"free": free,
					"usable": usable,
					"why": why,
					"donors": [
						# a longer length the plan confirmed for this line needs no downgrade reason
						{
							**r,
							**_line_boxes(r.sales_order_item, box_memo),
							"longer": r.longer and not _planned_longer(item, r),
						}
						for r in _donors(item, order.name, location_farms, location)
					],
				}
			)
	_attach_incoming(out, location_farms)
	return out


def _attach_incoming(lines, location_farms):
	"""Each short line's stock still on its way to the shelf, at its variety and length: received and not
	shelved, in quarantine, and harvested and not received yet ({received, quarantine, harvested}), and where
	it is: [{stage, farm, warehouse, stems, buckets}], most stems first."""
	from upande_packhouse.api.v2 import allocation_playground as pg
	from upande_packhouse.api.v2.allocation_revise import stock_stages

	sales_farm = next((r.farm for r in pg._farms() if r.farm in location_farms), None)
	places = {}
	stages = (
		stock_stages(sales_farm, {x["item_code"] for x in lines}, places=places)
		if sales_farm and lines
		else {}
	)
	for x in lines:
		key = (x["item_code"], x["length"] or "")
		st = stages.get(key) or {}
		x["incoming"] = {k: flt(st.get(k)) for k in ("received", "quarantine", "harvested")}
		x["incoming_places"] = sorted(
			(
				{
					"stage": stage,
					"farm": farm,
					"warehouse": wh,
					"stems": v[0],
					"buckets": len(v[1]),
					# each bucket: its stems, when it was harvested and received, oldest harvest first
					"bucket_list": sorted(
						({"bucket": bk, **d} for bk, d in v[2].items()),
						key=lambda d: (d.get("harvested_at") or "9", d["bucket"]),
					),
				}
				for (stage, farm, wh), v in (places.get(key) or {}).items()
			),
			key=lambda r: -r["stems"],
		)


def _line_boxes(soi, memo):
	"""{line_allocated, line_per_box, line_boxes}: a donor line's allocated stems and its box, so moving from
	it can say which boxes it leaves open."""
	if soi not in memo:
		row = (
			frappe.db.get_value(
				"Sales Order Item",
				soi,
				[
					"stock_qty AS original_stock_qty",
					"custom_number_of_boxes",
					"custom_mixed_box",
					"custom_mixed_bunch",
					"custom_packrate",
					"custom_packrate_mixed_box",
					"parent",
					"custom_mix_group",
					"custom_bunch_group",
				],
				as_dict=True,
			)
			or {}
		)
		memo[soi] = {
			# released plus waiting release: a move takes from what waits release
			"line_allocated": flt(sa._cumulative_allocated_stems(soi)) + _pending_stems(soi),
			"line_per_box": _per_box(row) if row else 0,
			"line_boxes": cint(row.get("custom_number_of_boxes")),
			# a mixed box or bunch: the line fills only its own share of each box
			"line_mixed": cint(row.get("custom_mixed_box")) or cint(row.get("custom_mixed_bunch")),
			"line_mix": _donor_mix(row),
		}
	return memo[soi]


def _donor_mix(row):
	"""A mixed line's box: every variety packed in it on its order, with stems held (released plus waiting
	release), stems ordered and stems per box -- so a move can say whether the mix still fills its boxes."""
	if cint(row.get("custom_mixed_bunch")) and row.get("custom_bunch_group"):
		field, group = "custom_bunch_group", row.custom_bunch_group
	elif cint(row.get("custom_mixed_box")) and row.get("custom_mix_group"):
		field, group = "custom_mix_group", row.custom_mix_group
	else:
		return []
	members = frappe.get_all(
		"Sales Order Item",
		filters={"parent": row.parent, field: group},
		fields=[
			"name",
			"idx",
			"item_code",
			"item_name",
			"custom_length",
			"stock_qty AS original_stock_qty",
			"custom_number_of_boxes",
			"custom_mixed_box",
			"custom_mixed_bunch",
			"custom_packrate",
			"custom_packrate_mixed_box",
		],
		order_by="idx asc",
	)
	return [
		{
			"sales_order_item": m.name,
			"item_code": m.item_code,
			"item_name": m.item_name or m.item_code,
			"length": m.custom_length or "",
			"held": flt(sa._cumulative_allocated_stems(m.name)) + _pending_stems(m.name),
			"ordered": flt(m.original_stock_qty),
			"per_box": _per_box(m),
		}
		for m in members
	]


def _donors(item, sales_order, location_farms, location=None):
	"""Buckets of this variety allocated to another order's line and still waiting release (no pick list
	yet), on this location's shelves, at the line's length or longer (and its cut stage when the spec names
	one). A bucket already on a pick list, submitted or waiting transfer, is never taken. Latest delivery and
	last in the sequence first: those are the ones to take from."""
	if not location_farms:
		return []
	# while the shortages are read, each variety's waiting rows are read once for every short line
	memo = frappe.flags.sa2_donor_memo
	key = (item["item_code"], tuple(sorted(location_farms)), location or "")
	if memo is not None and key in memo:
		every = memo[key]
	else:
		every = _donor_rows(item["item_code"], location_farms, location)
		if memo is not None:
			memo[key] = every
	rows = [frappe._dict(r) for r in every if r.sales_order != sales_order]
	want_cm = sa._parse_cm(item.get("required_length"))
	stage = (
		item.get("custom_cut_stage")
		if item.get("custom_cut_stage") and sa._cut_stage_applies(item.get("item_code"))
		else None
	)
	out = []
	for r in rows:
		cm = sa._parse_cm(r.stem_length)
		if not cm or cm < want_cm or (stage and not sa._cut_stage_fits(r.cut_stage, stage)):
			continue
		r.longer = cm > want_cm
		r.qty = flt(r.qty)
		out.append(r)
	out.sort(key=lambda r: (str(r.delivery_date), r.sequence), reverse=True)
	return out


def _donor_rows(item_code, location_farms, location=None):
	"""Every order's waiting-release rows of this variety on these farms' shelves (_donors' read)."""
	return frappe.db.sql(
		"""
		SELECT r.sales_order_item, pa.sales_order, IFNULL(so.custom_order_name, '') AS order_name,
			so.customer, so.delivery_date,
			0 AS sequence,
			r.bucket_id, IFNULL(r.stem_length, '') AS stem_length,
			SUM(r.qty) AS qty,
			(SELECT MIN(si.cut_stage) FROM `tabShelf Item` si
				WHERE si.bucket_id = r.bucket_id AND si.variety = r.item_code) AS cut_stage
		FROM `tabPending Allocation Row` r
		INNER JOIN `tabPending Allocation` pa ON pa.name = r.parent AND r.parenttype = 'Pending Allocation'
		INNER JOIN `tabSales Order` so ON so.name = pa.sales_order
		WHERE r.item_code = %(item)s
		  AND pa.status = 'Pending'
		  AND (%(loc)s = '' OR pa.location = %(loc)s)
		  AND so.docstatus = 1 AND so.status NOT IN ('Completed', 'Closed', 'Cancelled')
		  AND EXISTS (SELECT 1 FROM `tabShelf Item` si INNER JOIN `tabShelf` s ON s.name = si.parent
			WHERE si.bucket_id = r.bucket_id AND si.variety = r.item_code AND s.farm IN %(farms)s)
		GROUP BY r.sales_order_item, r.bucket_id, IFNULL(r.stem_length, '')
		HAVING qty > 0
		""",
		{"item": item_code, "farms": tuple(location_farms), "loc": location or ""},
		as_dict=True,
	)


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def move_bucket(
	from_item: str,
	bucket_id: str,
	stem_length: str,
	to_item: str,
	location: str,
	downgrade_reason: str | None = None,
	stems: float | None = None,
):
	"""Take a bucket off one order's line and give it (up to what is short, and no more than `stems`) to another
	order's line of the same variety; what the move does not take goes back to the first line. Nothing is
	released here: both sides wait in their orders' allocations to release (no pick list is made or changed
	beyond taking the bucket off the first order's)."""
	src = frappe.db.get_value("Sales Order Item", from_item, ["parent", "item_code"], as_dict=True)
	dst = frappe.db.get_value(
		"Sales Order Item", to_item, ["parent", "item_code", "custom_length", "custom_opl"], as_dict=True
	)
	if not src or not dst:
		frappe.throw(_("Order line not found."))
	if src.item_code != dst.item_code:
		frappe.throw(_("Only a bucket of the same variety can be moved."))

	# only an allocation still waiting release is moved: a bucket on a pick list (submitted, or a draft
	# waiting transfer) stays where it is
	src_rows = frappe.db.sql(
		"""SELECT r.name, r.qty FROM `tabPending Allocation Row` r
		INNER JOIN `tabPending Allocation` pa ON pa.name = r.parent AND r.parenttype = 'Pending Allocation'
		WHERE pa.status = 'Pending' AND pa.location = %s AND r.sales_order_item = %s AND r.bucket_id = %s
		  AND IFNULL(r.stem_length, '') = %s""",
		(location, from_item, bucket_id, stem_length or ""),
		as_dict=True,
	)
	held = sum(flt(r.qty) for r in src_rows)
	if held <= 0:
		frappe.throw(
			_("{0} is not waiting release on {1}: a bucket on a pick list is not moved.").format(
				bucket_id, src.parent
			)
		)

	# up to what was ordered (less what is already waiting release for it): the plan does not limit a move
	need = (
		sa._required_stems_for_so_item(to_item)
		- flt(sa._cumulative_allocated_stems(to_item))
		- _pending_stems(to_item)
	)
	if need <= 0:
		frappe.throw(_("{0} is no longer short.").format(dst.parent))

	longer = sa._parse_cm(stem_length) > sa._parse_cm(dst.custom_length)
	if (
		longer
		and not (downgrade_reason or "").strip()
		and any(
			(c.length or "") == (stem_length or "") for c in allocation_plan.live_confirmations(soi=to_item)
		)
	):
		downgrade_reason = _("Planned at {0}").format(stem_length)
	if longer and not (downgrade_reason or "").strip():
		frappe.throw(_("A downgrade reason is required for longer stems."))

	# no team is set on a move: it is chosen when the order is released
	team = None
	src_team = frappe.db.get_value(
		"Order Pick List", frappe.db.get_value("Sales Order Item", from_item, "custom_opl"), "team"
	) or allocation_plan.planned_teams([from_item]).get(from_item)

	def _alloc(soi, qty, length_status, reason):
		row = frappe.db.get_value(
			"Sales Order Item", soi, ["uom", "stock_uom", "conversion_factor"], as_dict=True
		)
		return {
			"item_code": dst.item_code,
			"bucket_id": bucket_id,
			"qty": qty,
			"sales_order_item": soi,
			"stem_length": stem_length or "",
			"warehouse": "",
			"uom": row.uom,
			"stock_uom": row.stock_uom,
			"conversion_factor": row.conversion_factor or 1,
			"length_status": length_status,
			"downgrade_reason": reason,
			"available_exact_stems": 0,
		}

	# whole bunches of the line it goes to
	size = flt(frappe.db.get_value("Sales Order Item", to_item, "conversion_factor")) or 1
	qty = math.floor(min(held, need, flt(stems) or held) / size + 1e-9) * size
	if qty <= 0:
		frappe.throw(_("{0} needs less than one bunch of {1}.").format(dst.parent, int(size)))
	target = [_alloc(to_item, qty, "downgrade" if longer else "exact", (downgrade_reason or "").strip())]
	rules = sa._v2_rules(location)
	if not rules["partial_allocation"]:
		sa._check_whole_lines(dst.parent, target)
	if rules["enforce_plan"]:
		sa._check_against_plan(target, {to_item: team})

	# off the order it came from (it was never on a pick list): what is not moved goes back on below
	_drop_pending_rows(src.parent, location, [r.name for r in src_rows])

	# both sides wait to be released: the moved stems on the order they go to, the rest (in whole bunches of
	# its line) on the order they came from
	src_size = flt(frappe.db.get_value("Sales Order Item", from_item, "conversion_factor")) or 1
	rest = math.floor((held - qty) / src_size + 1e-9) * src_size
	src_len = frappe.db.get_value("Sales Order Item", from_item, "custom_length")
	src_longer = sa._parse_cm(stem_length) > sa._parse_cm(src_len)
	back = [
		_alloc(
			from_item,
			rest,
			"downgrade" if src_longer else "exact",
			_("Planned at {0}").format(stem_length) if src_longer else "",
		)
	]
	try:
		_add_pending(location, dst.parent, target, {to_item: team})
		if rest > 0:
			_add_pending(location, src.parent, back, {from_item: src_team} if src_team else {})
		frappe.db.commit()  # nosemgrep
	except Exception as e:
		# nothing was committed: the rollback leaves the bucket on the order it came from
		frappe.db.rollback()
		frappe.clear_messages()
		frappe.throw(_("Could not move {0} to {1}: {2}").format(bucket_id, dst.parent, str(e)))

	names = dict(
		frappe.db.sql(
			"SELECT name, IFNULL(custom_order_name, '') FROM `tabSales Order` WHERE name IN %(s)s",
			{"s": (src.parent, dst.parent)},
		)
	)
	return {
		"moved": target[0]["qty"],
		"from": names.get(src.parent) or src.parent,
		"to": names.get(dst.parent) or dst.parent,
	}


def _drop_pending_rows(sales_order, location, rows):
	"""Take these rows off an order's allocation waiting release, its boxes and stems recounted; an
	allocation left with no rows goes."""
	frappe.db.delete("Pending Allocation Row", {"name": ("in", rows)})
	name = frappe.db.get_value(
		PENDING, {"sales_order": sales_order, "location": location, "status": "Pending"}, "name"
	)
	if not name:
		return
	doc = frappe.get_doc(PENDING, name)
	if not doc.allocations:
		frappe.delete_doc(PENDING, name, ignore_permissions=True, force=True)
		return
	allocs = [{"sales_order_item": r.sales_order_item, "qty": flt(r.qty)} for r in doc.allocations]
	frappe.db.set_value(
		PENDING,
		name,
		{"boxes": _pending_boxes(allocs), "stems": sum(flt(r.qty) for r in doc.allocations)},
		update_modified=False,
	)


def _pending_stems(sales_order_item):
	"""Stems waiting release for a line (any location); in a planning pass from what was read for every line."""
	memo = sa.planning_memo("pending_stems")
	if memo is not None and sales_order_item in memo:
		return memo[sales_order_item]
	return flt(
		frappe.db.sql(
			"""SELECT SUM(r.qty) FROM `tabPending Allocation Row` r
			JOIN `tabPending Allocation` p ON p.name = r.parent AND r.parenttype = %s
			WHERE p.status = 'Pending' AND r.sales_order_item = %s""",
			(PENDING, sales_order_item),
		)[0][0]
	)


def _pending_boxes(allocations):
	"""Whole boxes a set of allocation rows fills: per box (a mix once, by its scarcest line), each line's
	stems over its share of a box."""
	stems = defaultdict(float)
	for a in allocations:
		stems[a["sales_order_item"]] += flt(a.get("qty"))
	if not stems:
		return 0
	lines = frappe.get_all(
		"Sales Order Item",
		filters={
			"parent": (
				"in",
				list(
					set(
						frappe.get_all(
							"Sales Order Item", filters={"name": ("in", list(stems))}, pluck="parent"
						)
					)
				),
			)
		},
		fields=[
			"name AS sales_order_item",
			"parent",
			"custom_mix_name",
			"stock_qty AS original_stock_qty",
			"custom_number_of_boxes",
			"custom_mixed_box",
			"custom_mixed_bunch",
			"custom_packrate",
			"custom_packrate_mixed_box",
			"custom_mix_group",
			"custom_bunch_group",
		],
	)
	keys = box_keys(lines)
	# every line of a box counts, not only those these rows feed: a mix is as full as its scarcest line, and a
	# line with nothing waiting holds only what it was allocated before
	groups = defaultdict(list)
	for ln in lines:
		ln["_box"] = keys[ln.sales_order_item]
		groups[_box_key(ln)].append(ln)
	fed = {_box_key(ln) for ln in lines if ln.sales_order_item in stems}

	def boxes(members, extra):
		counts = []
		for ln in members:
			pb = _per_box(ln)
			if pb > 0:
				have = flt(sa._cumulative_allocated_stems(ln.sales_order_item)) + extra(ln)
				counts.append(int(have / pb + 1e-9))
		return min(counts) if counts else 0

	return sum(
		max(0, boxes(m, lambda ln: stems.get(ln.sales_order_item, 0)) - boxes(m, lambda ln: 0))
		for key, m in groups.items()
		if key in fed
	)


def _add_pending(location, sales_order, rows, teams, source="Picked"):
	"""Add allocation rows to an order's allocation waiting release at the location (made if it has none),
	the same bucket and line adding up. Kept by Allocate all: it is the planner's own pick now."""
	name = frappe.db.get_value(
		PENDING, {"sales_order": sales_order, "location": location, "status": "Pending"}, "name"
	)
	kept, all_teams = [], {}
	if name:
		doc = frappe.get_doc(PENDING, name)
		for r in doc.allocations:
			kept.append(
				{
					"item_code": r.item_code,
					"bucket_id": r.bucket_id,
					"qty": flt(r.qty),
					"sales_order_item": r.sales_order_item,
					"stem_length": r.stem_length or "",
					"warehouse": r.warehouse or "",
					"uom": r.uom or "",
					"stock_uom": r.stock_uom or "",
					"conversion_factor": flt(r.conversion_factor) or 1,
					"length_status": r.length_status or "exact",
					"downgrade_reason": r.downgrade_reason or "",
				}
			)
			if r.team:
				all_teams[r.sales_order_item] = r.team
	all_teams.update({k: v for k, v in (teams or {}).items() if v})
	merged = {}
	for a in kept + [r for r in rows if flt(r.get("qty")) > 0]:
		key = (a["sales_order_item"], a["bucket_id"], a.get("stem_length") or "")
		if key in merged:
			merged[key]["qty"] += flt(a["qty"])
		else:
			merged[key] = dict(a)
	allocations = list(merged.values())
	return _save_pending(location, sales_order, allocations, all_teams, _pending_boxes(allocations), source)


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def move_from_order(
	from_item: str,
	to_item: str,
	location: str,
	stems: float | None = None,
	downgrade_reason: str | None = None,
):
	"""Move what a short line needs (up to `stems`) from another order's line, bucket by bucket: the
	buckets of that line that fit the short one, as the Shortages tab lists them."""
	dst = frappe.db.get_value(
		"Sales Order Item",
		to_item,
		["parent", "item_code", "custom_length", "custom_cut_stage"],
		as_dict=True,
	)
	if not dst:
		frappe.throw(_("Order line not found."))
	location_farms = sa._get_production_config()["farms_by_location"].get(location) or []
	line = {
		"item_code": dst.item_code,
		"required_length": dst.custom_length,
		"custom_cut_stage": dst.custom_cut_stage,
	}
	buckets = [
		r for r in _donors(line, dst.parent, location_farms, location) if r.sales_order_item == from_item
	]
	if not buckets:
		frappe.throw(_("That order holds no bucket that fits this line any more."))
	left = flt(stems) or None
	moved, names = 0.0, {}
	for b in buckets:
		if left is not None and left <= 0:
			break
		try:
			r = move_bucket(from_item, b.bucket_id, b.stem_length, to_item, location, downgrade_reason, left)
		except frappe.ValidationError:
			# the line is filled, or this bucket no longer fits: what moved so far stays
			frappe.clear_messages()
			if moved:
				break
			raise
		moved += flt(r["moved"])
		if left is not None:
			left -= flt(r["moved"])
		names = r
	return {"moved": moved, "from": names.get("from"), "to": names.get("to"), "buckets": len(buckets)}


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def take_hold(
	location: str,
	from_item: str,
	bucket_id: str,
	stem_length: str,
	to_item: str,
	kind: str,
	downgrade_reason: str | None = None,
):
	"""Take a bucket's stems another order holds for this line (`to_item`), waiting release here: only from an
	allocation still waiting release (move_bucket). Stems on a pick list -- submitted, or a draft waiting its
	transfer -- are never taken off it."""
	if kind != "pending":
		frappe.throw(_("{0} is on a pick list: its stems are not taken off it.").format(bucket_id))
	return move_bucket(from_item, bucket_id, stem_length, to_item, location, downgrade_reason)


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def set_pending_team(location: str, sales_order: str, team: str, lines: str | list | None = None):
	"""Give the lines of an order waiting release this team: every line, or only `lines` (one mix or one
	straight line), so one order can be packed by several teams."""
	if isinstance(lines, str):
		lines = json.loads(lines or "[]")
	if not frappe.db.exists("Packing Teams", team):
		frappe.throw(_("{0} is not a packing team.").format(team))
	from upande_packhouse.api.v2.allocation_teams import check_team_farm

	check_team_farm(team, sales_order, location)
	names = frappe.get_all(
		PENDING, filters={"status": "Pending", "location": location, "sales_order": sales_order}, pluck="name"
	)
	if not names:
		frappe.throw(_("{0} has nothing waiting to be released.").format(sales_order))
	only = " AND sales_order_item IN %(l)s" if lines else ""
	# the f-string hole is fixed SQL; values are bound
	frappe.db.sql(  # nosemgrep
		f"""UPDATE `tabPending Allocation Row` SET team = %(team)s
		WHERE parent IN %(p)s AND parenttype = %(dt)s{only}""",
		{"team": team, "p": tuple(names), "dt": PENDING, "l": tuple(lines or ("",))},
	)
	return {"success": True}


def _option_specs(spec, source, customer, varieties):
	"""[{name, varieties}] the line's own specification: per line, never the customer's others."""
	return [{"name": spec, "varieties": _spec_varieties(spec)}] if spec else []


def _spec_varieties(spec):
	"""[{variety, color, primary}] every variety a specification approves, its primary first."""
	if not spec:
		return []
	memo = _sub_memo()
	if memo is not None:
		specs = memo.setdefault("spec_varieties", {})
		if spec not in specs:
			specs[spec] = _spec_varieties_read(spec)
		return specs[spec]
	return _spec_varieties_read(spec)


def _spec_varieties_read(spec):
	rows = frappe.get_all(
		"Spec Approved Variety",
		filters={"parent": spec, "parenttype": "Specifications"},
		fields=["variety", "is_primary", "idx", "colour"],
		order_by="is_primary desc, idx asc",
	)
	return [
		{
			"variety": r.variety,
			"color": r.colour or frappe.get_cached_value("Item", r.variety, "custom_color") or "",
			"primary": cint(r.is_primary),
		}
		for r in rows
		if r.variety
	]


@frappe.whitelist()
def get_shortage_substitutes(sales_order_item: str, location: str, on_top: int | str | None = None):
	"""Varieties a short line could be changed to, with the stems free for it on this location's shelves at
	its length (exact) or longer (a downgrade), always of the ordered variety's colour. A line with a
	specification: only the varieties it approves, its primary first. A line without one: varieties of the
	same colour in the same crop. Free stock counts
	whether it is moving or not; non-moving stock (past the amber time) is shown apart and goes first.
	`on_top`: another variety is added on top of the line's own -- it takes all the line does not hold yet,
	whatever the line's own variety still has free."""
	from upande_packhouse.api.v2 import allocation_playground as pg

	memo = _sub_memo()
	ln = (memo or {}).get("soi", {}).get(sales_order_item) or frappe.db.get_value(
		"Sales Order Item",
		sales_order_item,
		[
			"parent",
			"item_code",
			"custom_length",
			"custom_line",
			"item_group",
			"stock_qty",
			"custom_number_of_boxes",
			"conversion_factor",
			"custom_mixed_box",
			"custom_mixed_bunch",
		],
		as_dict=True,
	)
	if not ln:
		frappe.throw(_("Order line not found."))
	farms = sa._get_production_config()["farms_by_location"].get(location) or []
	want = sa._parse_cm(ln.custom_length) or 0
	allocated = flt(sa._cumulative_allocated_stems(sales_order_item))
	color = frappe.get_cached_value("Item", ln.item_code, "custom_color") or ""
	# the approved varieties: the line's specification's, else the customer's, else every specification's
	# -- the customer's and everyone's of the ordered variety's colour and crop
	groups = _crops()
	crop = groups.get(ln.item_group)
	same_crop = [g for g, c in groups.items() if c == crop] if crop else [ln.item_group]
	customer = (memo or {}).get("customer", {}).get(ln.parent) or frappe.db.get_value(
		"Sales Order", ln.parent, "customer"
	)
	source, approved = sa.approved_varieties_for(
		ln.custom_line,
		customer,
		ln.item_code,
		color,
		same_crop,
	)
	varieties = [r.variety for r in approved]
	slot = {}
	# the specification's varieties of the ordered variety's colour only; with none of that colour, the spec's
	# varieties of a colour no other line of the order on that spec carries (the slot the ordered variety stands in for)
	if source == "spec" and color and varieties:
		info = _item_info(items=varieties)
		if info is not None:
			colour_of = {v: (info.get(v) or {}).get("color") or "" for v in varieties}
		else:
			colour_of = {
				i.name: i.custom_color or ""
				for i in frappe.get_all(
					"Item", filters={"name": ("in", varieties)}, fields=["name", "custom_color"]
				)
			}
		# a spec row can put a variety of another colour in a colour's slot (Wendy Kristy, Pink Bi, standing in
		# for Madam Cerise in the Cerise slot)
		slot = {
			r.variety: r.colour
			for r in frappe.get_all(
				"Spec Approved Variety",
				filters={"parent": ln.custom_line, "parenttype": "Specifications"},
				fields=["variety", "colour"],
			)
			if r.colour
		}
		# the line stands in the colour its own spec row gives it
		color = slot.get(ln.item_code) or color
		same = [v for v in varieties if colour_of.get(v) == color or slot.get(v) == color]
		if [v for v in same if v != ln.item_code]:
			varieties = same
		else:
			others = frappe.get_all(
				"Sales Order Item",
				filters={
					"parent": ln.parent,
					"name": ("!=", sales_order_item),
					"custom_line": ln.custom_line,
				},
				pluck="item_code",
			)
			taken = {
				slot.get(v) or frappe.get_cached_value("Item", v, "custom_color") or "" for v in others
			} | {colour_of.get(v) for v in others if v in colour_of and v not in slot}
			varieties = same + [
				v for v in varieties if v not in same and v not in others and colour_of.get(v) not in taken
			]
	amber = pg.amber_from_days()
	sales_order = ln.parent
	waiting = _waiting_release()

	def free_by_variety(names):
		"""{variety: free stems at the line's length or longer} on the location's shelves."""
		agg = defaultdict(lambda: {"free": 0.0, "exact": 0.0, "longer": 0.0, "non_moving": 0.0, "oldest": 0})
		rows = []
		for r in _stock_of(farms, names) if names else ():
			# each row's length and free stems worked out once for every line that reads it
			if "_cm" not in r:
				r["_cm"] = sa._parse_cm(r.stem_length) or 0
				r["_free"] = _free_now(r, (), waiting)
			if r["_cm"] >= want and r["_free"] > 0:
				rows.append(r)
		owned = _owned_elsewhere(rows, sales_order)
		for r in rows:
			cm = r["_cm"]
			free = 0.0 if r.bucket_id in owned else r["_free"]
			if free <= 0:
				continue
			a = agg[r.variety]
			a["free"] += free
			a["exact" if cm == want else "longer"] += free
			if cint(r.age_days) >= amber:
				a["non_moving"] += free
			a["oldest"] = max(a["oldest"], cint(r.age_days))
		return agg

	primary = {r.variety for r in approved if cint(r.is_primary)}
	rank = {v: i for i, v in enumerate(varieties)}
	options = [
		{
			"variety": v,
			"primary": v in primary,
			"color": slot.get(v) or frappe.get_cached_value("Item", v, "custom_color"),
			**a,
		}
		for v, a in free_by_variety(varieties).items()
	]
	# the spec's own order; without a spec, non-moving stock first, then the most stems
	options.sort(
		key=lambda o: (
			(rank.get(o["variety"], 0), -o["free"])
			if source in ("spec", "customer")
			else (-o["non_moving"], -o["free"])
		)
	)
	# the other choice: varieties of the ordered one's colour in its item group's family (the group, its parent
	# and every group under that parent) -- e.g. a Spray Roses line sees every white spray
	family, group_root = _group_family(ln.item_code)
	info = _item_info(groups=family if color else None)
	if not (color and family):
		same_color = []
	elif info is not None:
		fam = set(family)
		same_color = [
			v
			for v, x in info.items()
			if x["group"] in fam and x["color"] == color and not x["disabled"] and v != ln.item_code
		]
	else:
		same_color = frappe.get_all(
			"Item",
			filters={
				"item_group": ("in", family),
				"custom_color": color,
				"disabled": 0,
				"name": ("!=", ln.item_code),
			},
			pluck="name",
		)
	color_options = [
		{
			"variety": v,
			"primary": False,
			"color": color,
			"group": frappe.get_cached_value("Item", v, "item_group"),
			**a,
		}
		for v, a in free_by_variety(same_color).items()
	]
	color_options.sort(key=lambda o: (-o["non_moving"], -o["free"]))
	# the third choice: every variety of the ordered one's own item group (Spray Roses - Premium, Standard Roses -
	# Garden ...), any colour -- a swap the specification and the colour do not cover is made here, on the line,
	# never by deleting and re-adding it on the Sales Order (that drops it out of its mix)
	group = frappe.get_cached_value("Item", ln.item_code, "item_group") or ""
	if not group:
		in_group = []
	else:
		ginfo = _item_info(groups=[group])
		if ginfo is not None:
			in_group = [
				v for v, x in ginfo.items() if x["group"] == group and not x["disabled"] and v != ln.item_code
			]
		else:
			in_group = frappe.get_all(
				"Item",
				filters={"item_group": group, "disabled": 0, "name": ("!=", ln.item_code)},
				pluck="name",
			)
	group_options = [
		{
			"variety": v,
			"primary": False,
			"color": frappe.get_cached_value("Item", v, "custom_color") or "",
			"group": group,
			**a,
		}
		for v, a in free_by_variety(in_group).items()
	]
	# the ordered colour first, then non-moving stock, then the most stems
	group_options.sort(key=lambda o: (o["color"] != color, -o["non_moving"], -o["free"]))
	# Add variety takes no more than the variety has free, in whole boxes of the line: the rest stays on the
	# line's own variety
	box = flt(ln.stock_qty) / (cint(ln.custom_number_of_boxes) or 1) or 1
	# the line's own variety: what it holds and what is free for it, for splitting the line across varieties
	own_rows = _stock_of(farms, [ln.item_code])
	own_owned = _owned_elsewhere([r for r in own_rows if flt(r.allocatable) > 0], sales_order)
	own_free = sum(
		_free_now(r, own_owned, waiting) for r in own_rows if (sa._parse_cm(r.stem_length) or 0) >= want
	)
	keeps_free = 0 if cint(on_top) else own_free
	add_stems = _add_stems(sales_order_item, ln, allocated, keeps_free)
	add_mode, step = "boxes", box
	held = allocated + _pending_stems(sales_order_item)
	gap = flt(ln.stock_qty) - held - keeps_free
	# a line of a mix can also take another variety in the same boxes, beside it, for as many stems as that
	# variety has (whole bunches in every box). A line already part on a pick list keeps what is placed: the
	# other variety takes only what is still short. Each variety takes the way that uses more of its stems:
	# whole later boxes, or a share of every box.
	share_step = 0
	if (cint(ln.custom_mixed_box) or cint(ln.custom_mixed_bunch)) and gap > 1e-9:
		# a variety of the same slot packs beside it stem for stem: no whole bunches a box needed
		share_step = 1
	share_room = (
		math.floor(max(0, flt(ln.stock_qty) - held) / share_step + 1e-9) * share_step if share_step else 0
	)
	for o in options + color_options + group_options:
		by_boxes = min(add_stems, math.floor(o["free"] / box + 1e-9) * box)
		by_share = (
			math.floor(min(o["free"], gap, share_room) / share_step + 1e-9) * share_step if share_step else 0
		)
		if by_share > by_boxes:
			o["adds"], o["mode"] = by_share, "share"
		else:
			o["adds"], o["mode"] = by_boxes, "boxes"
	if share_step:
		add_stems = max(add_stems, min(gap, share_room))
		add_mode, step = "share", share_step
	# a straight line of sprays or fillers can share its box too: it keeps what it holds and has free, the added
	# variety fills the rest of the box in whole bunches beside it (the two lines become one box of two varieties).
	# A standard rose's box is never mixed: the added variety takes the line's remaining whole boxes.
	splittable = not (cint(ln.custom_mixed_box) or cint(ln.custom_mixed_bunch))
	bunch = flt(ln.conversion_factor) or 1
	own_gap = max(0.0, flt(ln.stock_qty) - held - own_free)
	if splittable and own_gap > 1e-9 and not _is_standard_rose(ln.item_code):
		want_share = math.ceil(own_gap / bunch - 1e-9) * bunch
		for o in options + color_options + group_options:
			by_share = min(want_share, math.floor(o["free"] / bunch + 1e-9) * bunch)
			# only a share that completes the boxes (they are held once full); taking the whole line is a substitute
			if own_gap - 1e-9 <= by_share < flt(ln.stock_qty) - held - 1e-9:
				o["adds"], o["mode"] = by_share, "box_share"
		if any(o.get("mode") == "box_share" for o in options + color_options + group_options):
			add_stems = max(add_stems, want_share)
	return {
		"source": source,
		# the line's specification, shown on the substitute dialog, with every variety it approves
		"spec": ln.custom_line or "",
		"spec_varieties": _spec_varieties(ln.custom_line),
		# the specifications the options come from: the line's own, else the customer's, else the
		# active ones approving an offered variety -- each with every variety it approves
		"specs": _option_specs(ln.custom_line, source, customer, [o["variety"] for o in options]),
		"customer": customer,
		"color": color,
		"variety": ln.item_code,
		"length": ln.custom_length,
		"needed": flt(ln.stock_qty),
		"allocated": allocated,
		"held": held,
		"own_free": own_free,
		"keeps_free": keeps_free,
		"per_box": flt(ln.stock_qty) / (cint(ln.custom_number_of_boxes) or 1),
		"per_bunch": flt(ln.conversion_factor) or 1,
		"add_mode": add_mode,
		"add_step": step,
		"splittable": splittable,
		"add_stems": add_stems,
		"options": options,
		# the same colour in the item group's family, spec or no spec
		"color_options": color_options,
		"item_group": group_root,
		# every colour of the ordered variety's own item group
		"group_options": group_options,
		"group": group,
	}


def _group_family(item_code):
	"""([item groups], root): the variety's item group with its parent and every group under that parent
	(the group itself and those under it when it has no parent but All Item Groups). Once per variety while
	many lines' substitutes are read."""
	memo = _sub_memo()
	if memo is not None:
		group = frappe.get_cached_value("Item", item_code, "item_group")
		fams = memo.setdefault("family", {})
		if group not in fams:
			fams[group] = _group_family_read(item_code)
		return fams[group]
	return _group_family_read(item_code)


def _item_info(groups=None, items=None):
	"""{item: {group, color, disabled}} of the items in these item groups and of these items, each read once
	while many lines' substitutes are read (None outside such a read)."""
	memo = _sub_memo()
	if memo is None:
		return None
	info = memo.setdefault("item_info", {})
	seen = memo.setdefault("item_groups_read", set())
	groups = [g for g in groups or () if g not in seen]
	items = [i for i in items or () if i not in info]
	if groups or items:
		cond, args = [], {}
		if groups:
			cond.append("item_group IN %(g)s")
			args["g"] = tuple(groups)
		if items:
			cond.append("name IN %(i)s")
			args["i"] = tuple(items)
		for r in frappe.db.sql(
			"SELECT name, item_group, custom_color, disabled FROM `tabItem` WHERE " + " OR ".join(cond),
			args,
			as_dict=True,
		):
			info[r.name] = {
				"group": r.item_group,
				"color": r.custom_color or "",
				"disabled": cint(r.disabled),
			}
		seen.update(groups)
	return info


def _is_standard_rose(item_code):
	"""A standard rose (its Item Group under Standard Roses): not a spray, not a filler."""
	from upande_packhouse.item_groups import resolve_rose_item_groups

	group = frappe.get_cached_value("Item", item_code, "item_group")
	return bool(group) and resolve_rose_item_groups({group}).get(group) == "Standard Roses"


def _group_family_read(item_code):
	group = frappe.get_cached_value("Item", item_code, "item_group")
	if not group:
		return [], ""
	parent = frappe.get_cached_value("Item Group", group, "parent_item_group")
	root = group if not parent or parent == "All Item Groups" else parent
	lft, rgt = frappe.get_cached_value("Item Group", root, ["lft", "rgt"]) or (None, None)
	if lft is None:
		return [group], root
	return (
		frappe.get_all("Item Group", filters={"lft": (">=", lft), "rgt": ("<=", rgt)}, pluck="name"),
		root,
	)


def _next_group(sales_order, field, group):
	"""The group a split's later boxes become: the next one in the group's own numbering -- "<spec>::5" after a
	spec's "<spec>::1".."::4" (the spec import's names), else the next plain number on the order."""
	values = [
		str(v or "")
		for v in frappe.get_all(
			"Sales Order Item", filters={"parent": sales_order}, pluck=field, distinct=True
		)
	]
	group = str(group or "")
	if "::" in group:
		prefix = group.rsplit("::", 1)[0]
		used = [
			cint(v.rsplit("::", 1)[1])
			for v in values
			if v.rsplit("::", 1)[0] == prefix and v.rsplit("::", 1)[-1].isdigit()
		]
		return "{0}::{1}".format(prefix, max(used or [0]) + 1)
	return str(max([cint(v) for v in values if v.isdigit()] or [0]) + 1)


def _mix_members(row):
	"""The lines packed in the same mixed box or bunch as this one, in order, with the group's field."""
	field = "custom_bunch_group" if cint(row.get("custom_mixed_bunch")) else "custom_mix_group"
	lines = _order_lines(row["parent"])
	if lines is not None:
		return field, [m for m in lines if m.get(field) == row[field]]
	return (
		field,
		frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- the columns are the table's own, values are bound
			f"SELECT * FROM `tabSales Order Item` WHERE parent = %s AND `{field}` = %s ORDER BY idx",  # nosemgrep
			(row["parent"], row[field]),
			as_dict=True,
		),
	)


def _mix_keep_boxes(sales_order_item, row, allocated, own_free):
	"""(boxes the mix keeps as ordered, its boxes): the most boxes any variety of the mix already holds, or
	this line can fill with its own variety. The rest of the mix's boxes can take another variety."""
	_field, members = _mix_members(row)
	boxes = cint(row.get("custom_number_of_boxes")) or 1
	keep = 0
	for m in members:
		share = flt(m.stock_qty) / (cint(m.custom_number_of_boxes) or 1)
		held = _held_stems(m.name)
		if share:
			keep = max(keep, math.ceil(held / share - 1e-9))
	share = flt(row.get("stock_qty")) / boxes
	if share:
		keep = max(keep, math.floor((allocated + own_free) / share + 1e-9))
	return min(keep, boxes), boxes


def _order_lines(sales_order):
	"""Every line of the order (whole rows, in order) from the lines read once for all orders while many lines'
	substitutes are read; None outside such a read."""
	memo = _sub_memo()
	if memo is None or "order_lines" not in memo:
		return None
	return memo["order_lines"].get(sales_order, [])


def _add_stems(sales_order_item, ln, allocated, own_free):
	"""Stems another variety takes when added to this line: the boxes the line cannot fill itself."""
	stems = flt(ln.stock_qty)
	boxes = cint(ln.custom_number_of_boxes) or 1
	box = stems / boxes or 1
	if cint(ln.custom_mixed_box) or cint(ln.custom_mixed_bunch):
		lines = _order_lines(ln.parent) if ln.get("parent") else None
		row = [m for m in lines or () if m.name == sales_order_item] or frappe.db.sql(
			"SELECT * FROM `tabSales Order Item` WHERE name = %s", sales_order_item, as_dict=True
		)
		keep, boxes = _mix_keep_boxes(sales_order_item, row[0], allocated, own_free)
		return (boxes - keep) * box
	held = allocated + _pending_stems(sales_order_item)
	if held > 1e-9:
		# allocated part of the way: the planner may add another variety for any box not yet held, whatever the
		# line's own variety still has (its stock can be at another cut stage, farm or age than the line takes)
		return stems - min(stems, math.ceil(held / box - 1e-9) * box)
	keep = min(stems, math.floor(own_free / box + 1e-9) * box)
	return stems - keep


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def add_variety(
	sales_order_item: str,
	location: str,
	variety: str,
	bypass_cut_stage: int | str | None = None,
	on_top: int | str | None = None,
):
	"""Fill what a short line cannot fill itself with another variety. A straight line: the variety takes the
	line's remaining boxes as a line of its own. A line in a mix: the variety takes what the line's own variety
	cannot fill, beside it in the same boxes and bunches, stem for stem; the mix is never split."""
	sub = get_shortage_substitutes(sales_order_item, location, on_top=on_top)
	opt = next(
		(
			o
			for o in sub["options"] + sub.get("color_options", []) + sub.get("group_options", [])
			if o["variety"] == variety
		),
		None,
	)
	if not opt:
		frappe.throw(_("{0} is not a substitute for {1} here.").format(variety, sub["variety"]))
	# a mix is never split: the variety takes the line's remainder beside it in the same boxes
	if not sub["splittable"]:
		return _add_remainder(sales_order_item, location, variety, sub, opt, cint(bypass_cut_stage))
	if sub["add_stems"] <= 1e-9:
		frappe.throw(_("{0} can fill this line itself.").format(sub["variety"]))
	if opt.get("mode") == "box_share":
		return _add_box_share(sales_order_item, location, variety, sub, opt["adds"], cint(bypass_cut_stage))
	# only what the variety has on the shelves, in whole boxes: the rest stays on the line's own variety
	give = opt["adds"]
	if give <= 1e-9:
		frappe.throw(
			_("{0} has {1} stems free, less than the {2} it needs.").format(
				variety, int(opt["free"]), int(sub.get("add_step") or sub["per_box"])
			)
		)
	return split_substitute(sales_order_item, location, [{"variety": variety, "stems": give}])


def _add_box_share(sales_order_item, location, variety, sub, give, bypass=0):
	"""A straight line short of stems shares its boxes with another variety: it keeps what it holds and has free,
	`variety` takes `give` stems (whole bunches) beside it, spread evenly over its boxes. Both are held at once."""
	stems = flt(sub["needed"])
	so = frappe.db.get_value("Sales Order Item", sales_order_item, "parent")
	keep = min(stems - give, flt(sub["held"]) + flt(sub["own_free"]))
	short = max(0.0, stems - keep - give)
	if short > 1e-9:
		summary = _(
			"Added {0} {1} stems to {2}, which required {3}: {2} fills {4}, {0} adds all {1} it has free; "
			"{5} stems are still short."
		).format(variety, _num(give), sub["variety"], _num(stems), _num(keep), _num(short))
	else:
		summary = _(
			"Added {0} {1} stems to {2}, which required {3}: {2} fills {4}, {0} fills the remaining {1}."
		).format(variety, _num(give), sub["variety"], _num(stems), _num(keep))
	was, frappe.flags.sa2_one_commit = frappe.flags.get("sa2_one_commit"), True
	try:
		_make_shared_box(sales_order_item)
		out = _share_spread(sales_order_item, location, variety, give)
		lines = [sales_order_item] + ([out["later"]] if out.get("later") else [])
		lines += [p["sales_order_item"] for p in out["parts"]]
		out["proposed"] = _hold_lines(location, so, lines, bypass)
	except Exception:
		frappe.db.rollback()
		raise
	finally:
		frappe.flags.sa2_one_commit = was
	_split_commit()
	out["adds"] = give
	out["summary"] = summary
	return out


def _make_shared_box(sales_order_item):
	"""A straight line turned into a mixed box of its own (the order's next mix group), so a variety added beside
	it packs in the same boxes."""
	row = frappe.db.get_value(
		"Sales Order Item",
		sales_order_item,
		["parent", "stock_qty", "custom_number_of_boxes", "custom_mix_name", "custom_line", "item_name"],
		as_dict=True,
	)
	groups = frappe.db.sql_list(
		"SELECT custom_mix_group FROM `tabSales Order Item` WHERE parent = %s AND IFNULL(custom_mix_group, '') != ''",
		row.parent,
	)
	nxt = max([cint(g) for g in groups if str(g).strip().isdigit()] or [0]) + 1
	frappe.db.set_value(
		"Sales Order Item",
		sales_order_item,
		{
			"custom_mixed_box": 1,
			"custom_mix_group": str(nxt),
			"custom_mix_name": row.custom_mix_name or row.custom_line or row.item_name,
			"custom_packrate_mixed_box": flt(row.stock_qty) / (cint(row.custom_number_of_boxes) or 1),
		},
		update_modified=False,
	)


def _add_remainder(sales_order_item, location, variety, sub, opt, bypass=0):
	"""A line of a mix: its own variety keeps all it holds and has free, `variety` (the same slot's) takes the rest
	-- as much of it as `variety` has free -- as a line of the same mix and boxes, packed in the same bunches stem
	for stem (A + B = the line's stems), and both are held at once. What neither has stays short on the line."""
	stems = flt(sub["needed"])
	so = frappe.db.get_value("Sales Order Item", sales_order_item, "parent")
	keep = min(stems, flt(sub["held"]) + flt(sub.get("keeps_free", sub["own_free"])))
	gap = stems - keep
	if gap <= 1e-9:
		frappe.throw(_("{0} can fill this line itself.").format(sub["variety"]))
	# every stem the added variety has free goes in, up to the gap
	give = min(gap, math.floor(flt(opt["free"]) + 1e-9))
	if give <= 0:
		frappe.throw(_("{0} has no stems free.").format(variety))
	short = gap - give
	if short > 1e-9:
		summary = _(
			"Added {0} {1} stems to {2}, which required {3}: {2} fills {4}, {0} adds all {1} it has free; "
			"{5} stems are still short."
		).format(variety, _num(give), sub["variety"], _num(stems), _num(keep), _num(short))
	else:
		summary = _(
			"Added {0} {1} stems to {2}, which required {3}: {2} fills {4}, {0} fills the remaining {1}."
		).format(variety, _num(give), sub["variety"], _num(stems), _num(keep))
	if give >= stems - 1e-9:
		# nothing of the line's own variety: the variety takes the whole line (onto its own line in the mix if it
		# has one there)
		res = sa.substitute_variety(so, sales_order_item, variety)
		if not res.get("success"):
			frappe.throw(res.get("message") or _("Could not substitute."))
		line = res.get("sales_order_item") or sales_order_item
		proposed = _hold_lines(location, so, [line], bypass)
		frappe.db.commit()  # nosemgrep
		return {
			"kept": 0,
			"parts": [{"variety": variety, "stems": stems, "sales_order_item": line}],
			"proposed": proposed,
			"adds": give,
			"summary": summary,
		}
	was, frappe.flags.sa2_one_commit = frappe.flags.get("sa2_one_commit"), True
	try:
		out = _share_split(sales_order_item, variety, give, message=summary)
		new = out["parts"][0]["sales_order_item"]
		out["proposed"] = _hold_lines(location, so, [sales_order_item, new], bypass)
	except Exception:
		frappe.db.rollback()
		raise
	finally:
		frappe.flags.sa2_one_commit = was
	_split_commit()
	out["adds"] = give
	out["summary"] = summary
	return out


def _num(v):
	return int(v) if abs(v - round(v)) < 1e-9 else round(v, 2)


def _hold_lines(location, sales_order, sois, bypass=0):
	"""Hold what these lines still need from the shelves, oldest buckets first, stems not rounded to bunches
	(Allocate all proposal). Returns the stems held."""
	want = set(sois)
	items = [
		i
		for i in sa.get_sales_order_items_with_buckets(
			sales_order, location, bypass_cut_stage=1 if bypass or sa.bypass_cut_stage_default() else 0
		)
		or []
		if i["sales_order_item"] in want
	]
	for it in items:
		it["sales_order"] = sales_order
		it["total_allocated_qty"] = flt(it.get("total_allocated_qty")) + _pending_stems(
			it["sales_order_item"]
		)
	_hold_to_plan(items)
	taken, picks = {}, []
	for it in items:
		if _left(it) > 1e-9:
			picks += _fifo_pick(it, _left(it), taken, whole_bunches=False)[0]
	return _add_checked(location, sales_order, picks, whole_bunches=False) if picks else 0


def _split_commit():
	"""Save a variety split -- unless it is one step of a split saved as one (_share_spread)."""
	if not frappe.flags.get("sa2_one_commit"):
		frappe.db.commit()  # nosemgrep


def _share_spread(sales_order_item, location, variety, give):
	"""Put `give` stems of another variety beside a line of a mix, spread over its boxes in whole bunches: an
	even share in every box, and when the bunches do not divide evenly, the first boxes take one bunch more
	(the mix is split into those boxes and the rest, each with its own share)."""
	row = frappe.db.get_value(
		"Sales Order Item",
		sales_order_item,
		["parent", "custom_number_of_boxes", "conversion_factor"],
		as_dict=True,
	)
	boxes = cint(row.custom_number_of_boxes) or 1
	bunch = flt(row.conversion_factor) or 1
	q, rem = divmod(int(give / bunch + 1e-9), boxes)
	if not rem:
		return _share_split(sales_order_item, variety, q * boxes * bunch)
	# a spec's mixed bunches share this box: it is not split by boxes, so every box takes the even share
	lines = frappe.get_all(
		"Sales Order Item",
		filters={"parent": row.parent},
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
	if any(keys[ln.name] == keys[sales_order_item] and cint(ln.custom_mixed_bunch) for ln in lines):
		if not q:
			frappe.throw(
				_("{0} stems do not reach one bunch in each of the {1} boxes.").format(int(give), boxes)
			)
		return _share_split(sales_order_item, variety, q * boxes * bunch)
	# the first `rem` boxes take q + 1 bunches, the other boxes q -- three steps saved as one: a step that fails
	# leaves the order as it was, never split half way
	was, frappe.flags.sa2_one_commit = frappe.flags.get("sa2_one_commit"), True
	try:
		split = _split_mix(sales_order_item, location, None, boxes - rem, plain=True)
		later = next(p["sales_order_item"] for p in split["parts"] if p["from"] == sales_order_item)
		parts = _share_split(sales_order_item, variety, (q + 1) * rem * bunch)["parts"]
		if q:
			parts += _share_split(later, variety, q * (boxes - rem) * bunch)["parts"]
	except Exception:
		frappe.db.rollback()
		raise
	finally:
		frappe.flags.sa2_one_commit = was
	_split_commit()
	return {
		"kept": flt(frappe.db.get_value("Sales Order Item", sales_order_item, "stock_qty")),
		"parts": parts,
		"later": later,
	}


def _share_split(sales_order_item, variety, give, message=None):
	"""A line of a mix gives `give` stems of its share of every box to another variety: a new line of the
	same mix, the same boxes, beside it in each box. The box still holds what it was ordered to."""
	row = frappe.db.sql("SELECT * FROM `tabSales Order Item` WHERE name = %s", sales_order_item, as_dict=True)
	if not row:
		frappe.throw(_("Order line not found."))
	row = row[0]
	if frappe.db.get_value("Sales Order", row.parent, "docstatus") != 1:
		frappe.throw(_("The order is not submitted."))
	stems = flt(row.stock_qty)
	boxes = cint(row.custom_number_of_boxes) or 1
	held = flt(sa._cumulative_allocated_stems(sales_order_item)) + _pending_stems(sales_order_item)
	if give <= 0 or stems - give < held - 1e-6:
		frappe.throw(
			_("{0} already has {1} stems allocated; it can give no more than {2}.").format(
				row.item_code, int(held), int(max(0, stems - held))
			)
		)
	share = give / stems
	cols = set(frappe.db.get_table_columns("Sales Order Item"))
	# the variety already has a line in this part of the mix: the stems go onto it, never a second line of it
	target = _same_variety_line(row, variety)
	if target:
		return _give_to_line(row, target, give, share, boxes, cols, message)
	item = frappe.db.get_value("Item", variety, ["item_name", "description"], as_dict=True)
	new = dict(row)
	for f in SPLIT_SCALED:
		if f in new and new[f] is not None:
			new[f] = flt(flt(row[f]) * share, 6)
	new.update(
		name=frappe.generate_hash(length=10),
		idx=cint(row.idx) + 1,
		item_code=variety,
		item_name=item.item_name,
		description=item.description or item.item_name,
		custom_number_of_boxes=boxes,
		custom_packrate_mixed_box=give / boxes,
		custom_packrate=str(int(give / boxes)) if row.get("custom_packrate") else row.get("custom_packrate"),
		custom_opl=None,
		custom_fully_allocated=0,
		delivered_qty=0,
		picked_qty=0,
		creation=frappe.utils.now(),
		modified=frappe.utils.now(),
	)
	# the new line sits right after the one it shares the box with
	frappe.db.sql(
		"UPDATE `tabSales Order Item` SET idx = idx + 1 WHERE parent = %s AND idx > %s", (row.parent, row.idx)
	)
	keep_cols = {k: v for k, v in new.items() if k in cols}
	frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- the columns are the table's own, values are bound
		"INSERT INTO `tabSales Order Item` ({0}) VALUES ({1})".format(  # nosemgrep
			", ".join(f"`{k}`" for k in keep_cols), ", ".join(["%s"] * len(keep_cols))
		),
		list(keep_cols.values()),
	)
	sets = {
		f: flt(flt(row[f]) * (1 - share), 6) for f in SPLIT_SCALED if f in cols and row.get(f) is not None
	}
	sets["custom_packrate_mixed_box"] = (stems - give) / boxes
	if row.get("custom_packrate"):
		sets["custom_packrate"] = str(int((stems - give) / boxes))
	frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- the columns are the table's own, values are bound
		"UPDATE `tabSales Order Item` SET {0}, modified = NOW() WHERE name = %(name)s".format(  # nosemgrep
			", ".join(f"`{k}` = %({k})s" for k in sets)
		),
		{**sets, "name": sales_order_item},
	)
	frappe.db.sql("UPDATE `tabSales Order` SET modified = NOW() WHERE name = %s", row.parent)
	allocation_plan.replan_split([(sales_order_item, [new["name"]])])
	_split_commit()
	what = message or "{0} gives {1} stems of each box's share to {2} ({3} boxes)".format(
		row.item_code, int(give), variety, boxes
	)
	frappe.log_error(title="Variety split", message="{0} {1}: {2}".format(row.parent, sales_order_item, what))
	from upande_packhouse.allocation_log import log

	log("Variety added", what, sales_order_item=sales_order_item)

	return {
		"kept": stems - give,
		"parts": [{"variety": variety, "stems": give, "sales_order_item": new["name"]}],
	}


def _same_variety_line(row, variety):
	"""The order's line of `variety` in the same part of the same mix as `row` (its mixed bunch, or its mixed box),
	at the same length, unit, price and boxes -- the one a share given to `variety` goes onto. None when there is
	none: a new line is made."""
	if cint(row.custom_mixed_bunch) and row.custom_bunch_group:
		part = "IFNULL(custom_mixed_bunch, 0) = 1 AND custom_bunch_group = %(g)s"
		group = row.custom_bunch_group
	elif cint(row.custom_mixed_box) and row.custom_mix_group:
		part = "IFNULL(custom_mixed_box, 0) = 1 AND IFNULL(custom_mixed_bunch, 0) = 0 AND custom_mix_group = %(g)s"
		group = row.custom_mix_group
	else:
		return None
	found = frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- `part` is one of the two fixed clauses above
		"""SELECT * FROM `tabSales Order Item`
		   WHERE parent = %(so)s AND name != %(me)s AND item_code = %(v)s AND IFNULL(custom_length, '') = %(len)s
		     AND uom = %(uom)s AND conversion_factor = %(cf)s AND rate = %(rate)s
		     AND IFNULL(custom_number_of_boxes, 0) = %(boxes)s AND IFNULL(delivered_qty, 0) = 0 AND """
		+ part
		+ " ORDER BY idx LIMIT 1",
		{
			"so": row.parent,
			"me": row.name,
			"v": variety,
			"len": row.custom_length or "",
			"uom": row.uom,
			"cf": row.conversion_factor,
			"rate": row.rate,
			"boxes": cint(row.custom_number_of_boxes),
			"g": group,
		},
		as_dict=True,
	)
	return found[0] if found else None


def _give_to_line(row, target, give, share, boxes, cols, message=None):
	"""`row` gives `give` stems of its share of every box to `target`, the line its new variety already has in the
	same part of the mix: one line of the variety, the box holding what it was ordered to. The plan follows: the
	source's confirmations keep their share, `target`'s grows by what was given (an expected-harvest confirmation
	of its own when it had none)."""
	moved = {f: flt(flt(row[f]) * share, 6) for f in SPLIT_SCALED if f in cols and row.get(f) is not None}
	adds = {f: flt(flt(target.get(f)) + v, 6) for f, v in moved.items()}
	adds["custom_packrate_mixed_box"] = flt(target.custom_packrate_mixed_box) + give / boxes
	if target.get("custom_packrate"):
		adds["custom_packrate"] = str(int(adds["custom_packrate_mixed_box"]))
	keeps = {f: flt(flt(row[f]) - v, 6) for f, v in moved.items()}
	keeps["custom_packrate_mixed_box"] = (flt(row.stock_qty) - give) / boxes
	if row.get("custom_packrate"):
		keeps["custom_packrate"] = str(int((flt(row.stock_qty) - give) / boxes))
	for name, sets in ((target.name, adds), (row.name, keeps)):
		frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- the columns are the table's own, values are bound
			"UPDATE `tabSales Order Item` SET {0}, modified = NOW() WHERE name = %(name)s".format(  # nosemgrep
				", ".join(f"`{k}` = %({k})s" for k in sets)
			),
			{**sets, "name": name},
		)
	frappe.db.sql("UPDATE `tabSales Order` SET modified = NOW() WHERE name = %s", row.parent)

	# the plan: the source keeps its share, the variety's line takes what was given
	src = allocation_plan.live_confirmations(soi=row.name)
	planned = sum(flt(c.stems) for c in src)
	main = max(src, key=lambda c: flt(c.stems)) if src else None
	# whole stems, taken off the expected harvest first: what is already held from the shelf stays held
	to_plan = float(round(planned * share))
	take = to_plan
	for c in sorted(src, key=lambda c: (c.source == "Real", -flt(c.stems))):
		cut = min(flt(c.stems), take)
		if cut <= 1e-6:
			continue
		take -= cut
		if flt(c.stems) - cut <= 1e-6:
			allocation_plan.release_confirmation(c.name, "Manual", keep_open=True)
		else:
			frappe.db.set_value("Allocation Confirmation", c.name, "stems", flt(c.stems) - cut)
	if main and to_plan > 1e-6:
		have = allocation_plan.live_confirmations(soi=target.name)
		grow = max(have, key=lambda c: flt(c.stems)) if have else None
		if grow:
			frappe.db.set_value("Allocation Confirmation", grow.name, "stems", flt(grow.stems) + to_plan)
		else:
			from upande_packhouse.api.v2 import allocation_guards as guards

			allocation_plan._confirmation(
				frappe.get_doc("Allocation Plan", main.plan),
				{
					"sales_order": target.parent,
					"sales_order_item": target.name,
					"customer": main.customer,
					"ordered_variety": target.item_code,
					"ordered_length": target.custom_length,
					"mix_key": guards._mix_key(target),
				},
				"Virtual",
				to_plan,
				main.farm,
				target.item_code,
				target.custom_length,
				forecast_basis=main.forecast_basis,
				team=main.team,
			)
	if main:
		allocation_plan.refresh_mirror(row.parent, row.name, main.farm)
		allocation_plan.refresh_mirror(row.parent, target.name, main.farm)
	_split_commit()
	what = message or "{0} gives {1} stems of each box's share to {2} ({3} boxes)".format(
		row.item_code, int(give), target.item_code, boxes
	)
	frappe.log_error(title="Variety split", message="{0} {1}: {2}".format(row.parent, row.name, what))
	from upande_packhouse.allocation_log import log

	log("Variety added", what, sales_order_item=row.name)
	return {
		"kept": flt(row.stock_qty) - give,
		"parts": [{"variety": target.item_code, "stems": give, "sales_order_item": target.name}],
	}


def _split_mix(sales_order_item, location, variety, new_boxes=None, plain=False):
	"""Split a mix by boxes: its first boxes stay as they are, the rest become a mix of their own (the same
	varieties; with `variety` in this line's place unless `plain`)."""
	row = frappe.db.sql("SELECT * FROM `tabSales Order Item` WHERE name = %s", sales_order_item, as_dict=True)
	if not row:
		frappe.throw(_("Order line not found."))
	row = row[0]
	so = row.parent
	if frappe.db.get_value("Sales Order", so, "docstatus") != 1:
		frappe.throw(_("The order is not submitted."))
	if plain:
		boxes = cint(row.custom_number_of_boxes) or 1
		keep = boxes - cint(new_boxes)
		if not 0 < keep < boxes:
			frappe.throw(_("A mix of {0} boxes cannot keep {1}.").format(boxes, keep))
	else:
		sub = get_shortage_substitutes(sales_order_item, location)
		keep, boxes = _mix_keep_boxes(sales_order_item, row, sub["allocated"], sub["own_free"])
		# the new variety takes only the boxes its free stems fill; the mix keeps the rest as ordered
		if new_boxes is not None:
			keep = max(keep, boxes - max(0, cint(new_boxes)))
		if keep >= boxes:
			frappe.throw(_("{0} can fill this line itself.").format(row.item_code))
		# nothing of the mix held yet: the line's variety is simply replaced
		if keep <= 0:
			return sa.substitute_variety(so, sales_order_item, variety)
	field, members = _mix_members(row)
	cols = set(frappe.db.get_table_columns("Sales Order Item"))
	group = _next_group(so, field, row[field])
	last = max(cint(m.idx) for m in members)
	later = len(members)
	# the new mix's boxes come straight after the mix's own: every later box keeps its number
	frappe.db.sql(
		"UPDATE `tabSales Order Item` SET idx = idx + %s WHERE parent = %s AND idx > %s", (later, so, last)
	)
	item = (
		frappe.db.get_value("Item", variety, ["item_name", "description"], as_dict=True)
		if not plain
		else None
	)
	made = []
	for i, m in enumerate(members, 1):
		n = cint(m.custom_number_of_boxes) or boxes
		share = keep / n
		new = dict(m)
		for f in SPLIT_SCALED:
			if f in new and new[f] is not None:
				new[f] = flt(flt(m[f]) * (1 - share), 6)
		new.update(
			name=frappe.generate_hash(length=10),
			idx=last + i,
			custom_number_of_boxes=n - keep,
			custom_opl=None,
			custom_fully_allocated=0,
			delivered_qty=0,
			picked_qty=0,
			creation=frappe.utils.now(),
			modified=frappe.utils.now(),
		)
		new[field] = group
		if m.name == sales_order_item and not plain:
			new.update(
				item_code=variety,
				item_name=item.item_name,
				description=item.description or item.item_name,
			)
		keep_cols = {k: v for k, v in new.items() if k in cols}
		frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- the columns are the table's own, values are bound
			"INSERT INTO `tabSales Order Item` ({0}) VALUES ({1})".format(  # nosemgrep
				", ".join(f"`{k}`" for k in keep_cols), ", ".join(["%s"] * len(keep_cols))
			),
			list(keep_cols.values()),
		)
		sets = {f: flt(flt(m[f]) * share, 6) for f in SPLIT_SCALED if f in cols and m.get(f) is not None}
		sets["custom_number_of_boxes"] = keep
		frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- the columns are the table's own, values are bound
			"UPDATE `tabSales Order Item` SET {0}, modified = NOW() WHERE name = %(name)s".format(  # nosemgrep
				", ".join(f"`{k}` = %({k})s" for k in sets)
			),
			{**sets, "name": m.name},
		)
		made.append(
			{
				"variety": new["item_code"],
				"stems": flt(new.get("stock_qty")),
				"sales_order_item": new["name"],
				"from": m.name,
			}
		)
	frappe.db.sql("UPDATE `tabSales Order` SET modified = NOW() WHERE name = %s", so)
	# the plan follows the lines: each part keeps its share of what was confirmed
	allocation_plan.replan_split(
		[(m.name, [p["sales_order_item"] for p in made if p["from"] == m.name]) for m in members]
	)
	_split_commit()
	frappe.log_error(
		title="Variety split",
		message="{0} {1}: mix {2} keeps {3} of {4} boxes; boxes after take {5} for {6} as mix {7}".format(
			so, sales_order_item, row[field], keep, boxes, variety, row.item_code, group
		),
	)
	from upande_packhouse.allocation_log import log

	log(
		"Variety added",
		"{0} {1}: mix {2} keeps {3} of {4} boxes; boxes after take {5} for {6} as mix {7}".format(
			so, sales_order_item, row[field], keep, boxes, variety, row.item_code, group
		),
		sales_order_item=sales_order_item,
	)

	return {"kept": flt(row.stock_qty) * keep / boxes, "boxes": keep, "parts": made}


#: Sales Order Item amounts that follow the stems when a line is split.
SPLIT_SCALED = (
	"qty",
	"stock_qty",
	"amount",
	"base_amount",
	"net_amount",
	"base_net_amount",
	"custom_ordered_quantity",
)


@frappe.whitelist(methods=["POST"])
@guard(roles=ALLOCATORS)
def split_substitute(sales_order_item: str, location: str, parts: str | list):
	"""Fill a short straight line with more than one variety of the same colour (or that its specification
	approves): `parts` [{variety, stems}] are the stems other varieties take, in whole boxes; the line keeps
	its own variety for the rest. Each part becomes a line of its own on the order, the same length, box,
	rate and specification, its boxes and amounts in proportion."""
	if isinstance(parts, str):
		parts = json.loads(parts or "[]")
	row = frappe.db.sql("SELECT * FROM `tabSales Order Item` WHERE name = %s", sales_order_item, as_dict=True)
	if not row:
		frappe.throw(_("Order line not found."))
	row = row[0]
	if cint(row.custom_mixed_box) or cint(row.custom_mixed_bunch):
		frappe.throw(_("A line in a mix is substituted whole, not split."))
	if frappe.db.get_value("Sales Order", row.parent, "docstatus") != 1:
		frappe.throw(_("The order is not submitted."))
	opts = {o["variety"] for o in get_shortage_substitutes(sales_order_item, location)["options"]}
	stems = flt(row.stock_qty)
	boxes = cint(row.custom_number_of_boxes) or 1
	per_box = stems / boxes
	per_bunch = flt(row.conversion_factor) or 1
	parts = [p for p in parts or [] if flt(p.get("stems")) > 0]
	if not parts:
		frappe.throw(_("Give stems to at least one other variety."))
	for p in parts:
		if p["variety"] not in opts:
			frappe.throw(_("{0} is not a substitute for {1} here.").format(p["variety"], row.item_code))
		n = flt(p["stems"]) / per_box
		if abs(n - round(n)) > 1e-6:
			frappe.throw(_("{0}: give whole boxes of {1} stems.").format(p["variety"], int(per_box)))
	moved = sum(flt(p["stems"]) for p in parts)
	keep = stems - moved
	held = flt(sa._cumulative_allocated_stems(sales_order_item)) + _pending_stems(sales_order_item)
	if keep < held - 1e-6:
		frappe.throw(
			_("{0} already has {1} stems allocated; it can keep no less than that.").format(
				row.item_code, int(held)
			)
		)
	if keep < 0:
		frappe.throw(_("More stems were given away than the line has."))
	cols = set(frappe.db.get_table_columns("Sales Order Item"))

	def scaled(base, share):
		out = dict(base)
		for f in SPLIT_SCALED:
			if f in out and out[f] is not None:
				out[f] = flt(base[f]) * share
		out["custom_number_of_boxes"] = round(boxes * share)
		return out

	last_idx = cint(
		frappe.db.sql("SELECT MAX(idx) FROM `tabSales Order Item` WHERE parent = %s", row.parent)[0][0]
	)
	made = []
	# nothing left for the line's own variety: the line itself becomes the first substitute
	first = None
	if keep <= 1e-6:
		first, parts = parts[0], parts[1:]
		keep = flt(first["stems"])
	for i, p in enumerate(parts, 1):
		item = frappe.db.get_value("Item", p["variety"], ["item_name", "description"], as_dict=True)
		new = scaled(row, flt(p["stems"]) / stems)
		new.update(
			name=frappe.generate_hash(length=10),
			idx=last_idx + i,
			item_code=p["variety"],
			item_name=item.item_name,
			description=item.description or item.item_name,
			custom_opl=None,
			custom_fully_allocated=0,
			delivered_qty=0,
			picked_qty=0,
			creation=frappe.utils.now(),
			modified=frappe.utils.now(),
		)
		keep_cols = {k: v for k, v in new.items() if k in cols}
		names = ", ".join(f"`{k}`" for k in keep_cols)
		frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- the columns are the table's own, values are bound
			f"INSERT INTO `tabSales Order Item` ({names}) VALUES ({', '.join(['%s'] * len(keep_cols))})",  # nosemgrep
			list(keep_cols.values()),
		)
		made.append({"variety": p["variety"], "stems": flt(p["stems"]), "sales_order_item": new["name"]})
	# the line keeps its own variety for the rest
	mine = scaled(row, keep / stems)
	sets = {f: mine[f] for f in (*SPLIT_SCALED, "custom_number_of_boxes") if f in cols}
	if first:
		item = frappe.db.get_value("Item", first["variety"], ["item_name", "description"], as_dict=True)
		sets.update(
			item_code=first["variety"],
			item_name=item.item_name,
			description=item.description or item.item_name,
		)
		made.insert(0, {"variety": first["variety"], "stems": keep, "sales_order_item": sales_order_item})
		keep = 0.0
	frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- the columns are the table's own, values are bound
		"UPDATE `tabSales Order Item` SET {0}, modified = NOW() WHERE name = %(name)s".format(  # nosemgrep
			", ".join(f"`{k}` = %({k})s" for k in sets)
		),
		{**sets, "name": sales_order_item},
	)
	frappe.db.sql("UPDATE `tabSales Order` SET modified = NOW() WHERE name = %s", row.parent)
	allocation_plan.replan_split(
		[
			(
				sales_order_item,
				[m["sales_order_item"] for m in made if m["sales_order_item"] != sales_order_item],
			)
		]
	)
	_split_commit()
	frappe.log_error(
		title="Variety split",
		message="{0} {1}: {2} keeps {3} stems; {4}".format(
			row.parent,
			sales_order_item,
			row.item_code,
			int(keep),
			", ".join("{0} {1}".format(m["variety"], int(m["stems"])) for m in made),
		),
	)
	from upande_packhouse.allocation_log import log

	log(
		"Variety added",
		"{0} {1}: {2} keeps {3} stems; {4}".format(
			row.parent,
			sales_order_item,
			row.item_code,
			int(keep),
			", ".join("{0} {1}".format(m["variety"], int(m["stems"])) for m in made),
		),
		sales_order_item=sales_order_item,
	)

	return {"kept": keep, "parts": made}
