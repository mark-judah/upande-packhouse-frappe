# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt


class OrderPickList(Document):
	def validate(self):
		self.total_boxes = count_boxes(self)
		self.custom_total_stems = whole_stems(self.get("custom_total_stems"))
		# a Quality B order's pick list is Quality B from the start: it packs as it comes, no full-box gates
		if (
			not self.get("quality_b")
			and self.sales_order
			and frappe.db.get_value("Sales Order", self.sales_order, "order_type") == "Shopping Cart"
		):
			self.quality_b = 1

	def before_update_after_submit(self):
		self.custom_total_stems = whole_stems(self.get("custom_total_stems"))

	def before_submit(self):
		# Doctype-level backstop: every programmatic path that submits an OPL
		# (allocation-time, shelving-time) already checks opl_submit_blockers
		# before calling .submit() -- but several roles (System Manager, Sales
		# Manager, Sales Master Manager, Sales Representative, Sales User) also
		# hold plain desk "Submit" permission on this doctype, and nothing at
		# the doctype level enforced the same rules against a manual click.
		# This re-runs the identical check unconditionally, so a draft OPL
		# that's short on allocated stems, still has buckets in transit, or
		# belongs to an incomplete mixed-box/bunch group can never actually
		# reach docstatus=1 -- via automation OR the Desk UI -- no matter who
		# clicks Submit or which code path got there.
		from upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation import (
			opl_submit_blockers,
		)

		if self.flags.get("ignore_opl_submit_checks"):
			return

		blockers = opl_submit_blockers(self)
		if blockers:
			frappe.throw(
				_("{0} is not ready to submit yet -- {1}.").format(self.name, "; ".join(blockers)),
				title=_("Allocation Incomplete"),
			)

	def on_trash(self):
		# A pick list whose buckets are on a truck or in transit (or loaded for a trip)
		# can't be deleted. Otherwise deleting releases its buckets: the lines can be
		# allocated again, and buckets still waiting at a farm come off that shelf as
		# anomalies (opl_release). Paths that release it on purpose delete with
		# ignore_on_trash, or set flags.ignore_transfer_check.
		if self.flags.get("ignore_transfer_check") or frappe.flags.get("ignore_opl_transfer_check"):
			return
		# its issued stems are off the shelves for its boxes: deleted, those boxes are made nowhere (19 Dec,
		# OPL-2026-12650: a mixed box deleted with three buckets issued, never made again)
		issued = sorted({r.bucket or r.item_code for r in self.get("table_ytkc") or [] if r.get("issued")})
		if issued:
			frappe.throw(
				_("{0} can't be deleted: bucket(s) {1} are already issued for it.").format(
					self.name, ", ".join(issued)
				),
				title=_("Pick List Issued"),
			)
		from upande_packhouse.api.remote_transfer.transfer_scheduling import opl_delete_blockers

		blockers = opl_delete_blockers(self.name)
		if blockers:
			frappe.throw(
				_(
					"{0} can't be deleted while its buckets are moving: {1}. Finish or cancel the transfer first."
				).format(self.name, "; ".join(blockers)),
				title=_("Pick List In Transfer"),
			)
		from upande_packhouse.api import auto_transfer
		from upande_packhouse.api.remote_transfer.opl_release import release_on_delete

		release_on_delete(self)
		auto_transfer.replan_soon()


def sync_delivery_date(doc, method=None):
	"""A Sales Order's new delivery date carries onto its pick lists."""
	if doc.has_value_changed("delivery_date"):
		frappe.db.set_value(
			"Order Pick List",
			{"sales_order": doc.name},
			"delivery_date",
			doc.delivery_date,
			update_modified=False,
		)


def count_boxes(opl):
	"""The boxes this pick list packs: the packing guide's box numbers, else the pick rows' box ids."""
	boxes = {r.box_number for r in opl.get("table_nade") or [] if r.box_number}
	if not boxes:
		boxes = {r.custom_box_id for r in opl.get("table_ytkc") or [] if r.custom_box_id}
	return len(boxes)


def whole_stems(value):
	"""Total Stems is a text field: always a whole number ("260"), never "260.000000000"."""
	if value in (None, ""):
		return value
	return str(round(flt(value)))
