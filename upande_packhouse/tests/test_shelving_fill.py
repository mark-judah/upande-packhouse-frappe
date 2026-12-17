from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse import shelving_fill


class _Receiving(frappe._dict):
	"""A Receiving Stock Entry: `items` is its rows, as on the document (not dict.items)."""

	def __init__(self, rows, length=None):
		super().__init__(
			name="MAT-STE-RECV",
			creation="2026-12-13 14:17:05",
			posting_date="2026-12-13",
			custom_stem_length=length,
		)
		self.__dict__["items"] = [
			frappe._dict(
				name=f"r{i}",
				item_code=item,
				qty=qty,
				custom_stem_length=ln,
				s_warehouse="Simotwo GH 19 - KR",
				t_warehouse="Simotwo Receiving Cold Store - KR",
			)
			for i, (item, ln, qty) in enumerate(rows)
		]


def _receiving(rows, length=None):
	return _Receiving(rows, length)


class TestFillRows(UnitTestCase):
	"""Shelving puts back what is still in the bucket: each variety at each length it was received at, less what
	left it since the receipt."""

	def _fill(self, receiving, left=(), default_length=None):
		with patch.object(shelving_fill, "left_since", return_value=list(left)) as ls:
			got = shelving_fill.fill_rows("TCE79V", receiving, default_length)
		ls.assert_called_once_with("TCE79V", receiving.creation)
		return {(r["item_code"], r["stem_length"]): r["qty"] for r in got}

	def test_each_length_keeps_its_own_row(self):
		# 7HRHAH: Fireworks received at three lengths, never one 72cm row
		got = self._fill(
			_receiving(
				[
					("Fireworks", "72cm", 20),
					("Fireworks", "72cm", 20),
					("Fireworks", "62cm", 20),
					("Fireworks", "52cm", 40),
				],
				length="72cm",
			)
		)
		self.assertEqual(
			got, {("Fireworks", "72cm"): 40, ("Fireworks", "62cm"): 20, ("Fireworks", "52cm"): 40}
		)

	def test_rows_of_one_variety_and_length_merge(self):
		got = self._fill(_receiving([("Royal Porcellina", "72cm", 20), ("Royal Porcellina", "72cm", 20)]))
		self.assertEqual(got, {("Royal Porcellina", "72cm"): 40})

	def test_issued_stems_never_go_back_on_the_shelf(self):
		# TCE79V: Dinara 60 issued on 14 Dec; shelved again on 16 and 17 Dec it came back as 60 and was issued twice more
		got = self._fill(
			_receiving([("Julietta Cerise", "62cm", 20), ("Dinara", "62cm", 60), ("Azore", "52cm", 20)]),
			left=[("Dinara", "62cm", 60)],
		)
		self.assertEqual(got, {("Julietta Cerise", "62cm"): 20, ("Dinara", "62cm"): 0, ("Azore", "52cm"): 20})

	def test_a_part_issue_leaves_the_rest(self):
		got = self._fill(_receiving([("Furiosa", "52cm", 200)]), left=[("Furiosa", "52cm", 35)])
		self.assertEqual(got, {("Furiosa", "52cm"): 165})

	def test_an_issue_takes_its_own_length_first_then_the_fullest(self):
		got = self._fill(
			_receiving([("Fireworks", "72cm", 40), ("Fireworks", "62cm", 60), ("Fireworks", "52cm", 10)]),
			left=[("Fireworks", "62cm", 70), ("Fireworks", "", 20)],
		)
		self.assertEqual(
			got, {("Fireworks", "72cm"): 10, ("Fireworks", "62cm"): 0, ("Fireworks", "52cm"): 10}
		)

	def test_another_varietys_issue_leaves_it_alone(self):
		got = self._fill(_receiving([("Alicia", "62cm", 30)]), left=[("Odilia", "62cm", 50)])
		self.assertEqual(got, {("Alicia", "62cm"): 30})

	def test_never_below_zero(self):
		got = self._fill(_receiving([("Alicia", "62cm", 30)]), left=[("Alicia", "62cm", 80)])
		self.assertEqual(got, {("Alicia", "62cm"): 0})

	def test_a_row_without_length_takes_the_receipts_then_the_default(self):
		self.assertEqual(
			self._fill(_receiving([("Wham", None, 200)], length="52cm")), {("Wham", "52cm"): 200}
		)
		self.assertEqual(
			self._fill(_receiving([("Wham", None, 200)]), default_length="62cm"), {("Wham", "62cm"): 200}
		)


