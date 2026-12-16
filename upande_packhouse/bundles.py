# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Bundles: the stems a bucket is handed out in.

A bucket on a sales shelf is shared out in whole bundles (Production Settings > Max Stems Per Bucket (by Item
Group) > Stems Per Bundle, read for the variety's item group or the nearest one above it; none set: not bundled). A team's last part bucket is rounded up to its next whole bundle: the
line keeps what it needs (140), the issuer takes the bundle (150), and the 10 stems over it are held off every
other team. A bucket that travels (a remote transfer) goes whole, as before, and is never rounded."""

import math

import frappe
from frappe.utils import cint


def _by_group():
	"""{item group: stems per bundle} from Production Settings' item group table."""
	try:
		ps = frappe.get_cached_doc("Production Settings")
	except (ImportError, frappe.DoesNotExistError):
		# Production Settings belongs to upande_quality: without it nothing is bundled
		return {}
	return {
		r.item_group: cint(r.get("stems_per_bundle"))
		for r in ps.get("harvest_item_group_config") or []
		if r.item_group and cint(r.get("stems_per_bundle")) > 0
	}


def bundle_stems(item_code):
	"""Stems in one bundle of this variety: its item group's row, else the nearest group above it with one;
	0 when none is set."""
	if not item_code:
		return 0
	cache = getattr(frappe.local, "ph_bundle_stems", None)
	if cache is None:
		cache = frappe.local.ph_bundle_stems = {}
	if item_code not in cache:
		table = _by_group()
		group = frappe.get_cached_value("Item", item_code, "item_group")
		stems = 0
		while group and table:
			if group in table:
				stems = table[group]
				break
			group = frappe.get_cached_value("Item Group", group, "parent_item_group")
		cache[item_code] = stems
	return cache[item_code]


def rounded(stems, bundle):
	"""`stems` up to whole bundles (unchanged with no bundle)."""
	if bundle <= 0 or stems <= 0:
		return max(0.0, stems)
	return math.ceil(stems / bundle - 1e-9) * bundle


def over(stems, bundle):
	"""Stems a team's take of `stems` holds past them, to its next whole bundle."""
	return rounded(stems, bundle) - max(0.0, stems)
