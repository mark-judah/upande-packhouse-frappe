"""Pick and shelf rows released from Stock Visibility before the bucket id carried the suffix: tag their bucket id
too, so shelving and stock take no longer find them (they failed on `OPL-...~released` / `Shelf: ...~released`).
Nothing is deleted; taking the suffix off both fields puts a row back."""

import frappe

from upande_packhouse.stale_release import DETACHED


def execute():
	like = "%" + DETACHED
	frappe.db.sql(
		"""UPDATE `tabPick List Item` SET bucket = CONCAT(bucket, %s)
		   WHERE parent LIKE %s AND IFNULL(bucket, '') != '' AND bucket NOT LIKE %s""",
		(DETACHED, like, like),
	)
	frappe.db.sql(
		"""UPDATE `tabShelf Item` SET bucket_id = CONCAT(bucket_id, %s)
		   WHERE parent LIKE %s AND IFNULL(bucket_id, '') != '' AND bucket_id NOT LIKE %s""",
		(DETACHED, like, like),
	)