class TestLeftSince(UnitTestCase):
	def test_counts_only_what_left_the_bucket_since_the_receipt(self):
		with (
			patch.object(type(shelving_fill.frappe.local.db), "has_column", return_value=True),
			patch.object(shelving_fill.frappe.db, "sql", return_value=[]) as sql,
		):
			shelving_fill.left_since("TCE79V", "2026-12-13 14:17:05")
		query, values = sql.call_args[0]
		self.assertIn("se.creation >= %(since)s", query)
		self.assertEqual(values["since"], "2026-12-13 14:17:05")
		self.assertEqual(values["b"], "TCE79V")
		self.assertIn("Issuing From Cold Store", values["types"])
		self.assertIn("Discard", values["types"])
		# an allocation's sale leg moves the stems on the ledger, not out of the bucket
		self.assertNotIn("Move To Graded Sold", values["types"])
		self.assertNotIn("Remote Transfers", values["types"])

	def test_the_query_runs(self):
		# the real query against this site's schema
		self.assertIsInstance(
			shelving_fill.left_since("NO-SUCH-BUCKET", "2026-12-13 14:17:05"), (list, tuple)
		)


class TestOverIssue(UnitTestCase):
	"""An issue scan never takes stems the bucket's receipt no longer holds."""

	RECV = frappe._dict(name="MAT-STE-RECV", creation="2026-12-13 14:17:05")

	def _over(self, wanted, left, harvested_since=False, received=True):
		receiving = _receiving(
			[("Julietta Cerise", "62cm", 20), ("Dinara", "62cm", 60), ("Azore", "52cm", 20)]
		)
		with (
			patch.object(shelving_fill.frappe, "get_all", return_value=[self.RECV] if received else []),
			patch.object(shelving_fill.frappe.db, "exists", return_value=harvested_since),
			patch.object(shelving_fill.frappe, "get_doc", return_value=receiving),
			patch.object(shelving_fill, "left_since", return_value=left),
		):
			return shelving_fill.over_issue("TCE79V", wanted)

	def test_stems_issued_already_are_refused(self):
		# TCE79V: Dinara 60 issued on 14 Dec, then scanned for two more orders
		why = self._over({"Dinara": 60}, [("Dinara", "62cm", 60)])
		self.assertIn("holds 0 stems of Dinara", why)

	def test_what_is_left_issues(self):
		self.assertIsNone(self._over({"Julietta Cerise": 20}, [("Dinara", "62cm", 60)]))

	def test_more_than_is_left_is_refused(self):
		self.assertIn("this pick needs 30", self._over({"Azore": 30}, []))

	def test_a_new_fill_not_received_yet_is_not_judged(self):
		self.assertIsNone(self._over({"Dinara": 60}, [("Dinara", "62cm", 60)], harvested_since=True))

	def test_a_variety_not_on_the_receipt_is_not_judged(self):
		self.assertIsNone(self._over({"Bombastic": 40}, []))

	def test_a_bucket_never_received_is_not_judged(self):
		self.assertIsNone(self._over({"Dinara": 60}, [], received=False))


class TestWholeStems(UnitTestCase):
	def test_total_stems_is_a_whole_number(self):
		from upande_packhouse.upande_packhouse.doctype.order_pick_list.order_pick_list import whole_stems

		self.assertEqual(whole_stems("260.000000000"), "260")
		self.assertEqual(whole_stems(1540.0), "1540")
		self.assertEqual(whole_stems("59.5"), "60")
		self.assertEqual(whole_stems(""), "")
		self.assertIsNone(whole_stems(None))


class TestWaitingFrom(UnitTestCase):
	def test_awaiting_transfer_names_its_farm(self):
		from upande_packhouse import progressive

		self.assertEqual(
			progressive.waiting_reason({"awaiting_transfer": 1, "farm": "Kaptumbo"}),
			"awaiting transfer from Kaptumbo",
		)
		self.assertEqual(
			progressive.waiting_reason(
				{"awaiting_transfer": 1, "source_warehouse": "Chepsito Receiving Cold Store - KR"}
			),
			"awaiting transfer from Chepsito",
		)
		self.assertEqual(progressive.waiting_reason({"awaiting_transfer": 1}), "awaiting transfer")
