import importlib.util
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import quality_b as qb

# Quality B orders (order type Shopping Cart): a local sale of Grade B flowers. They get their own delivery point,
# need none of the export fields, are sold in the stems ordered, and their pick lists are shared out
# among the Quality B teams. The database is mocked.


def _line(item, qty, uom=None, stock_uom="Stems", factor=1, stock_qty=None, rate=None):
	line = frappe._dict(
		item_code=item,
		qty=qty,
		rate=rate,
		price_list_rate=rate,
		uom=uom,
		stock_uom=stock_uom,
		conversion_factor=factor,
		stock_qty=stock_qty,
		custom_mixed_box=0,
		custom_packrate=None,
		custom_number_of_boxes=None,
	)
	return line


def _order(lines, order_type="Shopping Cart", **kw):
	doc = MagicMock()
	data = {
		"order_type": order_type,
		"customer": "Webstore Test Buyer",
		"customer_name": "Webstore Test Buyer",
		"business_unit": None,
		"custom_business_unit": None,
		"custom_delivery_point": None,
		"custom_order_name": None,
		**kw,
	}
	doc.get = lambda k, d=None: data.get(k, d)
	doc.set = lambda k, v: data.__setitem__(k, v)
	doc.items = lines
	doc.customer = data["customer"]
	doc.customer_name = data["customer_name"]
	doc.meta.has_field = lambda f: True
	doc.data = data

	def setattr_(name, value):
		data[name] = value

	type(doc).custom_delivery_point = property(
		lambda s: data["custom_delivery_point"], lambda s, v: setattr_("custom_delivery_point", v)
	)
	type(doc).custom_order_name = property(
		lambda s: data["custom_order_name"], lambda s, v: setattr_("custom_order_name", v)
	)
	return doc


