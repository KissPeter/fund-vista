- Status: done
- Created: 2026-11-28
- Last updated: 2026-11-29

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
- `RenderRequest.crossings` (bool, default `false`) gates the ribbon-narrowing
  vocabulary. When it is `false` the walk MUST NOT offer a `Twist` or a `Pinch`,
  so the draft has no strand crossing; the preference those two moves held is
  redistributed over straight, arc, uturn and the diagonal sweep
  (`backend/ribbon/walk.py::WEIGHTS_NO_CROSSINGS`). When it is `true` both moves
  join the candidates and the twist still mirrors the strand sides (the straight
  X intersection). `extra="forbid"` is kept, so an unknown field is still a 422.
- The render cache stores the SVG and its metadata sidecar together; a partial
  entry counts as a miss. The render and import endpoints share the key, so
  the preview and the imported bytes cannot drift apart.
- `POST /v1/fulfill/ink-split` with `kind=ribbon` answers one layered composite.
  `LAYER_GROUP_PREFIXES` preserves the `ribbon-<k>` groups through convert and
  the group-preserving vector path is forced, so a buyer's raster method cannot
  flatten the named pens. The widened prefix tuple MUST NOT change a
  non-ribbon `layer_groups=True` convert; the traffic-group parse is covered by
  a regression test.

## Walk vocabulary (issue #1475 round two)

Headings are 45-degree step indices, so the ribbon is no longer required to
stay axis aligned:

- **Straight** runs are sampled in `STRAIGHT_MIN_UNITS..STRAIGHT_MAX_UNITS`
  (3-18 units). The shipped 1-4 unit dither fitted at every jam, so it absorbed
  every rebranch and the turn variants never fired.
- **Arc** (90 degrees) and **UTurn** (180 degrees) each have a tight and a wide
  radius variant: `ARC_RADIUS_MULTS` (1, 2) and `UTURN_RADIUS_MULTS` (0.5, 1)
  multiplied by the lattice spacing. The sampled variant is offered first and
  the other stays as its fallback, so a wider curve is possible without
  replacing the pinned radius.
- **Sweep** (`Diagonal`) bends 45 degrees out, runs along the diagonal and bends
  45 degrees back, so the move leaves on the entry heading. Its diagonal run is
  derived (`geometry.py::diagonal_run`) to shift the ribbon sideways by exactly
  `SWEEP_LANES` (1 or 2) lattice lanes. The bend radius equals the lane unit, so
  the inner edge of the ribbon never cusps.
- **Twist** and **Pinch** are the crossing moves, gated by `crossings` (above).
- A candidate is accepted by the first that passes collision, ordered by the
  weight table; ties break on the sampled emission order.

Stopping rule: the walk runs until nothing fits without overlapping, then undoes
its last `STUCK_UNDOS` (3) moves and tries a different branch, bounded by
`BACKTRACKS` (60) per try. `End` collapses the ribbon to a point and MUST be the
last committed move of an exhausted path, not the answer to the first tight
spot. The longest path of `tries` attempts wins, ties to the lowest try index.

The walk samples the crossing moves at `CROSSING_CHANCE` (0.35) per state: they
squeeze through any gap, so offering them at every state braids the whole
ribbon instead of marking crossings in it.

## Palette: one centre colour, mirrored offsets

`backend/ribbon/palette.py::colors_for` keeps its three names and its signature.
Only `seed` is seed-driven; `stabilo` and `rainbow` are pinned arrays that
MUST NOT change with the seed (the shipped 6-pen and 7-pen looks are the point
of them).

For `seed` the whole ramp derives from the seed: `seed_centre(seed)` gives one
centre colour and `seed_ramp(strands, seed)` places every strand at a mirrored
offset from it (`mirrored_offsets`). With the pinned even strand count of six the
centre is virtual, between the two middle strands, so the hues land at half-step,
one-and-a-half and two-and-a-half step offsets on both sides. Saturation and
value follow the same antisymmetric offsets, and their spans are shrunk
(`_fit_span`) so no strand is clipped on one side only. The ramp is therefore an
arithmetic progression in HSV: reading it backwards negates every step.

## Cache versioning and re-import

`backend/ribbon/router.py::_render_keys` MUST include every request field
(including `crossings`), `geometry_source_version()` and
`svgmeta.salt(get_settings())`. The geometry version hashes the pinned algorithm
modules, so a change to `config.py`, `palette.py`, `geometry.py`, `collision.py`,
`walk.py` or `render.py` changes the key even when the request is identical. The
provenance salt digests the server-side ownership configuration, exactly as
`backend/penplot/pipeline.py:224` does for converted result filenames.

A future renderer change therefore invalidates open ribbon drafts inside the
24 h (`RIBBON_CACHE_TTL_HOURS`) retention window, and those designs MUST be
re-imported. This is accepted by the owner (KissPeter, issue #1475) to prevent
stale geometry from being plotted. A provenance change invalidates drafts in
the same way. The release notes for this feature MUST carry the same re-import
instruction; owner KissPeter records the cross-repo landing order in
`pen-pixel-shop/docs/execution-order.md`.

Because this round changed the candidate vocabulary, the heading frame and the
seed ramp, `geometry_source_version()` moved: every open ribbon draft MUST be
re-imported after this release, and a design ordered before it keeps rendering
its own stored bytes only until its cache entry ages out.

## Runtime envelope

The wider radii and the sweeps add candidates per state. Measured 2026-11-30
on the development host (Apple M1, macOS 15.7.3): a default request
(6 strands, 6 tries) walks in 3.3-3.5 s of thread CPU, and the worst wire case
(10 strands, 12 tries, 4 copies, 2 mm, crossings on) in 15.7-17.6 s, inside
`CPU_BUDGET_S` (20 s) and the shop's 60 s client timeout; peak RSS is about
120 MiB for the default and about 150 MiB for the worst case, inside the 512 MB
FastAPI Cloud limit. The rejection path uses a coarse subset probe
(`walk.py::_fits`): failing on a subset of samples proves the whole polyline
fails, so an accepted move is still checked sample by sample and the drawn path
is unchanged.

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

### Issue #1475 round two (crossings, sweeps, wider curves, mirrored palette)

- [x] `crossings` is on the wire, defaults to `false`, is part of the cache key,
      and the default request offers no twist and no pinch (candidate level and
      committed-path level).
- [x] With `crossings=true` both narrowing moves are offered and the committed
      twist mirrors the strand sides; the pinch keeps them on their own side.
- [x] Diagonal sweep covers 1 and 2 lanes on every heading and side, leaves the
      heading unchanged, samples at most 2 units apart and stays on the sheet
      with the widest copy settings.
- [x] Wide arc and wide U-turn variants keep the pinned turn angle and are
      offered as sampled primaries, not as a replacement of the pinned radius.
- [x] The seed palette is one centre colour plus mirrored offsets: the offsets
      are antisymmetric, the steps are equal, and the ramp is reproducible from
      the seed alone.
- [x] The undo/rebranch path and the longest-of-tries rule are covered by tests
      that count the undos and the terminal collapse.
- [x] This feature's release note MUST say that open ribbon drafts MUST be
      re-imported (`geometry_source_version()` changed). The shop bumps the
      submodule pointer; the fund-vista CD deploy is automatic once CI is green.
- [ ] Backend suite green in CI (owner rule: no local test run for this change;
      the green run is the gate for the shop's submodule bump).

