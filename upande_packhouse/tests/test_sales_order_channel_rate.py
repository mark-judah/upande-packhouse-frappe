"""A channel order keeps the per-stem price its buyer agreed on."""

from unittest import TestCase
from unittest.mock import MagicMock, patch

from frappe import _dict

from upande_packhouse import sales_order_engine


def _order(**line):
	doc = MagicMock()
	doc.get.side_effect = lambda key, default=None: {"business_unit": "Roses"}.get(key, default)
	doc.items = [_dict(item_code="Madam Red", custom_length="62cm", uom="Bunch (10)", **line)]
	return doc


class TestSalesOrderChannelRate(TestCase):
	def price(self, doc, item_price=None):
		with (
			patch.object(sales_order_engine, "_resolve_price_list", return_value="EUR Price List"),
			patch.object(sales_order_engine, "_price_list_fx", return_value=1),
			patch.object(sales_order_engine, "length_price", return_value=item_price),
		):
			sales_order_engine.sales_order_price(doc)
		return doc.items[0]

	def test_floriday_rate_is_kept_without_an_item_price(self):
		line = self.price(_order(custom_floriday_rate=0.2))
		self.assertAlmostEqual(line.rate, 2.0)
		self.assertAlmostEqual(line.price_list_rate, 2.0)

	def test_biflorica_rate_is_kept_over_the_item_price(self):
		line = self.price(_order(custom_biflorica_rate=0.15), item_price=0.3)
		self.assertAlmostEqual(line.rate, 1.5)

	def test_line_without_a_channel_rate_is_priced_from_item_price(self):
		line = self.price(_order(), item_price=0.3)
		self.assertAlmostEqual(line.rate, 3.0)

	def test_line_without_a_channel_rate_or_item_price_is_zeroed(self):
		line = self.price(_order())
		self.assertEqual(line.rate, 0)


class TestSNumberRequired(TestCase):
	def required(self, customer, business_unit="Roses", floriday="Royal FloraHolland"):
		doc = _dict(customer=customer, business_unit=business_unit)
		with patch.object(sales_order_engine, "floriday_customer", return_value=floriday):
			return sales_order_engine.s_number_required(doc)

	def test_required_on_a_roses_order(self):
		self.assertTrue(self.required("FLAMINGO UK"))

	def test_not_required_for_the_floriday_customer(self):
		self.assertFalse(self.required("Royal FloraHolland"))

	def test_required_when_floriday_is_not_set_up(self):
		self.assertTrue(self.required("Royal FloraHolland", floriday=None))

	def test_not_required_outside_roses(self):
		self.assertFalse(self.required("FLAMINGO UK", business_unit="Coffee"))


class TestLengthBracketPrice(TestCase):
	"""A line's price: the exact stem length, else the nearest length priced in the same 10cm bracket."""

	def price(self, length, priced):
		rows = [_dict(custom_length=k, price_list_rate=v) for k, v in priced.items()]
		with patch.object(sales_order_engine.frappe, "get_all", return_value=rows):
			return sales_order_engine.length_price("Athena", "EUR Price List", length)

	def test_exact_length_wins(self):
		self.assertEqual(self.price("50cm", {"50cm": 0.30, "52cm": 0.35}), 0.30)

	def test_50cm_takes_the_52cm_price(self):
		self.assertEqual(self.price("50cm", {"52cm": 0.35, "62cm": 0.45}), 0.35)

	def test_nearest_in_the_bracket(self):
		self.assertEqual(self.price("58cm", {"52cm": 0.35, "57cm": 0.40}), 0.40)

	def test_a_tie_takes_the_shorter_length(self):
		self.assertEqual(self.price("55cm", {"53cm": 0.35, "57cm": 0.40}), 0.35)

	def test_never_crosses_into_the_next_bracket(self):
		self.assertIsNone(self.price("59cm", {"62cm": 0.45, "42cm": 0.25}))

	def test_nothing_priced(self):
		self.assertIsNone(self.price("52cm", {}))

	def test_every_range_takes_its_own_price(self):
		# one price per range, at the lengths Kaitet prices (37, 42, 52 ... 92cm): every length of the range takes it
		priced = {
			"37cm": 0.2,
			"42cm": 0.25,
			"52cm": 0.3,
			"62cm": 0.35,
			"72cm": 0.4,
			"82cm": 0.45,
			"92cm": 0.5,
			"102cm": 0.55,
		}
		for low in range(30, 110, 10):
			want = next(v for k, v in priced.items() if int(k[:-2]) // 10 == low // 10)
			for cm in range(low, low + 10):
				for spelt in (f"{cm}cm", str(cm), f"{cm} cm"):
					self.assertEqual(self.price(spelt, priced), want, spelt)

	def test_40s_with_42_and_47_priced(self):
		priced = {"42cm": 0.25, "47cm": 0.28}
		self.assertEqual(self.price("40cm", priced), 0.25)
		self.assertEqual(self.price("44cm", priced), 0.25)
		self.assertEqual(self.price("45cm", priced), 0.28)
		self.assertEqual(self.price("47cm", priced), 0.28)
		self.assertEqual(self.price("49cm", priced), 0.28)