class UnitTestQualityBOrders(UnitTestCase):
	def _validate(self, doc):
		with (
			patch.object(qb.frappe.db, "exists", return_value=True),
			patch.object(qb.frappe.db, "get_value", return_value=None),
			patch.object(qb, "_bunch_uom", return_value=("Bunch (10)", 10.0)),
			patch.object(
				qb.frappe, "get_cached_doc", return_value=frappe._dict(quality_b_sales_farm="Kapkolia")
			),
			patch.object(qb.frappe, "get_meta", return_value=MagicMock()),
			patch.object(qb, "price_list", return_value=None),
		):
			qb.before_validate(doc)

	def test_a_quality_b_order_gets_its_delivery_point_name_and_business_unit(self):
		doc = _order([_line("Moonwalk", 30)])
		self._validate(doc)
		self.assertEqual(doc.data["custom_delivery_point"], qb.DELIVERY_POINT)
		self.assertEqual(doc.data["custom_order_name"], "QB Webstore Test Buyer")
		self.assertEqual(doc.data["business_unit"], "Roses")

	def test_an_export_order_is_left_alone(self):
		doc = _order([_line("Moonwalk", 30, uom="Bunch (10)", factor=10)], order_type="Sales")
		self._validate(doc)
		self.assertIsNone(doc.data["custom_delivery_point"])
		self.assertEqual(doc.items[0].uom, "Bunch (10)")

	def test_lines_keep_the_stems_ordered_and_are_packed_whole(self):
		webstore = _line(
			"Moonwalk", 30, rate=0.15
		)  # made by the webstore: no unit yet, the quantity is stems
		bunched = _line("Fuchsiana", 2, uom="Bunch (10)", factor=10, stock_qty=20)  # changed on the desk
		odd = _line("Aqua", 25)  # not a whole bunch: kept at 25
		doc = _order([webstore, bunched, odd])
		self._validate(doc)
		self.assertEqual(
			(webstore.uom, webstore.qty, webstore.conversion_factor, webstore.stock_qty),
			("Stems", 30, 1, 30),
		)
		# every stem at the Quality B price (2 KES)
		self.assertAlmostEqual(webstore.rate, 2)
		self.assertAlmostEqual(bunched.rate, 2)
		self.assertEqual((bunched.uom, bunched.qty, bunched.conversion_factor), ("Stems", 20, 1))
		self.assertEqual((odd.qty, odd.stock_qty, odd.custom_ordered_quantity), (25, 25, 25))
		self.assertEqual((webstore.custom_packrate, webstore.custom_number_of_boxes), ("30", 1))
		self.assertEqual((odd.custom_packrate, bunched.custom_packrate), ("25", "20"))

	def test_a_line_takes_the_bunch_its_item_is_sold_in(self):
		# SAL-ORD-2026-05401: Yelloween sells in Bunch (10) but its Item lists Bunch (7) first
		rows = [
			SimpleNamespace(uom="Bunch (7)", conversion_factor=7),
			SimpleNamespace(uom="Stems", conversion_factor=1),
		]
		with (
			patch.object(qb.frappe, "get_all", return_value=rows),
			patch.object(qb.frappe.db, "get_value", return_value="Bunch (10)"),
		):
			self.assertEqual(qb._bunch_uom("Yelloween", "Stems"), ("Bunch (10)", 10))
		# no bunch to sell in: the item's own bunch
		with (
			patch.object(qb.frappe, "get_all", return_value=rows),
			patch.object(qb.frappe.db, "get_value", return_value="Stems"),
		):
			self.assertEqual(qb._bunch_uom("Yelloween", "Stems"), ("Bunch (7)", 7.0))

	def test_the_team_with_the_fewest_quality_b_stems_gets_the_order(self):
		ps = SimpleNamespace(
			get=lambda k, d=None: [SimpleNamespace(team="Team A"), SimpleNamespace(team="Team B")]
		)
		with (
			patch.object(qb.frappe, "get_cached_doc", return_value=ps),
			patch(
				"upande_packhouse.api.v2.allocation_teams.team_sales_farms",
				return_value={"Team A": "Kapkolia", "Team B": "Kapkolia", "Bravo": "Karen"},
			),
			patch.object(qb.frappe.db, "sql", return_value=[("Team A", 2000.0), ("Team B", 65.0)]),
		):
			self.assertEqual(qb.pick_team("Kapkolia", "2026-11-29"), "Team B")
			self.assertIsNone(qb.pick_team("Chepsito", "2026-11-29"))

	def test_shopping_cart_orders_are_never_on_sales_allocation(self):
		from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

		seen = []
		# the column checks read the real tables before every query is captured: cached, they need no query
		for dt in ("Sales Order", "Sales Order Item"):
			sa.frappe.db.get_table_columns(dt)

		def capture(sql, params=None, *args, **kwargs):
			seen.append(sql)
			return []

		with (
			patch.object(
				sa, "_planning_switches", return_value={"sequence": False, "team": False, "unplanned": set()}
			),
			patch.object(sa.frappe.db, "sql", side_effect=capture),
		):
			sa.get_pending_sales_orders(delivery_start="2026-11-29", delivery_end="2026-11-29")
		self.assertTrue(any("IFNULL(so.order_type, '') != 'Shopping Cart'" in q for q in seen))


class UnitTestQualityBIssuing(UnitTestCase):
	"""A scanned bucket not on the pick list: only a Quality B pick list with the setting on may take it."""

	def _take(self, quality_b, setting):
		opl = MagicMock()
		opl.get = lambda k, d=None: {"quality_b": quality_b}.get(k, d)
		ps = SimpleNamespace(get=lambda k, d=None: {"quality_b_issue_any_bucket": setting}.get(k, d))
		with (
			patch.object(qb.frappe.db, "exists", return_value=True),
			patch.object(qb.frappe, "get_doc", return_value=opl),
			patch.object(qb.frappe, "get_cached_doc", return_value=ps),
		):
			qb.take_scanned_bucket("OPL-1", "B9")

	def test_an_export_pick_list_refuses_a_bucket_not_on_it(self):
		with self.assertRaises(frappe.ValidationError) as e:
			self._take(quality_b=0, setting=1)
		self.assertIn("isn't allocated to OPL-1", str(e.exception))

	def test_quality_b_refuses_it_while_the_setting_is_off(self):
		with self.assertRaises(frappe.ValidationError):
			self._take(quality_b=1, setting=0)


