// Copyright (c) 2026, Upande and contributors
// For license information, please see license.txt

// The Bunch Label Table form (was the "Bunch Label Table Autofill" Client Script). Stem lengths go on bunch labels
// only with "Stem length on bunch labels" ticked; otherwise the length is picked when the bunch is graded.

function toggle_stem_length(frm) {
	const on = !!frm.doc.stem_length_on_labels;
	const grid = frm.fields_dict.details && frm.fields_dict.details.grid;
	if (grid) {
		grid.update_docfield_property("stem_length", "hidden", on ? 0 : 1);
		grid.update_docfield_property("stem_length", "in_list_view", on ? 1 : 0);
		grid.visible_columns = null;
		if (grid.reset_grid) grid.reset_grid();
		frm.refresh_field("details");
	}
}

frappe.ui.form.on("Label Print", {
	farm_name(frm) {
		if (frm.doc.farm_name) {
			populate_label_table(frm);
		}
	},

	stem_length_on_labels(frm) {
		toggle_stem_length(frm);
		if (!frm.doc.stem_length_on_labels) frm.set_value("stem_length", "");
		if (
			frm.doc.action === "Bunch Label Table" &&
			frm.doc.farm_name &&
			!frm.doc.labels_generated
		) {
			populate_label_table(frm);
		}
	},

	action(frm) {
		toggle_stem_length(frm);
	},

	number_of_labels_per_variety_per_length(frm) {
		const qty = frm.doc.number_of_labels_per_variety_per_length;

		if (qty && frm.doc.details?.length) {
			let changed = 0;
			frm.doc.details.forEach((row) => {
				if (!row.no_of_labels) {
					frappe.model.set_value(row.doctype, row.name, "no_of_labels", qty);
					changed++;
				}
			});

			frm.refresh_field("details");
			frappe.show_alert({
				message: changed
					? __(
							`Set ${changed} untouched row(s) to ${qty} (rows you'd already filled in were left alone)`
					  )
					: __("Every row already has a quantity set -- nothing to fill in"),
				indicator: "blue",
			});
		}
	},

	refresh(frm) {
		toggle_stem_length(frm);
		bind_progress_listener(frm);
		render_progress(frm);

		// Salvage path: the background job can create the bunches (Bunch QR
		// Code rows) then die before ever producing the PDF attachment (a
		// memory-limited worker killed mid-generation on a large batch,
		// say) -- this button re-runs just the PDF step from whatever
		// bunches already exist, without re-creating them. Safe to press
		// any time the row count could be stale too: it always rebuilds
		// fresh and replaces the previous attachment.
		if (frm.doc.action === "Bunch Label Table" && !frm.is_new()) {
			frm.add_custom_button(__("Generate Attachment"), () => {
				const run = () => {
					frappe.call({
						method: "upande_packhouse.server_scripts.gen_label_id.regenerate_batch_table_attachment",
						args: { docname: frm.doc.name },
						callback() {
							frappe.show_alert({
								message: __(
									"Background job started. Check your notifications shortly."
								),
								indicator: "orange",
							});
							frm.reload_doc();
						},
					});
				};

				if (frm.doc.generation_in_progress) {
					frappe.confirm(
						__(
							"A generation job is still running for this document. Starting another " +
								"one now could conflict with it or produce a corrupted attachment. Proceed anyway?"
						),
						run
					);
				} else if (frm.doc.labels_generated) {
					frappe.confirm(
						__(
							"This will regenerate the attachment from this document's current bunches " +
								"and delete the existing attachment(s). Continue?"
						),
						run
					);
				} else {
					run();
				}
			});
		}
	},

	after_save(frm) {
		if (frm.doc.action === "Bunch Label") {
			// opened now, while the save still counts as the user's click (a tab opened later is blocked as a
			// pop-up), and pointed at the labels PDF once it is attached
			const tab = window.open("", "_blank");
			if (tab) tab.document.title = __("Labels");
			open_labels_pdf(frm, tab);
			return;
		}
		if (frm.doc.action === "Bunch Label Table") {
			// Single-use batch: a resave (deliberate or accidental) must not
			// silently re-run the whole generation again on top of what's
			// already there. labels_generated is set the moment generation
			// is first triggered and never cleared -- the server enforces
			// this authoritatively too (this is just a friendlier prompt
			// than the server's default error dialog for the common case).
			if (frm.doc.labels_generated) {
				frappe.msgprint({
					title: __("Already Generated"),
					indicator: "orange",
					message: __(
						"Labels have already been generated for this document. If the PDF never " +
							'showed up, use the "Generate Attachment" button instead of saving again. ' +
							"For a new batch, create a new Label Print document."
					),
				});
				return;
			}
			frappe.call({
				method: "upande_packhouse.server_scripts.gen_label_id.generate_batch_table_labels",
				args: { docname: frm.doc.name },
				callback() {
					frappe.show_alert({
						message: __("Background job started. Check your notifications shortly."),
						indicator: "orange",
					});
					frm.reload_doc();
				},
			});
		}
	},
});

