# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""A sea freight order on Allocation Planning shows the greenhouses of the varieties in its mixes, and confirms the
mix with the stems of each greenhouse. Runs the page's own drawOrder() in a headless Chrome.

Run:  bench --site kaitet run-tests --module upande_packhouse.tests.test_sea_freight_mix_greenhouses
"""

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

import frappe

HARNESS = """<!DOCTYPE html><div id="pg-detail"></div><pre id="out"></pre><script>
const $ = (id) => document.getElementById(id), n = String, toasts = [], sent = [];
const PH = { esc: (v) => String(v == null ? "" : v), set: (el, h) => { el.innerHTML = h; }, toast: (m) => toasts.push(m),
  $$: (q, el) => [...(el || document).querySelectorAll(q)], fmt: { date: String, plural: (k, w) => k + " " + w } };
const line = (soi, variety, per_box, extra) => ({ soi, variety, length: "42cm", ordered: per_box * 63, left: per_box * 63, allocated: 0,
  per_box, boxes: 63, mixed: true, group: "G", group_name: "Mix", team: "", ...extra });
const S = { orderKind: "seafreight", farm: "Kapkolia", pick: { order: "SO" }, teams: ["Team A"], sfOpts: {
  A: { greenhouses: [{ name: "A1", label: "Torongo GH 01", farm: "Torongo", forecast: 300 }, { name: "A2", label: "Kapkolia GH 08", farm: "Kapkolia", forecast: 100 },
    { name: "A3", label: "Chepsito GH 01", farm: "Chepsito", forecast: 400 }] },
  P: { greenhouses: [{ name: "P1", label: "Simotwo GH 05", farm: "Simotwo", forecast: 0 }] }, N: { greenhouses: [] } } };
const board = { all_teams: [{ team: "Team A", sales_farm: "Kapkolia" }, { team: "Chepsito", sales_farm: "Chepsito" }],
  location_farms: { Kapkolia: ["Kapkolia", "Torongo", "Simotwo"], Chepsito: ["Chepsito"] },
  orders: [{ sales_order: "SO", lines: [line("A", "Athena", 120), line("P", "Pink Ice", 20)] }] };