class UnitTestQualityBSkipsHeldStems(UnitTestCase):
	"""Stems another order holds while its allocation waits release are not free for a Quality B order: the
	release refuses them, and that undid the whole submit (SAL-ORD-2026-06394, bucket SHQX7O)."""

	def test_stems_held_waiting_release_are_left(self):
		from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

		line = _line("Aqua", 200, stock_qty=200)
		line.name = "soi-1"
		doc = SimpleNamespace(
			name="SO-QB", items=[line], delivery_date="2026-12-12", add_comment=lambda *a: None
		)
		bucket = {
			"bucket_id": "B1",
			"farm": "Kapkolia",
			"stem_length": "52cm",
			"free": 200.0,
			"warehouse": None,
			"moved_on": None,
		}
		made = {}
		with (
			patch.object(qb, "_sales_farm", return_value="Kapkolia"),
			patch.object(
				sa, "_get_production_config", return_value={"farms_by_location": {"Kapkolia": ["Kapkolia"]}}
			),
			patch.object(qb, "pick_team", return_value="Jamafa"),
			patch.object(qb, "aged_stock", return_value=[]),
			patch.object(qb, "quality_b_buckets", return_value=[bucket]),
			patch.object(sa, "remote_bucket_owners", return_value={}),
			patch.object(
				sa,
				"pending_holds",
				return_value={("B1", "Aqua", "52cm"): [("SO-OTHER", 120.0), ("SO-QB", 30.0)]},
			),
			patch("upande_packhouse.allocation_plan.team_for_line", return_value=None),
			patch.object(
				sa,
				"_allocate_stock_with_buckets_impl",
				side_effect=lambda so, al, *a: made.setdefault("al", al),
			),
			patch.object(qb.frappe, "get_all", return_value=[]),
			patch.object(qb, "submit_pick_lists"),
			patch("upande_packhouse.allocation_log.log"),
		):
			qb.make_pick_lists(doc)
		self.assertEqual([a["qty"] for a in made["al"]], [80.0])


class TestWebstoreShelfStock(UnitTestCase):
	"""The webstore sells Quality B from the shelves -- Grade B buckets and aged ones at the Quality B farms, less
	what Pending Allocations hold -- never from the Grade B warehouses' balance."""

	def setUp(self):
		if "upande_quality" not in frappe.get_installed_apps():
			self.skipTest("needs upande_quality (Production Settings, Grade B, receiving points)")
		super().setUp()

	def test_only_free_shelf_stems_are_sold(self):
		from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

		grade_b = [
			{"bucket_id": "GB1", "variety": "Aqua", "stem_length": "52cm", "free": 80.0},
			{"bucket_id": "GB2", "variety": "Wham", "stem_length": "60cm", "free": 50.0},
		]
		aged = [
			frappe._dict(
				bucket_id="OLD", variety="Aqua", stem_length="52cm", shelf_farm="Kapkolia", qb_free=40
			),
			# the same bucket as a Grade B one: counted once
			frappe._dict(
				bucket_id="gb1", variety="Aqua", stem_length="52cm", shelf_farm="Kapkolia", qb_free=80
			),
			# on a shelf of a farm that packs no Quality B
			frappe._dict(
				bucket_id="KAREN", variety="Aqua", stem_length="52cm", shelf_farm="Karen", qb_free=500
			),
		]
		with self._ages({"GB1": 7, "GB2": 6, "OLD": 6, "KAREN": 6}):
			with (
				patch.object(qb, "quality_b_stock_farms", return_value=["Kapkolia"]),
				patch.object(qb, "_grade_b_free", return_value=grade_b),
				patch.object(qb, "aged_stock", return_value=aged),
				patch.object(sa, "pending_holds", return_value={("GB2", "Wham", "60cm"): [("SO-1", 50.0)]}),
			):
				# discard age 6 + Grade B Discard Age 2: GB1 (7 days old) has 1 day left, OLD (6) has 2
				self.assertEqual(qb._read_shelf_stock(), {"Aqua": [[1, 80.0], [2, 40.0]]})

	def test_stock_past_its_shelf_days_is_not_sold(self):
		from upande_packhouse.upande_packhouse.page.sales_allocation_v2 import sales_allocation_v2 as sa

		aged = [
			frappe._dict(
				bucket_id="FRESH", variety="Aqua", stem_length="52cm", shelf_farm="Kapkolia", qb_free=40
			),
			frappe._dict(
				bucket_id="STALE", variety="Aqua", stem_length="60cm", shelf_farm="Kapkolia", qb_free=70
			),
		]
		with self._ages({"FRESH": 6, "STALE": 9}):
			with (
				patch.object(qb, "quality_b_stock_farms", return_value=["Kapkolia"]),
				patch.object(qb, "_grade_b_free", return_value=[]),
				patch.object(qb, "aged_stock", return_value=aged),
				patch.object(sa, "pending_holds", return_value={}),
			):
				self.assertEqual(qb._read_shelf_stock(), {"Aqua": [[2, 40.0]]})

	def test_delivery_date_takes_only_what_is_still_fresh(self):
		frappe.local.quality_b_shelf_stock = {"Aqua": [[0, 10.0], [1, 20.0], [2, 40.0]], "Wham": [[0, 5.0]]}
		try:
			today = frappe.utils.nowdate()
			self.assertEqual(qb.shelf_stock(), {"Aqua": 70.0, "Wham": 5.0})
			self.assertEqual(qb.shelf_stock(frappe.utils.add_days(today, 1)), {"Aqua": 60.0})
			self.assertEqual(qb.shelf_stock(frappe.utils.add_days(today, 2)), {"Aqua": 40.0})
			self.assertEqual(qb.shelf_stock(frappe.utils.add_days(today, 3)), {})
			self.assertEqual(qb.last_fresh_date(), frappe.utils.add_days(today, 2))
			with self.assertRaises(frappe.ValidationError):
				qb.assert_fresh_for([{"item_code": "Aqua", "qty": 50}], frappe.utils.add_days(today, 2))
			qb.assert_fresh_for([{"item_code": "Aqua", "qty": 40}], frappe.utils.add_days(today, 2))
		finally:
			frappe.local.quality_b_shelf_stock = None

	@staticmethod
	def _ages(ages):
		from contextlib import ExitStack

		import upande_quality.grade_b as grade_b
		from upande_quality.upande_quality.doctype.production_settings import production_settings

		from upande_packhouse.api.v2.core import stock as core_stock

		rows = [frappe._dict(bucket_id=b, age_days=a) for b, a in ages.items()]
		stack = ExitStack()
		stack.enter_context(patch.object(core_stock, "bucket_rows", return_value=rows))
		stack.enter_context(patch.object(grade_b, "grade_b_days", return_value=2))
		stack.enter_context(
			patch.object(production_settings, "discard_age_resolver", return_value=lambda item: 6)
		)
		return stack

	def test_no_quality_b_farm_sells_nothing(self):
		with patch.object(qb, "quality_b_stock_farms", return_value=[]):
			self.assertEqual(qb._read_shelf_stock(), {})


