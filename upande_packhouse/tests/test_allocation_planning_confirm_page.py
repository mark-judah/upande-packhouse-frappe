# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Confirming on Allocation Planning never reloads the board: the confirmed line leaves the page, the server works out
the new balances of that variety and they are put in place. Runs the page's own save() in node.

Run:  bench --site kaitet run-tests --module upande_packhouse.tests.test_allocation_planning_confirm_page
"""

import json
import os
import re
import shutil
import subprocess
import unittest

import frappe

HARNESS = """
const calls = [], drawn = [];
let seq = 1, answer, balances, saving = false, pressed = null, poolCache = {};
const API = "", S = { pick: { variety: "Lyrica", length: "72cm" }, mode: "unconfirmed", orderKind: "" };
const document = { contains: () => false }, n = String, PH = { toast() {}, $$: () => [] };
const plan = () => ({ week: "2026-W51" }), refresh = () => calls.push("refresh"), fillsOf = {};
const setTimeout = () => { throw new Error("a reload was put off for later"); };
const body = (l) => l, savingBar = () => () => {};
const draw = (k) => () => drawn.push(k);
const drawPool = draw("pool"), drawList = draw("list"), drawKpis = draw("kpis"), drawOrder = draw("order");
const pgCall = (m, a) => {
  if (m !== "get_balances") { calls.push(m); return answer(); }
  calls.push(m + " " + a.varieties);
  return balances();
};
const settle = () => new Promise((r) => setImmediate(r));
const newPool = () => ({ supply: { rolling: 900 }, pool: { variety: "Lyrica", length: "72cm", have: 1297 }, longer_lines: [],
  lines: [{ soi: "A", left: 200, held: 0, expected: 0 }, { soi: "B", left: 50, held: 0, expected: 0 }] });
const newBoard = () => ({ kpis: { planned: 100, stems_left: 250, lines_planned: 1 },
  pools: [{ variety: "Lyrica", length: "72cm", have: 1297, crop: "Roses", lines: 2, lines_planned: 0 },
    { variety: "Athena", length: "52cm", have: 40, lines: 1, lines_planned: 0 }],
  forecast: [{ variety: "Lyrica", length: "72cm", rolling: 1010, crop: "Roses" }, { variety: "Athena", length: "52cm", rolling: 40 }],
  mixes: [{ lines: [{ soi: "M" }] }], orders: [{ lines: [{ soi: "A", planned: 0 }, { soi: "B", planned: 0 }] }] });