// --------------------------------------------------------------------
// Progress block: a plain HTML bar on the form itself, driven by fields
// persisted on the document (progress_percent/title/description) rather
// than frappe.publish_progress's built-in popup dialog -- that only lives
// for as long as the page stays open, so closing the tab and coming back
// (or another user opening the same doc) would see nothing. Rendering
// from the doc's own fields means whatever was last written by the job is
// always there on load; the realtime listener below just keeps it live
// while the page happens to be open, on top of that.
// --------------------------------------------------------------------
function render_progress(frm) {
	const field = frm.fields_dict.progress_html;
	if (!field) return;
	const wrapper = field.$wrapper;

	if (frm.doc.action !== "Bunch Label Table" || frm.is_new() || !frm.doc.labels_generated) {
		wrapper.empty();
		return;
	}

	const percent = Math.max(0, Math.min(100, flt(frm.doc.progress_percent) || 0));
	const description = frm.doc.progress_description || "";
	const title = frm.doc.progress_title || __("Generating Labels");
	const running = !!frm.doc.generation_in_progress;
	const done = !running && percent >= 100;

	const bar_color = running ? "#5e64ff" : done ? "#28a745" : "#aaaaaa";
	const status_label = running ? __("Running…") : done ? __("Done") : __("Idle");

	wrapper.html(`
        <div style="margin: 10px 0; max-width: 480px;">
            <div style="display:flex; justify-content:space-between; font-size:12px; color:var(--text-muted); margin-bottom:4px;">
                <span><strong>${frappe.utils.escape_html(
					title
				)}</strong> &middot; ${status_label}</span>
                <span>${Math.round(percent)}%</span>
            </div>
            <div style="background:var(--bg-color, #eee); border:1px solid var(--border-color, #ddd); border-radius:4px; overflow:hidden; height:16px;">
                <div style="background:${bar_color}; height:100%; width:${percent}%; transition:width .3s;"></div>
            </div>
            <div style="font-size:12px; color:var(--text-muted); margin-top:4px;">${frappe.utils.escape_html(
				description
			)}</div>
        </div>
    `);
}

// a single Bunch Label's PDF is attached on save: opened in the tab the save opened, as soon as it is there
function open_labels_pdf(frm, tab, tries = 0) {
	frappe.db
		.get_list("File", {
			filters: {
				attached_to_doctype: "Label Print",
				attached_to_name: frm.doc.name,
				file_name: ["like", "batch_labels_%"],
			},
			fields: ["file_url"],
			order_by: "creation desc",
			limit: 1,
		})
		.then((files) => {
			const url = files.length && files[0].file_url;
			if (!url && tries < 60) {
				setTimeout(() => open_labels_pdf(frm, tab, tries + 1), 1000);
				return;
			}
			if (url && tab && !tab.closed) {
				tab.location.href = url;
			} else if (url && !window.open(url, "_blank")) {
				frappe.msgprint({
					title: __("Labels ready"),
					message: `<a href="${encodeURI(url)}" target="_blank">${__(
						"Open the labels PDF"
					)}</a>`,
				});
			} else if (tab && !tab.closed) {
				tab.close();
			}
			frm.reload_doc();
		});
}

function bind_progress_listener(frm) {
	// Bound once per loaded form instance -- refresh() fires often (every
	// save, every reload_doc), and frappe.realtime.on stacks a new handler
	// on every call if not guarded, which would fire the same update N times.
	if (frm.__progress_listener_bound) return;
	frm.__progress_listener_bound = true;

	frappe.realtime.on("label_print_progress", (data) => {
		if (!data || data.docname !== frm.doc.name) return;
		frm.doc.progress_percent = data.percent;
		frm.doc.progress_title = data.title;
		frm.doc.progress_description = data.description;
		if (data.percent < 100) {
			frm.doc.generation_in_progress = 1;
		}
		render_progress(frm);

		if (data.percent >= 100) {
			// The PDF-render phase just finished; the job still has a few
			// final writes left (notification, clearing generation_in_progress).
			// Pull the authoritative state shortly after so the "Running…"
			// label, the in-progress warning, and any new attachment links
			// are all in sync rather than stuck on this last mid-job ping.
			setTimeout(() => frm.reload_doc(), 2000);
		}
	});
}

