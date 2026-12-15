# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Update Items: which line takes what a changed line held (allocation_plan._moves)."""

import unittest

from upande_packhouse import allocation_plan as ap


class TestMoves(unittest.TestCase):
	def test_two_lines_swapped_take_each_others(self):
		before = {"a": ("Dinara", "62cm", 400), "b": ("Dinara", "52cm", 200)}
		now = {"a": ("Dinara", "52cm", 200), "b": ("Dinara", "62cm", 400)}
		self.assertEqual(
			sorted(ap._moves(before, now)),
			[("a", "b", ("Dinara", "62cm")), ("b", "a", ("Dinara", "52cm"))],
		)

	def test_a_line_replaced_by_a_new_one(self):
		before = {"a": ("Athena", "42cm", 500)}
		now = {"n": ("Athena", "42cm", 500)}
		self.assertEqual(ap._moves(before, now), [("a", "n", ("Athena", "42cm"))])

	def test_a_quantity_change_moves_nothing(self):
		before = {"a": ("Athena", "42cm", 500)}
		self.assertEqual(ap._moves(before, {"a": ("Athena", "42cm", 300)}), [])

	def test_a_line_that_did_not_change_takes_nothing(self):
		before = {"a": ("Athena", "42cm", 500), "b": ("Athena", "52cm", 100)}
		now = {"a": ("Athena", "52cm", 500), "b": ("Athena", "52cm", 100)}
		self.assertEqual(ap._moves(before, now), [])

	def test_two_takers_for_the_same_stems_take_none(self):
		before = {"a": ("Athena", "42cm", 500)}
		now = {"a": ("Athena", "52cm", 500), "n": ("Athena", "42cm", 200), "m": ("Athena", "42cm", 300)}
		self.assertEqual(ap._moves(before, now), [])