let pool = newPool(), board = newBoard();
%s
(async () => {
  answer = () => Promise.resolve({ success: true, lines: [{ soi: "A", variety: "Lyrica", held: 0, expected: 200 }] });
  const left = (planned) => ({ pools: [{ variety: "Lyrica", length: "72cm", have: 1100, lines: 2, lines_planned: planned }],
    forecast: [{ variety: "Lyrica", length: "72cm", rolling: 810 }] });
  balances = () => Promise.resolve(left(1));
  let told = 0; onBalances = () => told++;
  await save([{ sales_order_item: "A", stems: 200 }]); await settle();
  const late = newBoard(); markBoard(late, made); markBoard(late, made);
  const latePool = newPool(); markPool(latePool, made); markPool(latePool, made);
  const ok = JSON.parse(JSON.stringify({ calls, drawn, pool, board, late, latePool, told }));
  // two confirmations at once: only the later answer is used, and it is asked for both varieties
  const replies = []; balances = () => new Promise((r) => replies.push(r));
  calls.length = 0;
  readBalances([{ variety: "Lyrica" }]); readBalances([{ variety: "Athena" }]);
  replies[0]({ pools: [], forecast: [] }); await settle();
  const first = board.forecast.length;
  replies[1]({ ...left(2) }); await settle();
  const twice = { calls: [...calls], first, pools: board.pools.map((p) => p.variety) };
  // the balances could not be read: the board is
  calls.length = 0; balances = () => Promise.reject(new Error("offline"));
  readBalances([{ variety: "Lyrica" }]); await settle();
  const offline = [...calls];
  calls.length = 0; answer = () => Promise.reject(new Error("refused"));
  const refused = await save([{ sales_order_item: "B", stems: 50 }]); await settle();
  console.log(JSON.stringify({ ...ok, twice, offline, refused, after: calls, b: pool.lines[1] }));
})();
"""


class TestConfirmReadsNothingAgain(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		if not shutil.which("node"):
			raise unittest.SkipTest("node is not installed")
		with open(
			os.path.join(frappe.get_app_path("upande_packhouse"), "www", "sales-allocation-planning-v2.html")
		) as f:
			page = f.read()
		code = re.search(
			r"\n  function save\(lines\) \{.*?(?=\n  // Read the board, and what is open)", page, re.S
		)
		run = subprocess.run(
			["node", "-e", HARNESS.replace("%s", code.group(0))], capture_output=True, text=True, timeout=30
		)
		if run.returncode:
			raise AssertionError(run.stderr)
		cls.got = json.loads(run.stdout)

	def test_the_confirmation_is_sent_and_only_its_variety_is_worked_out(self):
		self.assertEqual(self.got["calls"], ["confirm_lines", 'get_balances ["Lyrica"]'])

	def test_the_line_is_confirmed_and_the_new_balances_are_in_place(self):
		pool, board = self.got["pool"], self.got["board"]
		self.assertEqual((pool["lines"][0]["expected"], pool["lines"][0]["left"]), (200, 0))
		self.assertEqual(board["kpis"], {"planned": 300, "stems_left": 50, "lines_planned": 2})
		self.assertEqual([p["have"] for p in board["pools"]], [1100, 40])
		self.assertEqual(board["pools"][0]["crop"], "Roses")
		self.assertEqual(pool["pool"]["have"], 1100)
		forecast = {f["variety"]: (f["rolling"], f.get("crop")) for f in board["forecast"]}
		self.assertEqual(forecast, {"Lyrica": (810, "Roses"), "Athena": (40, None)})
		self.assertEqual(self.got["told"], 1)  # a confirm window left open follows

	def test_the_open_variety_is_not_drawn_again_for_the_balances(self):
		self.assertEqual(self.got["drawn"], ["pool", "kpis", "list", "list"])

	def test_an_answer_asked_for_before_the_confirmation_does_not_bring_the_line_back(self):
		self.assertEqual(self.got["late"]["kpis"], self.got["board"]["kpis"])
		self.assertEqual(self.got["late"]["orders"], self.got["board"]["orders"])
		self.assertEqual(self.got["latePool"]["lines"], self.got["pool"]["lines"])

	def test_quick_confirmations_use_the_last_answer_for_every_variety(self):
		twice = self.got["twice"]
		self.assertEqual(twice["calls"][1], 'get_balances ["Lyrica","Athena"]')
		self.assertEqual(twice["first"], 2)  # the overtaken answer changed nothing
		self.assertEqual(twice["pools"], ["Athena"])  # every Lyrica line is planned: it left the list

	def test_the_board_is_read_when_the_balances_cannot_be(self):
		self.assertEqual(self.got["offline"], ['get_balances ["Lyrica"]', "refresh"])

	def test_a_refused_confirmation_changes_nothing(self):
		self.assertIs(self.got["refused"], False)
		self.assertEqual(self.got["after"], ["confirm_lines"])
		self.assertEqual(self.got["b"]["left"], 50)


class TestBalancesAreTheBoards(unittest.TestCase):
	def test_the_balances_of_a_variety_are_what_the_board_shows(self):
		from upande_packhouse.api.v2 import allocation_playground as pg

		last = frappe.db.sql(
			"""SELECT c.delivery_date, p.farm, c.variety FROM `tabAllocation Confirmation` c
			   JOIN `tabAllocation Plan` p ON p.name = c.plan
			   WHERE c.status = 'Planned' ORDER BY c.delivery_date DESC LIMIT 1"""
		)
		if not last:
			self.skipTest("nothing confirmed on this site")
		day, farm, variety = last[0]
		frappe.set_user("Administrator")
		year, week, _wd = day.isocalendar()
		for when in ({"week": f"{year}-W{week:02d}"}, {"delivery_date": str(day)}):
			frappe.flags.allocation_planning_memo = {}
			board = pg.get_board(farm=farm, view="all", **when)
			frappe.flags.allocation_planning_memo = {}
			got = pg.get_balances(farm=farm, varieties=json.dumps([variety]), **when)
			for part in ("pools", "forecast"):
				mine = {(x["variety"], x["length"]): x for x in got[part]}
				self.assertEqual({v for v, _ln in mine} - {variety}, set())
				for x in board[part]:
					if x["variety"] != variety:
						continue
					row = mine[(x["variety"], x["length"])]
					self.assertEqual(
						{k: row.get(k) for k in x if k not in ("crop", "kinds")},
						{k: v for k, v in x.items() if k not in ("crop", "kinds")},
					)