@unittest.skipUnless(
	importlib.util.find_spec("upande_quality"), "aged_stock reads the discard age from upande_quality"
)
class TestAgedStock(UnitTestCase):
	def _rows(self):
		return [
			frappe._dict(bucket_id="FRESH", variety="Aqua", age_days=0, free=200, in_discard_request=0),
			frappe._dict(bucket_id="NEARLY", variety="Aqua", age_days=5, free=200, in_discard_request=0),
			frappe._dict(bucket_id="AGED", variety="Aqua", age_days=6, free=150, in_discard_request=0),
			frappe._dict(
				bucket_id="DR",
				variety="Aqua",
				age_days=1,
				stems=100,
				allocated_in_held=20,
				in_discard_request=1,
			),
		]

	def test_a_week_ahead_order_takes_no_fresh_export_stock(self):
		from upande_packhouse.api.v2.core import stock

		with (
			patch.object(stock, "bucket_rows", return_value=self._rows()),
			patch(
				"upande_quality.upande_quality.doctype.production_settings.production_settings.discard_age_resolver",
				return_value=lambda item: 6,
			),
			patch("upande_packhouse.availability.missing_bucket_ids", return_value=set()),
		):
			got = {r.bucket_id: r.qb_free for r in qb.aged_stock(["Kapkolia"], "2026-12-12")}
		self.assertEqual(got, {"AGED": 150, "DR": 80})

	def test_a_bucket_reported_missing_is_not_sold(self):
		from upande_packhouse.api.v2.core import stock

		with (
			patch.object(stock, "bucket_rows", return_value=self._rows()),
			patch(
				"upande_quality.upande_quality.doctype.production_settings.production_settings.discard_age_resolver",
				return_value=lambda item: 6,
			),
			patch("upande_packhouse.availability.missing_bucket_ids", return_value={"dr", "AGED"}),
		):
			self.assertEqual(qb.aged_stock(["Kapkolia"]), [])