let pool, pseq = 0;
const openLine = () => true, kindOk = openLine, cropOk = openLine, fcFor = () => ({ rolling: 0, production: 0 });
const fcTd = () => "<td></td>", stockCell = fcTd, loadStockCells = () => {}, subAdd = () => {}, load = () => {};
const save = (x) => sent.push(x);
%s
const out = {}, row = (soi) => document.querySelector('[data-mixline="' + soi + '"]');
const stems = (soi) => Object.fromEntries(PH.$$(".pg-o-gh", row(soi)).map((i) => [i.dataset.gh, +i.value]));
const put = (el, v, ev) => { el.value = v; el.dispatchEvent(new Event(ev)); };
const press = (q) => { sent.length = toasts.length = 0; document.querySelector(q).click(); return JSON.parse(JSON.stringify({ sent, toasts })); };
const team = (t) => put(document.querySelector(".pg-mixhead .pg-o-team"), t, "change");
try {
  drawOrder();
  out.names = PH.$$(".pg-ghname", row("A")).map((x) => x.textContent).filter(Boolean);
  out.cells = [document.querySelectorAll("thead th").length, row("A").cells.length];
  out.all = stems("A"); out.noTeam = press("[data-o-group]");
  team("Team A"); out.teamA = stems("A"); out.confirmed = press("[data-o-group]"); out.order = press("#pg-o-all");
  put(document.querySelector('[data-gh="A2"]'), 60, "input"); out.typed = stems("A");
  put(document.querySelector(".pg-o-boxes"), 10, "change"); out.ten = [stems("A"), stems("P")];
  put(document.querySelector('[data-gh="P1"]'), 50, "input"); out.less = press("[data-o-group]");
  team("Chepsito"); out.elsewhere = press("[data-o-group]");
  board.orders[0].lines.push(line("N", "Nobody", 20, { mixed: false }));
  drawOrder(); PH.$$(".pg-o-team").forEach((x) => put(x, "Team A", "change")); out.nobody = press("#pg-o-all");
  board.orders[0].lines.pop(); S.orderKind = "";
  drawOrder(); team("Team A");
  out.exp = { ...press("[data-o-group]"), inputs: document.querySelectorAll(".pg-o-gh").length, cells: row("A").cells.length };
} catch (e) { out.error = String(e.stack); }
$("out").textContent = JSON.stringify(out);
</script>"""


class TestSeaFreightMixGreenhouses(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		chrome = next(
			filter(None, map(shutil.which, ("google-chrome", "chromium", "chromium-browser"))), None
		)
		if not chrome:
			raise unittest.SkipTest("Chrome is not installed")
		with open(
			os.path.join(frappe.get_app_path("upande_packhouse"), "www", "sales-allocation-planning-v2.html")
		) as f:
			page = f.read()
		code = "\n".join(
			re.search(pattern, page, re.S).group(0)
			for pattern in (
				r"\n  const sfSplit = .*?(?=\n  const sfGhOf)",
				r"\n  const teamFarms = .*?(?=\n  // One order: its straight lines)",
				r"\n  let fillsOf = .*?(?=\n  // One mix, confirmed as one)",
			)
		)
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, "page.html")
			with open(path, "w") as f:
				f.write(HARNESS.replace("%s", code))
			run = subprocess.run(
				[
					chrome,
					"--headless=new",
					"--no-sandbox",
					"--disable-gpu",
					"--user-data-dir=" + os.path.join(folder, "profile"),
					"--dump-dom",
					"file://" + path,
				],
				capture_output=True,
				text=True,
				timeout=60,
			)
		found = re.search(r'<pre id="out">(.+?)</pre>', run.stdout, re.S)
		if not found:
			raise AssertionError(run.stderr[-2000:])
		cls.got = json.loads(html.unescape(found.group(1)))
		if cls.got.get("error"):
			raise AssertionError(cls.got["error"])

	def test_each_variety_of_the_mix_shows_its_greenhouses(self):
		self.assertEqual(self.got["names"], ["Torongo GH 01", "Kapkolia GH 08", "Chepsito GH 01"])
		self.assertEqual(self.got["cells"], [8, 8])
		self.assertEqual(sum(self.got["all"].values()), 7560)

	def test_the_stems_are_split_where_the_team_packs(self):
		self.assertEqual(self.got["teamA"], {"A1": 5670, "A2": 1890, "A3": 0})

	def test_the_mix_and_the_order_are_confirmed_with_every_greenhouse(self):
		for press in ("confirmed", "order"):
			athena, pink = self.got[press]["sent"][0]
			self.assertEqual((athena["stems"], pink["stems"]), (7560, 1260))
			self.assertEqual(
				athena["greenhouses"],
				[{"greenhouse": "A1", "stems": 5670}, {"greenhouse": "A2", "stems": 1890}],
			)
			self.assertEqual(pink["greenhouses"], [{"greenhouse": "P1", "stems": 1260}])

	def test_a_greenhouse_typed_in_keeps_its_stems(self):
		self.assertEqual(self.got["typed"], {"A1": 7500, "A2": 60, "A3": 0})

	def test_fewer_boxes_split_the_stems_again(self):
		self.assertEqual(self.got["ten"], [{"A1": 900, "A2": 300, "A3": 0}, {"P1": 200}])

	def test_a_mix_short_of_a_greenhouse_is_not_confirmed(self):
		said = {
			"noTeam": "Choose a team for every line first.",
			"less": "Pink Ice: the greenhouses add up to 50 of 200 stems.",
			"elsewhere": "No greenhouse grows Pink Ice where team Chepsito packs. Choose another team.",
			"nobody": "No greenhouse grows Nobody, so it cannot be confirmed.",
		}
		for case, toast in said.items():
			self.assertEqual(self.got[case], {"sent": [], "toasts": [toast]}, case)

	def test_an_export_mix_is_as_before(self):
		exp = self.got["exp"]
		self.assertEqual((exp["inputs"], exp["cells"]), (0, 8))
		self.assertEqual([x["stems"] for x in exp["sent"][0]], [7560, 1260])
		self.assertNotIn("greenhouses", exp["sent"][0][0])
