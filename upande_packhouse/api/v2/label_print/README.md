# Label Print Manager (backend)

Independent of `server_scripts/gen_label_id.py` and the Label Print doctype.
Page: `www/label-print-manager-v2.html`. API: `api/v2/label_manager.py`.

| File | Role |
|---|---|
| `types.py` | The six label types, their scanner payloads, default designs |
| `render.py` | Geometry solver + hand-written vector PDF writer (~4 ms/label) |
| `codes.py` | Code allocation and persistence (one transaction) |
| `batch.py` | Create (idempotent), chunked resumable render, reprint |

## Why duplicates cannot happen

1. `Label Batch.request_key` is unique: a retried request returns the same batch.
2. A batch is made in ONE transaction (counter bump, `Label Code` registry,
   `Bunch/Bucket/Shelf QR Code` rows, the batch). Any failure rolls back all of it.
3. The shared `QR Sequence` counter row is locked while a range is taken, and
   every candidate number is checked against existing `Bunch QR Code` names
   (live counters drift behind the real highest number); taken numbers are skipped.
4. `Label Code.name` is `type:code` - the primary key rejects a duplicate even if 1-3 fail.
5. Random bucket codes are checked against Bucket QR Code, Bunch QR Code, Box Label
   and the registry (they share the scanners' 6-character space).

## Resume

Codes are fixed at creation. Rendering writes numbered chunk files
(`private/files/label_print/<batch>/cNNNNN.pdf`) and records `chunks_done`.
`run_batch` is safe to run again at any time; it continues at the first
unfinished chunk. A batch whose heartbeat is older than 120 s can be resumed
from the History tab. Geometry is solved once at creation (stored in `layout._geo`)
so every chunk, and every resume, is identical to the preview.

## Scanner payloads (do not change - the apps parse these)

bunch `{"bunch_id":"BUNCH-n"}` | bucket `{"CODE":"bucket"}` | shelf / sea freight shelf
`{"shelf":"KPK-D21M"}` / `{"shelf":"SF-A1T"}` | trolley `{"KPK-TROLLEY-1":"trolley"}` |
staging `{"location":"NAME"}`. All must be JSON: the apps' ScanField treats valid JSON
ending in `}` as "scan complete".

## Templates

Stored in the `Label Template` doctype (design as JSON); the six `Standard ...` templates are created on first use.
Five sample designs ship with the app (`upande_packhouse/label_samples.py`): two branded loop tags,
a watermark loop tag, a branded bunch label and a branded shelf label, all with numbering where useful.
`ensure_sample_label_templates` runs from `install.after_migrate`, creates only missing names (site
edits and deletions are kept), and uses the first readable `Company.company_logo`; without a company
logo the designs are still created, just without image layers.

## Images

A design may carry up to six image layers in its `images` list, back to front:
`{"file": "/files/logo.png", "x": 2, "y": 2, "w": 56.5, "h": 16, "fit": "contain",
"crop": {"x": 0, "y": 0, "w": 1, "h": 1}, "opacity": 100}`.
`x`, `y`, `w`, `h` are mm from the top-left of the label; `fit` is `contain`
(keep the whole image, letterbox), `cover` (fill the box and crop) or `stretch`;
`crop` keeps only that fraction of the source (the designer's crop box);
`opacity` below 100 fades the layer towards white, for a watermark.
The layers print first, behind the QR, text and number, in list order. Only
site files (`/files/...`, `/private/files/...`) with a `File` row are accepted;
PNG and JPEG are supported, transparency is flattened onto white, EXIF rotation
is applied, and the longest side is capped at 2400 px. The designer offers an
upload button, one-click company logos from `Company.company_logo`, drag-to-crop,
opacity, and send-to-back/bring-to-front.

## Numbering

A design may print a number on every label:
`{"enabled": 1, "x": 5, "y": 5, "size": 10, "bold": true, "align": "left",
"prefix": "No. ", "suffix": "", "pad": 4}`.
Labels are numbered in print order (1..n) using the `Label Code.seq` written
with the batch, so a reprint keeps the label's original number. The number is
drawn at `x`/`y` (mm, top-left), at a fixed point size; `align` anchors it
left/centre/right at `x`.

