from frappe.tests import UnitTestCase

from upande_packhouse.api.v2.cold_room import _length_key


class TestColdRoomLengthOrder(UnitTestCase):
	def test_shortest_first_with_cm_suffix(self):
		got = sorted(
			["62cm", "42cm", "72cm", "52cm", "82cm", "50cm", "47cm", "57cm", None, "N/A"], key=_length_key
		)
		self.assertEqual(got, ["42cm", "47cm", "50cm", "52cm", "57cm", "62cm", "72cm", "82cm", None, "N/A"])

	def test_plain_numbers(self):
		self.assertEqual(sorted(["60", "40", "5"], key=_length_key), ["5", "40", "60"])
