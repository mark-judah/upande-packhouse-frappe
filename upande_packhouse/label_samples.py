# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt

"""Sample label designs that ship with the app.

`ensure_sample_label_templates` runs after every migrate (install.after_migrate).
It only creates a design when that name is missing, so a site that edits or
deletes a sample keeps its choice. Designs that need a company logo use the
first Company with a readable logo file; without one they are still created and
the designer can add a logo later.
"""

import json
import os

import frappe

from upande_packhouse.api.v2.label_print import render

SAMPLE_DESCRIPTION = "Sample design shipped with Upande Packhouse"
#: the Karen Roses loop tag: QR at the start; variety, farm code and the Karen Roses logo beside it (the Loop Tags page)
LOOP_TAG_TEMPLATE = "Loop tag Karen Roses 200x20"
CROP = {"x": 0, "y": 0, "w": 1, "h": 1}


def _logo_url():
	"""The first Company logo whose File row and file on disk both exist."""
	try:
		rows = frappe.get_all(
			"Company",
			filters={"company_logo": ["is", "set"]},
			fields=["company_logo"],
			order_by="name asc",
			limit=10,
		)
	except Exception:
		return None
	for row in rows:
		url = row.company_logo
		name = frappe.db.get_value("File", {"file_url": url}, "name")
		if not name:
			continue
		try:
			path = frappe.get_doc("File", name).get_full_path()
		except Exception:
			continue
		if os.path.exists(path):
			return url
	return None


def _company_logo(company):
	"""`company`'s logo when its file is there, else the first readable company logo."""
	url = (
		frappe.db.get_value("Company", company, "company_logo")
		if frappe.db.exists("Company", company)
		else None
	)
	if url and frappe.db.exists("File", {"file_url": url}):
		return url
	return _logo_url()


def loop_tag_design(logo):
	"""Laid out along the tag (200 x 25 mm), centred on it: the QR first, beside it the variety, the farm code and, under
	them, the logo, left-aligned against the QR. The third line is blank: it keeps the logo's band clear and sizes
	the two text lines above it. The Loop Tags page turns each page three quarters for the printer (long side as
	height), so the QR prints at the tag's cut end and the text reads from the left with the holes on the right."""
	return {
		"page": {"w": 200, "h": 25},
		"margin": 2,
		"qr": {"size": 21, "ec": "L"},
		"layout": {
			"text_position": "right",
			"gap": 3,
			"align": "center",
			"text_align": "left",
			"group": "center",
			"line_gap": 0.3,
		},
		"lines": [
			{"text": "{variety}", "scale": 1.0, "bold": False, "upper": False, "size": 0},
			{"text": "{farm_code}", "scale": 1.0, "bold": False, "upper": False, "size": 0},
			{"text": " ", "scale": 1.6, "bold": False, "upper": False, "size": 0},
		],
		"images": [_image(logo, x=86.5, y=15.1, w=29, h=8.2)] if logo else [],
	}


def _image(logo, **overrides):
	return dict(
		{"file": logo, "x": 2, "y": 2, "w": 40, "h": 16, "fit": "contain", "crop": CROP, "opacity": 100},
		**overrides,
	)


def _loop_layout():
	return {
		"page": {"w": 200, "h": 20},
		"margin": 2,
		"qr": {"size": 0, "ec": "L"},
		"layout": {
			"text_position": "left",
			"gap": 2.5,
			"align": "start",
			"text_align": "left",
			"group": "end",
			"line_gap": 0.35,
		},
		"lines": [
			{"text": "{variety} ", "scale": 2.5, "bold": False, "upper": False, "size": 0},
			{"text": "{farm_code}", "scale": 1.0, "bold": False, "upper": False, "size": 0},
		],
	}


def sample_designs(logo, karen_logo=None):
	"""The shipped sample designs as (name, label_type, design) tuples."""
	img = [_image(logo)] if logo else []
	loop = _loop_layout()
	bunch = {
		"page": {"w": 160, "h": 40},
		"margin": 3,
		"qr": {"size": 24, "ec": "Q"},
		"layout": {
			"text_position": "right",
			"gap": 4,
			"align": "center",
			"text_align": "left",
			"group": "center",
			"line_gap": 0.35,
		},
		"lines": [
			{"text": "{variety}", "scale": 1, "bold": True, "upper": False, "size": 0},
			{"text": "{bunch_size}", "scale": 1, "bold": True, "upper": False, "size": 0},
			{"text": "{stem_length}", "scale": 1, "bold": True, "upper": False, "size": 0},
			{"text": "{farm_code}", "scale": 1, "bold": True, "upper": False, "size": 0},
		],
	}
	return [
		(LOOP_TAG_TEMPLATE, "bunch", loop_tag_design(karen_logo or logo)),
		("Loop tag 200x20", "bunch", dict(loop, images=img)),
		(
			"Loop tag branded numbered 200x20",
			"bunch",
			dict(
				loop,
				images=img,
				number={
					"enabled": 1,
					"x": 62,
					"y": 2,
					"size": 12,
					"align": "left",
					"prefix": "No. ",
					"pad": 4,
				},
			),
		),
		(
			"Loop tag watermark 200x20",
			"bunch",
			dict(
				loop,
				images=[_image(logo, x=0, y=2, w=200, h=16, opacity=14)] if logo else [],
				number={"enabled": 1, "x": 2, "y": 2, "size": 12, "align": "left", "prefix": "#", "pad": 4},
			),
		),
		(
			"Bunch branded 160x40",
			"bunch",
			dict(
				bunch,
				images=[_image(logo, x=3, y=3, w=26, h=14)] if logo else [],
				number={
					"enabled": 1,
					"x": 3,
					"y": 31,
					"size": 8,
					"align": "left",
					"prefix": "No. ",
					"pad": 4,
				},
			),
		),
		(
			"Shelf branded numbered 100x69",
			"shelf",
			{
				"page": {"w": 100, "h": 69},
				"margin": 5,
				"qr": {"size": 30, "ec": "Q"},
				"layout": {
					"text_position": "right",
					"gap": 5,
					"align": "center",
					"text_align": "left",
					"group": "center",
					"line_gap": 0.27,
				},
				"lines": [
					{"text": "{prefix}", "scale": 0.326, "bold": True, "upper": False, "size": 0},
					{"text": "{main}", "scale": 1.0, "bold": True, "upper": False, "size": 0},
				],
				"images": [_image(logo, x=5, y=5, w=50, h=11)] if logo else [],
				"number": {
					"enabled": 1,
					"x": 5,
					"y": 58,
					"size": 10,
					"align": "left",
					"prefix": "No. ",
					"pad": 3,
				},
			},
		),
	]


def ensure_sample_label_templates():
	"""Create the shipped sample designs that are missing. Returns their names."""
	if not frappe.db.exists("DocType", "Label Template"):
		return []
	logo = _logo_url()
	created = []
	for name, label_type, design in sample_designs(logo, _company_logo("Karen Roses")):
		if frappe.db.exists("Label Template", name):
			continue
		d = render.normalize_design(design, label_type)
		d.pop("_unknown_fields", None)
		frappe.get_doc(
			{
				"doctype": "Label Template",
				"template_name": name,
				"label_type": label_type,
				"is_default": 0,
				"description": SAMPLE_DESCRIPTION,
				"design": json.dumps(d, separators=(",", ":")),
			}
		).insert(ignore_permissions=True)
		created.append(name)
	return created