async function populate_label_table(frm) {
	frm.clear_table("details");
	frappe.dom.freeze(__("Fetching Farm Data..."));

	try {
		/* --------------------------------------------------
           1. Get Warehouses for farm
        -------------------------------------------------- */
		const warehouses = await frappe.db.get_list("Warehouse", {
			filters: { custom_farm: frm.doc.farm_name },
			fields: ["name"],
			limit: 1000,
		});

		if (!warehouses.length) {
			frappe.msgprint(__("No Warehouses found for farm: ") + frm.doc.farm_name);
			return;
		}

		/* --------------------------------------------------
           2. Fetch planted varieties from the Greenhouse doctype's
              varieties_grown ledger (Greenhouse Variety) - the same
              source the harvesting app now uses.
        -------------------------------------------------- */
		const warehouse_names = warehouses.map((w) => w.name);

		// Varieties now come from the Greenhouse doctype's varieties_grown
		// ledger (Greenhouse Variety) — the same source the harvesting app
		// uses (getGreenhouseData). Crop Cycle no longer holds varieties_grown on v16.
		// The varieties_grown child table can't be listed directly from the
		// client (no child-doctype read permission), so read each greenhouse
		// parent doc and collect its rows — same ledger getGreenhouseData uses.
		const greenhouses = await frappe.db.get_list("Greenhouse", {
			filters: { farm: frm.doc.farm_name },
			fields: ["name"],
			limit: 1000,
		});

		let variety_names = [];

		for (const gh of greenhouses) {
			const res = await frappe.call({
				method: "frappe.client.get",
				args: { doctype: "Greenhouse", name: gh.name, limit_children: 1000 },
			});
			const doc = res.message;
			if (doc && doc.varieties_grown) {
				doc.varieties_grown.forEach((row) => {
					if (row.variety) variety_names.push(row.variety);
				});
			}
		}

		const unique_varieties = [...new Set(variety_names)];

		if (!unique_varieties.length) {
			frappe.msgprint(__("No varieties found for selected farm"));
			return;
		}

		/* --------------------------------------------------
           3. Spray Roses ONLY — matches "Spray Roses" itself and every
              descendant sub-group (e.g. "Spray Roses - Regular",
              "Spray Roses - Premium", ...). Real items are never assigned
              directly to the "Spray Roses" parent group — they live in its
              children — so a flat item_group == 'Spray Roses' check always
              matched zero items even when spray varieties were genuinely
              planted. Uses the Item Group nested-set (lft/rgt), same as
              v15's tree behaved.
        -------------------------------------------------- */
		const spray_root = await frappe.db.get_value("Item Group", "Spray Roses", ["lft", "rgt"]);
		const { lft, rgt } = spray_root.message;

		const spray_groups = await frappe.db.get_list("Item Group", {
			filters: {
				lft: [">=", lft],
				rgt: ["<=", rgt],
			},
			fields: ["name"],
			limit: 1000,
		});
		const spray_group_names = spray_groups.map((g) => g.name);

		const [items, stem_lengths] = await Promise.all([
			frappe.db.get_list("Item", {
				filters: {
					name: ["in", unique_varieties],
					item_group: ["in", spray_group_names],
				},
				fields: ["name", "sales_uom"],
				limit: 1000,
				ignore_permissions: true,
			}),
			frappe.db.get_list("Stem Length", {
				fields: ["length"],
				order_by: "length asc",
				limit: 1000,
			}),
		]);

		/* --------------------------------------------------
           4. Debug excluded varieties
        -------------------------------------------------- */
		const found = items.map((i) => i.name);
		const excluded = unique_varieties.filter((v) => !found.includes(v));

		if (excluded.length) {
			console.warn(
				"[Label Print] Excluded varieties (not Spray Roses or missing Item):",
				excluded
			);
		}

		// Spray-only table: if the farm's greenhouses grow no spray-rose
		// varieties, there is nothing to label — say so instead of "success".
		if (!items.length) {
			frappe.msgprint(
				__(
					"No spray-rose varieties are planted in {0}’s greenhouses. " +
						"The bunch label table is for spray roses only.",
					[frm.doc.farm_name]
				)
			);
			return;
		}

		/* --------------------------------------------------
           5. Build details table
        -------------------------------------------------- */
		const with_length = !!frm.doc.stem_length_on_labels;
		const lengths = with_length ? stem_lengths.map((sl) => sl.length) : [""];
		for (const item of items) {
			for (const length of lengths) {
				const row = frm.add_child("details");
				row.variety = item.name;
				row.bunch_size = item.sales_uom;
				row.stem_length = length;
				row.farm = frm.doc.farm_name;
				row.no_of_labels = 0;
				row.prev_week_avg = 0;
			}
		}

		// Fetch last-7-days averages and seed the Prev Week Avg column so the
		// operator can size up the day's run against actual recent output.
		try {
			const avgRes = await frappe.call({
				method: "fetchPrevWeekProductionByFarm",
				args: { farm: frm.doc.farm_name },
			});
			const avgMap =
				avgRes && avgRes.message && avgRes.message.success
					? avgRes.message.averages || {}
					: {};
			frm.doc.details.forEach((r) => {
				if (with_length) {
					r.prev_week_avg = avgMap[(r.variety || "") + "|" + (r.stem_length || "")] || 0;
					return;
				}
				r.prev_week_avg = Object.keys(avgMap)
					.filter((k) => k.split("|")[0] === r.variety)
					.reduce((sum, k) => sum + (flt(avgMap[k]) || 0), 0);
			});
		} catch (e) {
			console.warn("[Label Print] Could not load previous week averages:", e);
		}

		frm.refresh_field("details");
		frappe.show_alert({
			message: with_length
				? __("Populated {0} rows ({1} varieties × {2} lengths)", [
						items.length * lengths.length,
						items.length,
						lengths.length,
				  ])
				: __("Populated {0} rows", [items.length]),
			indicator: "green",
		});
	} catch (err) {
		console.error(err);
		frappe.msgprint(__("Error: ") + err.message);
	} finally {
		frappe.dom.unfreeze();
	}
}
