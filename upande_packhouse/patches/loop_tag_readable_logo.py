import json

import frappe

from upande_packhouse.label_samples import LOOP_TAG_LOGO_W, LOOP_TAG_TEMPLATE, loop_tag_logo

#: the logo the loop tag shipped with: the company logo, whose script slogan is too small to read on the tag
OLD_W = 29


def execute():
	"""The Karen Roses loop tag moves to the readable logo -- only while it still carries the logo it shipped with
	(a site that has put its own image there keeps it)."""
	if not frappe.db.exists("Label Template", LOOP_TAG_TEMPLATE):
		return
	doc = frappe.get_doc("Label Template", LOOP_TAG_TEMPLATE)
	design = json.loads(doc.design or "{}")
	images = design.get("images") or []
	old = [
		im
		for im in images
		if abs(float(im.get("w") or 0) - OLD_W) < 0.01 and "Logo" in str(im.get("file") or "")
	]
	if len(images) != 1 or not old:
		return
	images[0]["file"] = loop_tag_logo()
	images[0]["w"] = LOOP_TAG_LOGO_W
	doc.design = json.dumps(design, separators=(",", ":"))
	doc.save(ignore_permissions=True)
