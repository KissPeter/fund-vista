# Backend contract - fund-vista

This document describes backend-owned contracts that the shop and operators MUST treat as authoritative. The key words MUST, MUST NOT, SHOULD and MAY in this document are to be interpreted as described in RFC2119.

## Three-pen pattern custom design

The three-pen pattern custom design is a deterministic, backend-composed A4 portrait sheet. The backend MUST be the only composer of the buyer-visible sheet and the stored order artifact input for this product.

### Endpoints

- `POST /v1/three-pen/design`
  - Request: strict JSON body with `extra="forbid"`.
  - Required/defaulted fields: `seed` (0..4294967295, default 417), `paper` (`"white"` only), `pen` (`black|red|blue|green`, default `blue`), `nodes` (12..60, default 24), `square_mm` (8..26 integer mm, default 18), `links` (0..12, default 6), `circles_pct` (0..100, default 60), `nested_pct` (0..100, default 40), `right_angle` (bool, default true), `marks` (bool, default true).
  - Unknown fields, non-white paper, unknown pen or out-of-range values MUST return 422 using the shared validation envelope.
  - Success 200 response fields: `seed`, `paper`, `pen`, `geometry_version`, `layer_inks`, `warnings`, `placed`, `sheet_url`, `design` (`design_id`, `exp`, `sig`), `preview_url`, `layout_key`, `cache_hit`. The first answer MUST set `cache_hit=false`; a replayed answer MUST set `cache_hit=true`.
  - The endpoint MUST generate preview and plot SVGs from the same canonical body, compose the buyer sheet through the existing `compose_sheet_svg` path with the mapped primary ink, store the sheet, mint a signed design token, create a hidden convert result for server-computed stats, and commit a sidecar keyed by `design_id`. The canonical compose request MUST enable the A4 portrait frame, title block, label and Pens context row so both the buyer preview and the inline order answer carry `data-kp-frame="1"`, `data-kp-title-block="1"` and `data-kp-label="1"`. Internal failures MUST answer 500 with the shared `processing_failed` envelope and MUST NOT expose exception text.
  - Rate limiting MUST be applied once through the shared `require_rate_limit` dependency configured on the router in `backend/main.py`; the three-pen router MUST NOT add a second limiter.

- `GET /v1/three-pen/sheets/{token}`
  - Returns the composed buyer sheet as `image/svg+xml` on every instance, byte for byte from the stored compose answer. This route MUST NOT rasterize to PNG and MUST NOT depend on `PENPLOT_ALLOW_SVG`. The hidden proof result at `preview_url` follows the existing public result rule.
  - Unknown or expired token MUST return 404 `result_not_found`.
  - A cache hit MUST NOT refresh the sheet TTL.

- `GET /v1/three-pen/designs/{design_id}?exp=<int>&sig=<hex>`
  - Requires a valid token triple verified with the existing HMAC design-token verifier.
  - Invalid token MUST return 403 `token_invalid`.
  - Unknown committed sidecar MUST return 404 `result_not_found`.
  - Success 200 returns committed sidecar: `design_id`, `body`, `geometry_version`, `layer_inks`, `plot_svg_sha256`, `plot_svg`, `compose_body`, `sheet_url`, `preview_url`, `layout_key`. The backend verifies `sha256(plot_svg) == plot_svg_sha256` on read and MUST NOT leak the bytes without a valid token triple.
  - `compose_body` MUST be the canonical compose request body used for the preview, minus `artwork` and `ink_hex`, with `svg` set to the committed `plot_svg`. It MUST carry `artworks=null`, `layout.page.frame=true`, `layout.label.placement="inside"`, `lines=["THREE-PEN PATTERN"]`, `context_table.enabled=true` with one `Pens: blue,red,green` row, `preview="svg"`, `store=false` and null `paper`, `pen` and `runway`. The shop MUST use `compose_body` verbatim for the order call and add only `artwork="inline"` and `ink_hex="#000000"`.
  - `layout_key` MUST be the hash of the canonical compose request minus `svg`, `artwork` and the ink fields. The order path MUST NOT build a local layout spec.

### Pen mapping

The logical layer ids and draw order MUST be `three-pen-blue`, `three-pen-pink`, `three-pen-orange`. The source names are layer identities only; source `orange` MUST NOT create a new physical pen.

Allowed white-paper pens are `black`, `red`, `blue`, `green`. The mapping order MUST be `THREE_PEN_INK_ORDER = ("blue", "red", "green", "black")`. The selected primary pen maps to layer 1; layer 2 and layer 3 MUST be the next two entries cyclically. The three mapped pens MUST be distinct.

Preview SVG groups MUST use mapped `INK_HEX` colours. Plot SVG groups MUST use identical paths and order with `stroke="#000000"`; group ids and labels MUST still name the mapped pen.

### Warning codes

- `three_pen_nodes_short`: node placement stopped before reaching the requested node count. The response MUST still be 200 and MUST report `placed`.

### Sidecar contract

The committed sidecar keyed by `design_id` MUST contain the canonical request body, `geometry_version`, `layer_inks`, `plot_svg_sha256`, the byte-exact committed `plot_svg`, `preview_url` and `layout_key`. A read MUST verify the plot bytes against `plot_svg_sha256` before returning them. Cart/order flows MUST use this committed server-side record for canonical comparison, inline order compose and fulfilment decisions; the shop MUST NOT regenerate the plot SVG. Client-supplied amount/stats/ink lists MUST NOT be trusted.

### One-composer guarantee

The buyer-visible preview sheet and the order sheet for this product MUST be composed by the existing `compose_sheet_svg` composer with the same canonical furniture; only `artwork` and `ink_hex` MAY differ. The backend three-pen module MUST NOT implement local sheet composition outside `compose_sheet_svg`. The order artifact MUST be the backend compose-sheet answer byte for byte for the committed body/layout.
