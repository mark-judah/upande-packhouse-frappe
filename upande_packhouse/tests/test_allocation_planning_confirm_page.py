# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Confirming on Allocation Planning reads nothing again: the stock balances stay until the planner refreshes, and the
confirmed line still leaves the page. Runs the page's own save() in node.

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
let answer, saving = false, pressed = null, poolCache = {};
const API = "", S = { pick: { variety: "Lyrica", length: "72cm" }, mode: "unconfirmed", orderKind: "" };
const document = { contains: () => false }, n = String, PH = { toast() {} };
const setTimeout = () => { throw new Error("a reload was put off for later"); };
const body = (l) => l, savingBar = () => () => {};
const draw = (k) => () => drawn.push(k);
const drawPool = draw("pool"), drawList = draw("list"), drawKpis = draw("kpis"), drawOrder = draw("order");
const pgCall = (m) => { calls.push(m); return answer(); };
const newPool = () => ({ supply: { rolling: 900 }, pool: { have: 1297 }, longer_lines: [],
  lines: [{ soi: "A", left: 200, held: 0, expected: 0 }, { soi: "B", left: 50, held: 0, expected: 0 }] });
const newBoard = () => ({ kpis: { planned: 100, stems_left: 250, lines_planned: 1 }, pools: [{ have: 1297 }],
  mixes: [{ lines: [{ soi: "M" }] }], orders: [{ lines: [{ soi: "A", planned: 0 }, { soi: "B", planned: 0 }] }] });
let pool = newPool(), board = newBoard();
%s
(async () => {
  answer = () => Promise.resolve({ success: true, lines: [{ soi: "A", held: 0, expected: 200 }] });
  await save([{ sales_order_item: "A", stems: 200 }]);
  const late = newBoard(); markBoard(late, made); markBoard(late, made);
  const latePool = newPool(); markPool(latePool, made); markPool(latePool, made);
  const ok = { calls: [...calls], drawn: [...drawn], pool, board, late, latePool };
  answer = () => Promise.reject(new Error("refused"));
  const refused = await save([{ sales_order_item: "B", stems: 50 }]);
  console.log(JSON.stringify({ ...ok, refused, after: calls, b: pool.lines[1] }));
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

	def test_only_the_confirmation_is_sent(self):
		self.assertEqual(self.got["calls"], ["confirm_lines"])

	def test_the_balances_stay_and_the_line_is_confirmed(self):
		pool, board = self.got["pool"], self.got["board"]
		self.assertEqual(
			(pool["supply"]["rolling"], pool["pool"]["have"], board["pools"][0]["have"]), (900, 1297, 1297)
		)
		self.assertEqual((pool["lines"][0]["expected"], pool["lines"][0]["left"]), (200, 0))
		self.assertEqual(board["kpis"], {"planned": 300, "stems_left": 50, "lines_planned": 2})
		self.assertEqual(self.got["drawn"], ["pool", "kpis", "list"])

	def test_an_answer_asked_for_before_the_confirmation_does_not_bring_the_line_back(self):
		self.assertEqual(self.got["late"], self.got["board"])
		self.assertEqual(self.got["latePool"], self.got["pool"])

	def test_a_refused_confirmation_changes_nothing(self):
		self.assertIs(self.got["refused"], False)
		self.assertEqual(self.got["after"], ["confirm_lines", "confirm_lines"])
		self.assertEqual(self.got["b"]["left"], 50)
