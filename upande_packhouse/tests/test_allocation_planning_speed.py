# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Allocation Planning stays quick: past harvests are kept per day, what is received and harvested is read again in
the background, saving never uses an old answer, and opening the board writes nothing.

Run:  bench --site kaitet run-tests --module upande_packhouse.tests.test_allocation_planning_speed
"""

import time
import unittest
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, getdate, today

from upande_packhouse import allocation_plan as plans
from upande_packhouse.api.v2 import allocation_playground as pg
from upande_packhouse.api.v2.core import received


class _Cache:
	"""The cache of one test, in memory."""

	def __init__(self):
		self.kept, self.ttl = {}, {}

	def get_value(self, key, *a, **k):
		return self.kept.get(key)

	def set_value(self, key, val, expires_in_sec=None, **k):
		self.kept[key], self.ttl[key] = val, expires_in_sec

	def delete_value(self, key, *a, **k):
		self.kept.pop(key, None)


class TestKeptAnswers(unittest.TestCase):
	def setUp(self):
		self.cache, self.reads, self.jobs = _Cache(), [], []
		for p in (
			patch.object(frappe, "cache", self.cache),
			patch.object(frappe, "enqueue", lambda *a, **k: self.jobs.append(k)),
		):
			p.start()
			self.addCleanup(p.stop)

	def read(self):
		self.reads.append(1)
		return len(self.reads)

	def age(self, seconds):
		self.cache.kept["k:at"]["at"] = time.time() - seconds

	def ask(self, **kw):
		return received._cached("k", self.read, again={"farms": None}, **kw)

	def test_a_fresh_answer_is_shared(self):
		self.assertEqual([self.ask(), self.ask()], [1, 1])
		self.assertEqual(self.jobs, [])

	def test_an_older_answer_shows_at_once_and_is_read_again_behind(self):
		self.ask()
		self.age(received.CACHE_SECONDS + 5)
		self.assertEqual(self.ask(), 1)
		self.assertEqual(len(self.jobs), 1)
		self.assertTrue(self.jobs[0]["deduplicate"])

	def test_saving_never_uses_an_older_answer(self):
		self.ask()
		self.age(received.CACHE_SECONDS + 5)
		self.assertEqual(self.ask(fresh=True), 2)
		self.assertEqual(self.jobs, [])

	def test_an_empty_answer_is_kept_too(self):
		first = received._cached("none", lambda: self.reads.append(1) or [])
		self.assertEqual((first, received._cached("none", self.read)), ([], []))


class TestPastHarvests(unittest.TestCase):
	def setUp(self):
		self.cache = _Cache()
		p = patch.object(frappe, "cache", self.cache)
		p.start()
		self.addCleanup(p.stop)
		frappe.flags.allocation_planning_memo = {}

	def _entry(self):
		# a site with this app alone has neither (the farm field comes with upande_core)
		if not frappe.db.has_column("Stock Entry", "custom_farm") or not frappe.db.has_index(
			"tabStock Entry", "stock_entry_type_docstatus_posting_date_index"
		):
			self.skipTest("Stock Entry farm field or index missing on this site")
		row = frappe.db.sql(
			"""SELECT posting_date, IFNULL(custom_farm, farm) FROM `tabStock Entry`
			   WHERE stock_entry_type = 'Harvesting' AND docstatus = 1 ORDER BY posting_date DESC LIMIT 1"""
		)
		if not row:
			self.skipTest("no harvest on this site")
		return getdate(row[0][0]), row[0][1]

	def test_the_rolling_forecast_is_the_same_as_read_straight_from_the_harvests(self):
		last, farm = self._entry()
		cut = last + timedelta(weeks=1)
		day = str(cut + timedelta(days=plans.HARVEST_LEAD_DAYS))
		days = [cut - timedelta(weeks=w) for w in range(1, 5)]
		want = {
			(v, ln): flt(t) / 4
			for v, ln, t in frappe.db.sql(
				"""SELECT sed.item_code, COALESCE(NULLIF(sed.custom_stem_length, ''), se.custom_stem_length, '') AS len,
				          SUM(sed.transfer_qty)
				   FROM `tabStock Entry` se INNER JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
				   WHERE se.stock_entry_type = 'Harvesting' AND se.docstatus = 1 AND se.posting_date IN %s
				     AND IFNULL(se.custom_farm, se.farm) = %s
				   GROUP BY sed.item_code, len""",
				(tuple(days), farm),
			)
		}
		with patch.object(pg, "_stock_farms", lambda f: [farm]):
			got = pg._rolling_by_pool(day, farm, None)
		self.assertTrue(want)
		self.assertEqual(set(got), set(want))
		for k in want:
			self.assertAlmostEqual(got[k], want[k], places=3)

	def test_a_kept_day_is_not_read_again_until_its_harvest_changes(self):
		last, _farm = self._entry()
		first = received.past_harvests([last])
		with patch.object(frappe.db, "sql", side_effect=AssertionError("read again")):
			self.assertEqual(received.past_harvests([last]), first)
		other = frappe._dict(stock_entry_type="Receiving", posting_date=last)
		received.forget_harvest(other)
		self.assertIn(received._past_key(last), self.cache.kept)
		received.forget_harvest(frappe._dict(stock_entry_type="Harvesting", posting_date=last))
		self.assertNotIn(received._past_key(last), self.cache.kept)

	def test_today_is_kept_for_minutes_and_a_past_day_for_a_day(self):
		old = add_days(today(), -20)
		with patch.object(frappe.db, "sql", lambda *a, **k: []):  # how long a day is kept, not what it holds
			received.past_harvests([today(), old])
		self.assertEqual(self.cache.ttl[received._past_key(today())], received.RECENT_HARVEST_SECONDS)
		self.assertEqual(self.cache.ttl[received._past_key(old)], received.PAST_HARVEST_SECONDS)


class TestHarvestedDay(unittest.TestCase):
	def test_the_day_is_the_same_as_asking_bucket_by_bucket(self):
		last = frappe.db.sql(
			"""SELECT MAX(posting_date) FROM `tabStock Entry`
			   WHERE stock_entry_type = 'Harvesting' AND docstatus = 1"""
		)[0][0]
		if not last:
			self.skipTest("no harvest on this site")
		for back in (0, 1, 4):
			day = add_days(last, -back)
			entries = frappe.db.sql(
				"""SELECT se.farm, se.custom_bucket_id AS bucket, sed.item_code AS variety, sed.transfer_qty AS stems,
				          COALESCE(NULLIF(sed.custom_stem_length, ''), se.custom_stem_length, '') AS length
				   FROM `tabStock Entry` se INNER JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
				   WHERE se.stock_entry_type = 'Harvesting' AND se.docstatus = 1 AND se.posting_date = %s
				     AND IFNULL(se.farm, '') != ''""",
				day,
				as_dict=True,
			)
			if not entries:
				continue
			since = {
				b.lower()
				for (b,) in frappe.db.sql(
					"""SELECT custom_bucket_id FROM `tabStock Entry` WHERE stock_entry_type IN %s
					   AND docstatus = 1 AND posting_date >= %s AND IFNULL(custom_bucket_id, '') != ''""",
					(received.RECEIPT_TYPES, day),
				)
			}
			want = {}
			for e in entries:
				w = want.setdefault((e.variety, e.length), {"harvested": 0.0, "not_received": 0.0})
				w["harvested"] += flt(e.stems)
				if e.bucket and e.bucket.lower() not in since:
					w["not_received"] += flt(e.stems)
			got = received._harvested_day(day, tuple({e.farm for e in entries}))
			self.assertEqual(set(got), set(want))
			for k, w in want.items():
				self.assertAlmostEqual(got[k]["harvested"], w["harvested"], places=3)
				self.assertAlmostEqual(got[k]["not_received"], w["not_received"], places=3)

	def test_the_day_is_read_again_after_seconds_and_never_shown_older(self):
		cache, reads = _Cache(), []
		with (
			patch.object(frappe, "cache", cache),
			patch.object(frappe, "enqueue", side_effect=AssertionError("left to the background")),
			patch.object(received, "_harvested_day", lambda d, f: reads.append(d) or {}),
		):
			received.harvested_day("2026-12-16", ["Kapkolia"], {"Lyrica"})
			received.harvested_day("2026-12-16", ["Kapkolia"], {"Athena"})
			self.assertEqual(len(reads), 1)
			for kept in cache.kept.values():
				kept["at"] -= received.HARVEST_SECONDS + 1
			received.harvested_day("2026-12-16", ["Kapkolia"], {"Lyrica"})
		self.assertEqual(len(reads), 2)


class TestHarvestRoom(unittest.TestCase):
	def test_a_confirmation_counts_only_on_harvest_no_other_line_has_taken(self):
		def harvested(day, farms, varieties):
			return {("Lyrica", "72cm"): {"harvested": 90.0, "not_received": 60.0}}

		used = [frappe._dict(from_harvest=20, variety="Lyrica", length="72cm", sales_order_item="other")]
		with (
			patch.object(received, "harvested_day", harvested),
			patch.object(pg, "_growing_farms", lambda f: [f]),
			patch.object(plans, "live_confirmations", lambda **k: used),
		):
			room = pg._harvest_room("2026-12-18", "Kapkolia", "AP-1", "Lyrica", "72cm", "mine")
			with patch.object(pg, "_order_kind", lambda: "qualityb"):
				quality_b = pg._harvest_room("2026-12-18", "Kapkolia", "AP-1", "Lyrica", "72cm", "mine")
		self.assertEqual((room, quality_b), (40.0, 0.0))


class TestBoardConvertsBehind(unittest.TestCase):
	def test_the_board_asks_once_a_minute_and_writes_nothing(self):
		jobs = []
		with (
			patch.object(frappe, "cache", _Cache()),
			patch.object(frappe, "enqueue", lambda method, **k: jobs.append((method, k))),
			patch.object(pg, "_plan_name", lambda d, f: "AP-" + d),
			patch.object(frappe.db, "exists", lambda *a, **k: "AL-1"),
			patch.object(plans, "convert_virtual", side_effect=AssertionError("converted in the page")),
		):
			pg._convert_behind(["2026-12-18", "2026-12-19"], "Kapkolia")
			pg._convert_behind(["2026-12-18", "2026-12-19"], "Kapkolia")
		self.assertEqual(len(jobs), 1)
		self.assertEqual(jobs[0][1]["days"], ["2026-12-18", "2026-12-19"])

	def test_the_job_saves_each_day_on_its_own(self):
		done, commits = [], []
		with (
			patch.object(plans, "convert_virtual", lambda d, f, s: done.append(d) or 0),
			patch.object(frappe.db, "commit", lambda *a, **k: commits.append(len(done))),
		):
			pg.convert_days(["2026-12-18", "2026-12-19"], "Kapkolia")
		self.assertEqual((done, commits), (["2026-12-18", "2026-12-19"], [1, 2]))