class UnitTestQualityBBoxes(UnitTestCase):
	"""21 Dec: every Quality B line was one box of all its stems (Moonwalk 2,975 in 1 box), so nothing could be packed
	until the whole line was issued. A line is boxed at the order's own pack rate, as many boxes as it needs."""

	def _boxes(self, line, before=None):
		doc = _order([line])
		doc.get_doc_before_save = lambda: before
		with (
			patch.object(qb.frappe.db, "exists", return_value=True),
			patch.object(qb, "_webstore_box_rate", return_value=self.default_rate),
		):
			qb._set_boxes(doc)
		return line.custom_packrate, line.custom_number_of_boxes

	default_rate = 0

	def test_the_orders_pack_rate_gives_its_boxes(self):
		line = _line("Moonwalk", 2975, stock_qty=2975)
		line.custom_packrate = "250"
		self.assertEqual(self._boxes(line), ("250", 12))

	def test_the_webstore_pack_rate_is_used_when_the_line_has_none(self):
		line = _line("Moonwalk", 600, stock_qty=600)
		line.custom_pack_rate = 200.0
		self.assertEqual(self._boxes(line), ("200", 3))

	def test_no_pack_rate_takes_the_webstore_default_box(self):
		self.default_rate = 1000
		self.assertEqual(self._boxes(_line("Moonwalk", 2975, stock_qty=2975)), ("1000", 3))
		self.assertEqual(self._boxes(_line("Aqua", 400, stock_qty=400)), ("400", 1))

	def test_no_pack_rate_is_one_pack_of_all_its_stems(self):
		self.assertEqual(self._boxes(_line("Moonwalk", 300, stock_qty=300)), ("300", 1))

	def test_a_pack_rate_bigger_than_the_line_is_one_pack(self):
		line = _line("Moonwalk", 120, stock_qty=120)
		line.custom_packrate = "250"
		self.assertEqual(self._boxes(line), ("120", 1))

	def test_the_lines_own_stems_follow_a_new_quantity(self):
		old = _line("Moonwalk", 200, stock_qty=200)
		old.custom_packrate, old.custom_number_of_boxes, old.name = "200", 1, "soi-1"
		line = _line("Moonwalk", 300, stock_qty=300)
		line.custom_packrate, line.name = "200", "soi-1"
		self.assertEqual(self._boxes(line, before=frappe._dict(items=[old])), ("300", 1))

	def test_a_chosen_pack_rate_stays_when_the_quantity_changes(self):
		old = _line("Moonwalk", 500, stock_qty=500)
		old.custom_packrate, old.custom_number_of_boxes, old.name = "250", 2, "soi-1"
		line = _line("Moonwalk", 750, stock_qty=750)
		line.custom_packrate, line.name = "250", "soi-1"
		self.assertEqual(self._boxes(line, before=frappe._dict(items=[old])), ("250", 3))

	def test_update_after_submit_leaves_unchanged_lines_as_they_were_boxed(self):
		# a submitted order's other field changed: its lines are already on pick lists, boxed as they were
		old = _line("Moonwalk", 2975, stock_qty=2975)
		old.custom_packrate, old.custom_number_of_boxes, old.name = "2975", 1, "soi-1"
		line = _line("Moonwalk", 2975, stock_qty=2975)
		line.custom_packrate, line.custom_number_of_boxes, line.name = "2975", 1, "soi-1"
		doc = _order([line])
		doc.get_doc_before_save = lambda: frappe._dict(items=[old])
		with (
			patch.object(qb.frappe.db, "exists", return_value=True),
			patch.object(qb, "_webstore_box_rate", return_value=1000),
		):
			qb.before_update_after_submit(doc)
		self.assertEqual((line.custom_packrate, line.custom_number_of_boxes), ("2975", 1))

	def test_update_after_submit_boxes_it_too(self):
		line = _line("Moonwalk", 1000, stock_qty=1000)
		line.custom_packrate = "250"
		doc = _order([line])
		doc.get_doc_before_save = lambda: None
		with (
			patch.object(qb.frappe.db, "exists", return_value=True),
			patch.object(qb, "_webstore_box_rate", return_value=0),
		):
			qb.before_update_after_submit(doc)
		self.assertEqual(line.custom_number_of_boxes, 4)
