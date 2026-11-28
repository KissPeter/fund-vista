- Status: done
- Created: 2026-11-28
- Last updated: 2026-11-28

# F-011 Ribbon pattern generator

## Problem

The shop needs a custom-design kind that produces a repeatable, collision-safe
ribbon pattern on fixed A4 portrait paper and reaches the WordPress bridge as
one layered SVG with named pen groups. The draft preview, the cached bytes and
the delivered sheet MUST NOT drift when the pinned geometry changes or when the
server provenance configuration changes.

## Backend (this change)

- `POST /v1/ribbon/render` builds a design preview from the pinned geometry
  constants (700 x 990 user units, 4.8 mm lattice pitch, at most 12 tries and a
  20 s CPU budget). `POST /v1/ribbon/import` registers the same SVG. The walk
  is deterministic for a seed, checks cancellation and refuses overlapping
  strands.
- The render cache stores the SVG and its metadata sidecar together; a partial
  entry counts as a miss. The render and import endpoints share the key, so
  the preview and the imported bytes cannot drift apart.
- `POST /v1/fulfill/ink-split` with `kind=ribbon` answers one layered composite.
  `LAYER_GROUP_PREFIXES` preserves the `ribbon-<k>` groups through convert and
  the group-preserving vector path is forced, so a buyer's raster method cannot
  flatten the named pens. The widened prefix tuple MUST NOT change a
  non-ribbon `layer_groups=True` convert; the traffic-group parse is covered by
  a regression test.

## Palette preview versus plotted pens

The draft SVG from `/v1/ribbon/render` and `/v1/ribbon/import` uses the selected
palette colours (`stabilo`, `rainbow`, `seed`) ONLY as a design preview. The
palette order MUST NOT be read as the plotted ink order.

The buyer-visible framed sheet and the delivered composite MUST use the backend
pen-mapping table (`backend/fulfillment/ink_split.py`): a `ribbon-<k>` group
maps to the black/red/blue/green cycle on white paper, and to `white` only on
black paper and electric-blue paper, where every strand collapses to that pen.
The composite re-strokes every group with `INK_HEX` and labels it
`<ink> pen (ribbon-<k>)`.

## Cache versioning and re-import

`backend/ribbon/router.py::_render_keys` MUST include every request field,
`geometry_source_version()` and `svgmeta.salt(get_settings())`. The geometry
version hashes the pinned algorithm modules; the provenance salt digests the
server-side ownership configuration, exactly as
`backend/penplot/pipeline.py:224` does for converted result filenames.

A future renderer change therefore invalidates open ribbon drafts inside the
24 h (`RIBBON_CACHE_TTL_HOURS`) retention window, and those designs MUST be
re-imported. This is accepted by the owner (KissPeter, issue #1475) to prevent
stale geometry from being plotted. A provenance change invalidates drafts in
the same way. The release notes for this feature MUST carry the same re-import
instruction; owner KissPeter records the cross-repo landing order in
`pen-pixel-shop/docs/execution-order.md`.

## Merge-risk review follow-up

The widened `LAYER_GROUP_PREFIXES` (`traffic-` plus `ribbon-`) is used by every
`layer_groups=True` convert, not only by ribbon. Regression coverage proves the
back-end traffic output is unchanged; the only behaviour change is a user SVG
whose group ids already start with `ribbon-`, which now gets its own layers.
Owner KissPeter MUST decide whether to scope the prefix to the ribbon kind or
record it as an accepted follow-up in the shop's execution order.

## Definition of Done

- [x] Deterministic walk, collision, palette, render, cache-key and fulfillment
      tests added and green.
- [x] Regression test proves the widened layer prefixes leave a non-ribbon
      traffic `layer_groups=True` convert unchanged.
- [x] The 12-try perf budget test carries the `perf` marker and is skipped by
      the default hermetic run; it passes with `--run-perf` (2026-11-28 in the
      `fundvista:mac` image). A direct measurement of the same worst case
      (`seed=20261128`, `tries=12`) took 0.672 s wall and peaked at 97.4 MiB
      RSS, inside the shop's 60 s client timeout and 512 MB envelope.
- [x] Full backend suite green with the local disk-space override
      (`TRAFFIC_STORE_MIN_FREE_BYTES=0`): 1762 passed, 46 skipped. The requested
      command without the override hit the host's 4.6 GiB free volume against
      the traffic store's 5 GiB floor: 8 traffic-job failures, 1754 passed,
      46 skipped.
- [x] Docs updated (`docs/index.md` row, `docs/F-010-layered-svg-handover.md`,
      this file).
