from frappe.tests import UnitTestCase

from upande_packhouse.so_update_items import mix_takeovers

MIX = {
	"custom_mixed_box": 1,
	"custom_mix_group": "1",
	"custom_mix_name": "GRD - KAZ- MINT- MIX 1 L6 200",
	"custom_length": "62cm",
}


class TestUpdateItemsKeepsMix(UnitTestCase):
	def test_variety_swapped_into_a_mix_takes_the_removed_line_place(self):
		gone = {"item_code": "Wedding Invite", **MIX}
		new = {"item_code": "Femke", "custom_length": "62cm", "custom_mixed_box": 0}
		self.assertEqual(mix_takeovers([gone], [new]), [(new, gone)])

	def test_a_line_with_its_own_mix_keeps_it(self):
		gone = {"item_code": "Wedding Invite", **MIX}
		new = {
			"item_code": "Femke",
			"custom_length": "62cm",
			"custom_mix_name": "Other mix",
			"custom_mixed_box": 1,
		}
		self.assertEqual(mix_takeovers([gone], [new]), [])

	def test_nothing_removed_from_a_mix_leaves_new_lines_straight(self):
		straight = {"item_code": "Bombastic", "custom_length": "62cm"}
		new = {"item_code": "Femke", "custom_length": "62cm"}
		self.assertEqual(mix_takeovers([straight], [new]), [])
		self.assertEqual(mix_takeovers([], [new]), [])

	def test_same_length_first_and_each_removed_line_used_once(self):
		g50 = {"item_code": "A", **MIX, "custom_length": "50cm"}
		g62 = {"item_code": "B", **MIX}
		n62 = {"item_code": "Femke", "custom_length": "62cm"}
		n50 = {"item_code": "Peach Dimension", "custom_length": "50cm"}
		extra = {"item_code": "Lyrica", "custom_length": "62cm"}
		self.assertEqual(mix_takeovers([g50, g62], [n62, n50, extra]), [(n62, g62), (n50, g50)])
