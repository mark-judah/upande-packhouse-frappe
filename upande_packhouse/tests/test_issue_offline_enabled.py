from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_packhouse.api import offline_issue as oi


class UnitTestIssueOfflineEnabled(UnitTestCase):
	"""Issue Offline is off until Production Settings enables it: the app hides it, the server refuses it."""

	def _with(self, on):
		return patch.object(oi.frappe, "get_cached_doc", return_value=frappe._dict(enable_issue_offline=on))

	def test_off_by_default(self):
		with self._with(None):
			self.assertEqual(oi.issue_offline_enabled(), {"enabled": 0})

	def test_on(self):
		with self._with(1):
			self.assertEqual(oi.issue_offline_enabled(), {"enabled": 1})

	def test_issuing_offline_is_refused_while_off(self):
		with self._with(0):
			out = oi.issue_offline("OPL-1", "B1", "B2", "not_found")
		self.assertFalse(out["success"])
		self.assertIn("not enabled", out["message"])
