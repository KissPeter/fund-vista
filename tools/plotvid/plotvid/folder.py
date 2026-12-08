"""Turn one folder of pen-plotter footage and photos into one MP4.

``python -m plotvid.folder FOLDER [--config YAML] [--slide-s S]``

- Videos: the plotvid steps (detect, ink check, segments, story parts) pick
  one clip's footage from all videos, ordered by creation time. Each file
  keeps its own start and end: its stages begin and end with the file.
- Images: found in FOLDER and shown as a slideshow, ``--slide-s`` seconds each
  (default 3), ordered by EXIF capture time (file mtime when missing). A clip shows
  at most ``--max-slides`` (default 3) of them: with more images, each clip gets its
  own random pick (seeded by ``videos.seed``), kept in capture order.
- Intro: images in FOLDER/``intro`` (if it exists), shown as a slideshow of
  ``--intro-s`` seconds each (default: ``INTRO_SLIDE_S``), with the same settings,
  ordered the same way.
- Outro: the YAML ``outro`` image or video, relative to the YAML file.
- Config: the bundled ``folder.yaml`` unless ``--config`` is given.

Every run writes ``<name>.plan.json`` next to the clips: the segments (file, start,
end, part) of each clip. ``--plan JSON`` replays it, re-rendering the same clips.

``--intro LANG=SVG`` (repeatable) adds the animated intro overlay and the fading
logo: every clip is then written once per language as ``<clip>-<LANG>.mp4``.

``--cues YAML`` (with ``--cue-lang LANG``, repeatable, default: every language in the
file) adds timed text cues instead (see ``plotvid.cues``): hook, step labels and a
call to action with no text in between, one clip per language. The logo then runs
over the whole clip except the outro, as without overlays. It excludes ``--intro``.

``--cta YAML`` adds a CTA cue overlay (``--intro-s`` sets the intro hold) on top of
the finished clip, once per language as ``<clip>-<LANG>.mp4``; the endcard cue sits
over the outro card. It combines with ``--cues`` and ``--intro``.

Order in the MP4: intro, footage, slideshow, outro. Output goes to the same path
with the ``raw`` folder replaced by ``processed`` (``.../raw/lhbp`` ->
``.../processed/lhbp/lhbp_NN.mp4``); earlier clips of that name are replaced.
Temporary files (cache, stills, slideshow) go to ``$TMPDIR/plotvid/<folder>/``.
The YAML's ``final_photo`` is not used, because the slideshow replaces it.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import yaml
from PIL import Image, ImageFilter, ImageOps

from plotvid import assign, cli, config, cues, events, overlay, probe, render

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "folder.yaml"
VIDEO_EXTS = {".mov", ".mp4", ".m4v"}
EXIF_DATETIME = 306
EXIF_DATETIME_ORIGINAL = 36867
EXIF_IFD = 0x8769
EXIF_ORIENTATION = 274
ROTATED = {5, 6, 7, 8}  # orientations that swap width and height
PHOTO_ONLY_SIZE = (1080, 1920)
INTRO_SLIDE_S = 2.0  # seconds per intro image, whatever --slide-s says
MAX_SLIDES = 3  # default cap on closing photos per clip
MAX_JOBS = 4  # default cap on parallel worker processes (analysis and rendering)


def output_dir(folder: Path) -> Path:
    """The folder with its last ``raw`` component replaced by ``processed``;
    without one, ``processed/<name>`` next to the folder."""
    parts = list(folder.parts)
    for i in range(len(parts) - 1, -1, -1):
        if parts[i].lower() == "raw":
            parts[i] = "processed"
            return Path(*parts)
    return folder.parent / "processed" / folder.name


def work_dir(folder: Path) -> Path:
    return Path(tempfile.gettempdir()) / "plotvid" / folder.name


def _media(folder: Path) -> tuple[list[Path], list[Path]]:
    videos, images = [], []
    for p in sorted(folder.iterdir()):
        # Skip hidden files, including macOS AppleDouble "._" companions.
        if not p.is_file() or p.name.startswith("."):
            continue
        ext = p.suffix.lower()
        if ext in VIDEO_EXTS:
            videos.append(p)
        elif ext in config.IMAGE_EXTS:
            images.append(p)
    return videos, images


def _image_info(path: Path) -> tuple[dt.datetime, tuple[int, int]]:
    with Image.open(path) as img:
        w, h = img.size
        exif = img.getexif()
        orientation = exif.get(EXIF_ORIENTATION, 1)
        raw = exif.get_ifd(EXIF_IFD).get(EXIF_DATETIME_ORIGINAL) or exif.get(EXIF_DATETIME)
    taken = None
    if raw:
        try:
            taken = dt.datetime.strptime(str(raw), "%Y:%m:%d %H:%M:%S")
        except ValueError:
            taken = None
    if taken is None:
        taken = dt.datetime.fromtimestamp(path.stat().st_mtime)
    return taken, ((h, w) if orientation in ROTATED else (w, h))


def _load_config(cfg_path: Path, videos: list[Path], work: Path) -> config.Config:
    """The generic YAML with this folder's sources and work dir, validated by plotvid."""
    raw = yaml.safe_load(cfg_path.read_text()) or {}
    raw.pop("final_photo", None)
    # plotvid's loader wants a matching source; a folder without videos has none,
    # so the YAML file stands in and is cleared below.
    raw["sources"] = [str(p) for p in videos] or [str(cfg_path)]
    raw["out_dir"] = str(work)
    outro = dict(raw.get("outro") or {})
    if outro.get("path"):  # relative to the YAML, so resolve before the copy moves
        outro["path"] = str((cfg_path.parent / outro["path"]).resolve())
    raw["outro"] = outro
    render_raw = dict(raw.get("render") or {})
    if render_raw.get("watermark"):  # relative to the YAML too, resolved before the copy
        render_raw["watermark"] = str((cfg_path.parent / render_raw["watermark"]).resolve())
    raw["render"] = render_raw
    tmp = work / "plotvid.yaml"
    tmp.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))
    cfg = config.load(tmp)
    return cfg if videos else replace(cfg, sources=())


def _svg_to_png(svg: Path, size: tuple[int, int], png: Path, work: Path) -> None:
    """Render with librsvg. ImageMagick's own SVG renderer ignores the stylesheet
    and draws text in the wrong font. librsvg 2.48 needs two fixes first: it reads
    neither the `font:` shorthand nor the SVG 2 `href` on <use>."""
    if shutil.which("rsvg-convert") is None:
        raise RuntimeError("rsvg-convert not found (apt install librsvg2-bin); needed for the SVG outro")
    text = svg.read_text(encoding="utf-8")
    text = re.sub(r'font:\s*700\s+60px\s+[^;}]+', "font-family:Arial,sans-serif;font-size:60px;font-weight:700", text)
    text = re.sub(r'(?<![:\w-])href="', 'xlink:href="', text)
    if "xmlns:xlink" not in text:
        text = text.replace("<svg ", '<svg xmlns:xlink="http://www.w3.org/1999/xlink" ', 1)
    fixed = work / "outro_fixed.svg"
    fixed.write_text(text, encoding="utf-8")
    w, h = size
    subprocess.run(["rsvg-convert", "-w", str(w), "-h", str(h), "-f", "png", "-o", str(png),
                    str(fixed)], check=True)


def _outro(cfg: config.Config, size: tuple[int, int], work: Path) -> Path:
    path = cfg.outro.path
    if path is None:
        card = work / "outro_card.png"
        render.outro_card(size, cfg.plot, cfg.outro.text, card)
        return card
    if path.suffix.lower() == ".svg":
        png = work / "outro.png"
        _svg_to_png(path, size, png, work)
        return png
    return path


def _still(path: Path, size: tuple[int, int], out: Path) -> Path:
    """Full-size photo, turned to portrait when the output frame is portrait, then
    scaled to fit the frame with all of it visible. The space left over is a blurred
    copy of the photo. EXIF orientation is applied first; untagged landscape images
    fall back to a 90-degree CCW rotation for portrait frames. ffmpeg re-decodes a
    still on every frame of its 3 s hold, so a 4000+ px photo is shrunk once here."""
    with Image.open(path) as img:
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
        if size[1] > size[0] and img.width > img.height:
            # Raw-folder photos for this workflow are portrait shots stored as landscape
            # pixels without reliable orientation metadata; rotate CW to upright.
            img = img.rotate(-90, expand=True)
        backdrop = ImageOps.fit(img, size, method=Image.Resampling.BILINEAR)
        backdrop = backdrop.filter(ImageFilter.GaussianBlur(radius=max(size) // 40))
        fit = ImageOps.contain(img, size, method=Image.Resampling.LANCZOS)
        backdrop.paste(fit, ((size[0] - fit.width) // 2, (size[1] - fit.height) // 2))
        backdrop.save(out, quality=95)
    return out


def _shots(images: list[Path]) -> list[tuple[dt.datetime, tuple[int, int], Path]]:
    return sorted(((taken, size, p) for p in images
                   for taken, size in [_image_info(p)]), key=lambda t: (t[0], t[2].name))


def _pick_shots(shots: list, limit: int, rng: random.Random) -> list:
    """At most ``limit`` shots: all of them when there are no more, else a random
    sample kept in capture order."""
    if len(shots) <= limit:
        return list(shots)
    keep = set(rng.sample(range(len(shots)), limit))
    return [s for i, s in enumerate(shots) if i in keep]


def _slideshow(shots: list[tuple[dt.datetime, tuple[int, int], Path]], size: tuple[int, int],
               fps: float, cfg: config.Config, slide_s: float, work: Path,
               label: str) -> render.Part | None:
    """The images as one silent video of ``slide_s`` seconds each; None without images."""
    if not shots:
        return None
    stills = work / f"{label}_stills"
    stills.mkdir(exist_ok=True)
    slides = [render.Part(kind="image", path=_still(p, size, stills / f"{i:03d}.jpg"),
                          duration_s=slide_s, has_audio=False)
              for i, (_, _, p) in enumerate(shots)]
    video = work / f"{label}.mp4"
    render.render(slides, size, fps, replace(cfg.render, transition="cut"), video)
    return render.asset_part(video, None)


def _footage_clips(cfg: config.Config, infos: list[probe.SourceInfo],
                   outro_s: float, overrides: dict[str, float]
                   ) -> tuple[list[list[render.Part]], list[dict]]:
    # One worker per source: the ink check is serial within a source, so
    # separate videos are the unit that runs in parallel.
    # A per-file --detect-prominence overrides the detector's threshold for that file.
    cfgs = [replace(cfg, detect=replace(cfg.detect, min_prominence_db=overrides[info.path.name]))
            if info.path.name in overrides else cfg for info in infos]
    workers = max(1, min(len(infos), MAX_JOBS, os.cpu_count() or 1))
    with ProcessPoolExecutor(max_workers=workers) as pool:
        analysed = list(pool.map(cli.analyse_source, cfgs, infos, [False] * len(infos)))
    per_source = []
    for info, data in zip(infos, analysed):
        labels = events.build_strokes(data["events"], data["new_ink"], cfg.strokes,
                                      data["synthetic"])
        per_source.append((labels.strokes, info.duration_s))
        print(f"{info.path.name}: {len(labels.strokes)} strokes, "
              f"ink reliable: {labels.ink_reliable}")
    tls = assign.timelines(per_source)
    crossfade = cfg.render.transition == "crossfade"
    # Each clip is footage + outro, so the length window counts the outro too.
    budget = assign.Budget(ending_s=outro_s, join_s=cfg.render.crossfade_s if crossfade else 0.0)
    result = assign.assign(tls, cfg.segment, cfg.videos, budget)
    if not result.clips:
        raise RuntimeError(f"no clip count reaches videos.min_total_s="
                           f"{cfg.videos.min_total_s} s (tried {result.tried}); adjust the YAML")
    print(f"{result.count} clips (relaxation level {result.level}); tried {result.tried}; "
          f"part pools {[round(x, 1) for x in result.pool_s]} s")
    clips, plan = [], []
    for clip in result.clips:
        print(f"clip {clip.clip + 1}: {clip.footage_s:.1f} s footage, "
              f"{len(clip.segments)} segments")
        plan.append({"clip": clip.clip + 1, "footage_s": round(clip.footage_s, 3),
                     "segments": [{"file": infos[s.source].path.name, "start_s": round(s.start_s, 3),
                                   "end_s": round(s.end_s, 3), "part": s.part, "level": s.level,
                                   "final": s.final} for s in clip.segments]})
        clips.append(_parts_of(infos, [(s.source, s.start_s, s.end_s) for s in clip.segments]))
    return clips, plan


def _parts_of(infos: list[probe.SourceInfo], segs: list[tuple[int, float, float]]
              ) -> list[render.Part]:
    return [render.Part(kind="segment", path=infos[i].path, duration_s=end - start, start_s=start,
                        display_size=infos[i].display_size, rotate=infos[i].rotate_filter,
                        has_audio=infos[i].has_audio, fade_audio=True) for i, start, end in segs]


def _render_chunk(job: tuple) -> None:
    """One cached segment chunk: cropped, scaled, no joins, no watermark."""
    seg_part, size, fps, render_cfg, out = job
    render.render([seg_part], size, fps, render_cfg, out)


def _clips_from_plan(plan: dict, infos: list[probe.SourceInfo]) -> list[list[render.Part]]:
    """The clips of a saved plan, with no detection or planning."""
    index = {info.path.name: i for i, info in enumerate(infos)}
    clips = []
    for clip in plan["clips"]:
        missing = {s["file"] for s in clip["segments"]} - set(index)
        if missing:
            raise RuntimeError(f"plan needs videos that are not in the folder: {sorted(missing)}")
        clips.append(_parts_of(infos, [(index[s["file"]], s["start_s"], s["end_s"])
                                       for s in clip["segments"]]))
    return clips


def _replace_outputs(out_root: Path, name: str, keep_only: list[Path] | None) -> None:
    """Delete the earlier outputs this run replaces. Without ``--only`` that is
    every clip of the name; with ``--only`` exactly the outputs being re-rendered,
    so the clips left out survive."""
    if keep_only is not None:
        for old in keep_only:
            old.unlink(missing_ok=True)
        return
    for pattern in (f"{name}_[0-9][0-9].mp4", f"{name}_[0-9][0-9]-*.mp4", f"{name}-*.mp4"):
        for old in out_root.glob(pattern):
            old.unlink()
    (out_root / f"{name}.mp4").unlink(missing_ok=True)


def _finish_clip(job: tuple) -> tuple[list[Path], float]:
    """Render one clip and, with intros, one overlaid file per language. Runs in a
    worker process; returns the finished files and the clip's length."""
    parts, size, fps, render_cfg, out, wm, intros, logo, outro_s, cue_job, base, cta_job = job
    if base is not None:
        if not base.is_file():
            render.render(parts, size, fps, render_cfg, base, watermark=wm)
        src = base
    else:
        render.render(parts, size, fps, render_cfg, out, watermark=wm)
        src = out
    duration = round(render.expected_duration(parts, render_cfg), 2)
    finals: list[Path] | None = None
    final_langs: list[str] = []
    if cue_job is not None:
        cue_set, anchors, langs = cue_job
        finals, final_langs = [], langs
        for lang in langs:
            final = out.with_name(f"{out.stem}-{lang}.mp4")
            cues.apply(cue_set, anchors, lang, src, final, outro_start_s=anchors["outro"])
            finals.append(final)
        if src is not out and out.exists():
            out.unlink()
    elif not intros:
        if src is not out:
            shutil.copyfile(src, out)  # the base is the final: a copy, no re-encode
    else:
        finals, final_langs = [], list(intros)
        for lang, svg in intros.items():
            final = out.with_name(f"{out.stem}-{lang}.mp4")
            overlay.add_intro(svg, logo, outro_s, src, final)
            finals.append(final)
        if src is not out and out.exists():
            out.unlink()
    if cta_job is not None:
        cta_set, anchors, cta_langs = cta_job
        if finals is None:
            # Plain run: the clip becomes one file per language and the plain one goes.
            finals = []
            for lang in cta_langs:
                final = out.with_name(f"{out.stem}-{lang}.mp4")
                cues.apply(cta_set, anchors, lang, out, final, outro_start_s=anchors["outro"])
                finals.append(final)
            out.unlink()
        else:
            for final, lang in zip(finals, final_langs):
                stamped = final.with_name(f"{final.stem}-cta.mp4")
                cues.apply(cta_set, anchors, lang, final, stamped,
                           outro_start_s=anchors["outro"])
                os.replace(stamped, final)  # same name, now with the CTA
    return (finals if finals is not None else [out]), duration


def process(folder: Path, cfg_path: Path, slide_s: float,
            overrides: dict[str, float], intros: dict[str, Path] | None = None,
            plan_path: Path | None = None, max_slides: int = MAX_SLIDES,
            n_jobs: int | None = None, cue_set: cues.CueSet | None = None,
            cue_langs: list[str] | None = None, only: set[int] | None = None,
            plan_only: bool = False, chunks_dir: Path | None = None,
            cta_set: cues.CueSet | None = None, intro_s: float = INTRO_SLIDE_S) -> Path:
    folder = folder.resolve()
    name = folder.name
    if cue_set is not None and intros:
        raise RuntimeError("--cues and --intro cannot be combined")
    cue_langs = cue_langs or (cue_set.langs if cue_set is not None else [])
    if cue_set is not None and not cue_langs:
        raise RuntimeError("the cue file has no language shared by all its cues")
    out_root = output_dir(folder)
    work = work_dir(folder)
    work.mkdir(parents=True, exist_ok=True)
    out_root.mkdir(parents=True, exist_ok=True)

    videos, images = _media(folder)
    if not videos and not images:
        raise RuntimeError(f"{folder}: no videos or images")
    cfg = _load_config(cfg_path, videos, work)
    logo = cfg.render.watermark
    if intros:  # the logo comes with the intro overlay, once the intro has gone
        cfg = replace(cfg, render=replace(cfg.render, watermark=None))
    infos = probe.order_sources(videos, cfg.render.rotate) if videos else []
    shots = _shots(images)
    intro_dir = folder / "intro"
    intro_shots = _shots(_media(intro_dir)[1]) if intro_dir.is_dir() else []

    # Video sets the frame like plotvid does; a photo-only folder gets a 9:16 phone frame.
    size = render.output_size([i.display_size for i in infos]) if infos else PHOTO_ONLY_SIZE
    fps = cfg.render.fps or (render.nice_fps(infos[0].fps) if infos else 30.0)
    outro = _outro(cfg, size, work)

    outro_part = render.asset_part(outro, cfg.outro.seconds)
    wm_png, wm_size = work / "watermark.png", None
    if cfg.render.watermark is not None:
        wm_size = render.watermark_image(cfg.render.watermark,
                                         round(size[0] * cfg.render.watermark_width_frac), wm_png)
    # The intro hold is the FULLY-VISIBLE time: the join crossfade eats the
    # crossfade_s tail of the last slide, so the slideshow renders it longer.
    xf = cfg.render.crossfade_s if cfg.render.transition == "crossfade" else 0.0
    intro_slide_s = intro_s + xf
    # The length window counts the intro, slideshow and outro too, since every clip has them.
    ending_s = (len(intro_shots) * intro_slide_s + outro_part.duration_s
                + min(len(shots), max_slides) * slide_s)
    if plan_path is not None:  # replay a saved plan: same segments, no detection
        saved = json.loads(plan_path.read_text())
        clips, plan = _clips_from_plan(saved, infos), saved["clips"]
    elif infos:
        clips, plan = _footage_clips(cfg, infos, ending_s, overrides)
    else:
        clips, plan = [[]], []
    unnumbered = len(plan) <= 1  # a one-clip plan keeps the plain <name>.mp4 output
    intro_part = _slideshow(intro_shots, size, fps, cfg, intro_slide_s, work, "intro")

    # Each clip closes with at most max_slides photos; with more photos every clip
    # gets its own random pick. A replayed plan reuses the pick it saved.
    rng = random.Random(cfg.videos.seed)
    by_name = {p.name: (t, sz, p) for t, sz, p in shots}
    picks = []
    for i in range(len(clips)):
        saved_names = plan[i].get("images") if i < len(plan) else None
        if saved_names is not None:
            missing = [n for n in saved_names if n not in by_name]
            if missing:
                raise RuntimeError(f"plan needs images that are not in the folder: {missing}")
            picks.append([by_name[n] for n in saved_names])
        else:
            picks.append(_pick_shots(shots, max_slides, rng))
    for i, pick in enumerate(picks):
        if i < len(plan):
            plan[i]["images"] = [p.name for _, _, p in pick]
    if only is not None:  # render a subset; the saved plan stays complete
        numbers = [c.get("clip", i + 1) for i, c in enumerate(plan)]
        keep = [i for i, n in enumerate(numbers) if n in only]
        if not keep:
            raise RuntimeError(f"--only {sorted(only)} matches no clip (plan has {numbers})")
        clips = [clips[i] for i in keep]
        plan = [plan[i] for i in keep]
        picks = [picks[i] for i in keep]
    chunks = None
    if chunks_dir is not None:
        # Every detected segment is rendered once (cropped, scaled, no watermark,
        # no joins) and cached here; the treatment variants then assemble the
        # final videos from these chunks with the same crossfades as a direct
        # render, so the raw sources are decoded only during chunk creation.
        chunks_dir.mkdir(parents=True, exist_ok=True)
        wanted = []
        for i, footage in enumerate(clips):
            number = plan[i].get("clip", i + 1) if i < len(plan) else i + 1
            for j, seg_part in enumerate(footage):
                key = json.dumps([seg_part.path.name, round(seg_part.start_s, 3),
                                  round(seg_part.start_s + seg_part.duration_s, 3)], sort_keys=True)
                tag = hashlib.md5(key.encode()).hexdigest()[:8]
                wanted.append((i, seg_part,
                               chunks_dir / f"chunk_{number:02d}{chr(97 + j)}-{tag}.mp4"))
        missing = [(sp, size, fps, replace(cfg.render, crf=min(cfg.render.crf, 16)), ch)
                   for _, sp, ch in wanted if not ch.is_file()]
        if missing:  # the same few workers serve every stage of the pipeline
            workers = max(1, min(len(missing), MAX_JOBS, os.cpu_count() or 1))
            with ProcessPoolExecutor(max_workers=workers) as pool:
                list(pool.map(_render_chunk, missing))
        chunks = [[] for _ in clips]
        for i, seg_part, chunk in wanted:
            chunks[i].append(replace(render.asset_part(chunk, None), fade_audio=True))
    slide_parts = {}  # identical picks share one slideshow render
    for pick in picks:
        key = tuple(p.name for _, _, p in pick)
        if key not in slide_parts:
            slide_parts[key] = _slideshow(pick, size, fps, cfg, slide_s, work,
                                          f"slideshow_{len(slide_parts) + 1:02d}")

    # Every clip is the intro, then footage, then the slideshow, then the outro.
    jobs = []
    only_paths: list[Path] = []  # with --only: exactly the outputs being re-rendered
    for i, footage in enumerate(clips):
        slide_part = slide_parts[tuple(p.name for _, _, p in picks[i])]
        shown = chunks[i] if chunks is not None else footage
        parts = [part for part in (intro_part, *shown, slide_part) if part is not None]
        parts.append(outro_part)
        number = plan[i].get("clip", i + 1) if i < len(plan) else i + 1
        out = out_root / (f"{name}.mp4" if unnumbered else f"{name}_{number:02d}.mp4")
        if only is not None:  # the run replaces only these clips and their language files
            only_paths.append(out)
            only_paths.extend(out_root.glob(f"{out.stem}-*.mp4"))
        # The logo runs over the whole clip except the outro, which carries its own.
        wm = None if wm_size is None else render.Watermark(
            wm_png, wm_size, render.expected_duration(parts, cfg.render) - outro_part.duration_s)
        base = None
        if chunks_dir is not None:
            # The joined chunk+slides+outro+watermark video is identical for every
            # variant of a clip: cache it so a re-run only re-encodes the overlay.
            # The durations are part of the identity: a changed intro hold, closing
            # slide length or outro length changes the joined video.
            key = json.dumps([plan[i]["segments"], plan[i].get("images"),
                              intro_part is not None, round(intro_slide_s, 3), slide_s,
                              round(outro_part.duration_s, 3)], sort_keys=True)
            tag = hashlib.md5(key.encode()).hexdigest()[:8]
            flavor = "intro" if intro_part is not None else "plain"
            base = chunks_dir / f"base_{number:02d}-{flavor}-{tag}.mp4"
        cue_job = None
        # Anchors of this clip, shared by the cue set and the CTA set.
        xf = cfg.render.crossfade_s if cfg.render.transition == "crossfade" else 0.0
        anchors = cues.timeline([p.duration_s for p in parts], xf, intro_part is not None,
                                len(shown), slide_part is not None, slide_s)
        if cue_set is not None:
            for lang in cue_langs:  # fail before any render when a cue breaks the rules
                cues.validate(cues.place(cue_set, anchors, lang), anchors["end"],
                              anchors["outro"], cue_set.min_gap_s)
            cue_job = (cue_set, anchors, cue_langs)
        cta_job = None
        if cta_set is not None:
            cta_langs = sorted(cta_set.langs)
            for lang in cta_langs:  # fail before any render when the CTA breaks the rules
                cues.validate(cues.place(cta_set, anchors, lang), anchors["end"],
                              anchors["outro"], cta_set.min_gap_s)
            cta_job = (cta_set, anchors, cta_langs)
        jobs.append((parts, size, fps, cfg.render, out, wm, intros or {}, logo,
                     outro_part.duration_s, cue_job, base, cta_job))
    if plan_path is None:  # a replay must not overwrite the plan it replays
        plan_file = out_root / f"{name}.plan.json"
        plan_file.write_text(json.dumps({
            "folder": str(folder), "seed": cfg.videos.seed, "parts": cfg.videos.parts,
            "images": [p.name for _, _, p in shots], "max_slides": max_slides,
            "intro_images": [p.name for _, _, p in intro_shots],
            "slide_s": slide_s, "clips": plan}, indent=2))
        print(f"plan -> {plan_file}")
    if plan_only:
        return out_root
    # Only now, after every cue check has passed, are earlier clips of this name replaced
    _replace_outputs(out_root, name, only_paths if only is not None else None)
    # Clips are independent ffmpeg runs, and one run uses few cores (the filter graph
    # is mostly serial), so render several at once.
    workers = max(1, min(len(jobs), n_jobs or MAX_JOBS, os.cpu_count() or 1))
    if workers == 1:
        results = [_finish_clip(j) for j in jobs]
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_finish_clip, jobs))
    outs = []
    for finals, duration in results:
        for final in finals:
            outs.append({"output": str(final), "duration_s": duration})
            print(f"{final.name}: {duration} s")

    summary = {
        "folder": str(folder),
        "videos": [str(i.path) for i in infos],
        "images": [{"file": str(p), "taken": t.isoformat()} for t, _, p in shots],
        "intro": [{"file": str(p), "taken": t.isoformat()} for t, _, p in intro_shots],
        "size": list(size), "fps": fps, "slide_s": slide_s, "outputs": outs,
    }
    (work / "summary.json").write_text(json.dumps(summary, indent=2))
    return out_root


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="plotvid.folder", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", type=Path, help="folder with videos and images")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                    help="plotvid YAML (default: the bundled folder.yaml)")
    ap.add_argument("--slide-s", type=float, default=3.0, help="seconds per image")
    ap.add_argument("--max-slides", type=int, default=MAX_SLIDES, metavar="N",
                    help="most photos shown at the end of a clip; with more, each clip "
                         "gets a random pick (default %(default)s)")
    ap.add_argument("--jobs", type=int, default=None, metavar="N",
                    help="clips rendered at the same time (default: %d)" % MAX_JOBS)
    ap.add_argument("--detect-prominence", action="append", default=[], metavar="FILE=DB",
                    help="pen-event threshold for one video file, e.g. BDMV.mov=3")
    ap.add_argument("--intro", action="append", default=[], metavar="LANG=SVG",
                    help="animated intro overlay (see plotvid.overlay) and fading logo; "
                         "repeat for more languages: one clip per language, named "
                         "<clip>-<LANG>.mp4, e.g. --intro hu=common/intro-hu.svg")
    ap.add_argument("--cues", type=Path, metavar="YAML",
                    help="timed text cues (see plotvid.cues), e.g. common/cues-ribbon.yaml: "
                         "one clip per language, named <clip>-<LANG>.mp4")
    ap.add_argument("--cue-lang", action="append", default=[], metavar="LANG",
                    help="language to render with --cues (repeatable; default: all in the file)")
    ap.add_argument("--cta", type=Path, metavar="YAML",
                    help="CTA cue overlay (see plotvid.cues) applied on top of the finished "
                         "clip, once per language: <clip>-<LANG>.mp4; coexists with --cues "
                         "and --intro")
    ap.add_argument("--intro-s", type=float, default=INTRO_SLIDE_S, metavar="S",
                    help="seconds per intro image, the hook hold (default %(default)s)")
    ap.add_argument("--plan", type=Path, metavar="JSON",
                    help="replay a saved <name>.plan.json: same segments, no detection or planning")
    ap.add_argument("--only", metavar="N,N,...",
                    help="render only these clip numbers (1-based, as in the plan); "
                         "the plan itself stays complete")
    ap.add_argument("--plan-only", action="store_true",
                    help="detect, plan and write <name>.plan.json without rendering")
    ap.add_argument("--chunks", type=Path, metavar="DIR",
                    help="cache each clip's joined footage here as body_<NN>.mp4 chunks; the "
                         "variants then assemble from these chunks instead of the raw sources")
    args = ap.parse_args(argv)
    only = None
    if args.only:
        try:
            only = {int(x) for x in args.only.split(",")}
        except ValueError:
            ap.error(f"--only needs comma-separated numbers, got {args.only!r}")
        if args.plan is None:
            ap.error("--only needs --plan (it filters a saved plan)")
    if args.plan_only and args.plan is not None:
        ap.error("--plan-only works on a fresh run, not with --plan")
    if args.plan is not None and not args.plan.is_file():
        ap.error(f"no such plan: {args.plan}")
    cue_set = None
    if args.cues is not None:
        if args.intro:
            ap.error("--cues and --intro cannot be combined")
        try:
            cue_set = cues.load(args.cues)
        except (cues.CueError, OSError, yaml.YAMLError) as exc:
            ap.error(str(exc))
        for lang in args.cue_lang:
            if lang not in cue_set.langs:
                ap.error(f"--cue-lang {lang!r}: the cue file has {cue_set.langs}")
    elif args.cue_lang:
        ap.error("--cue-lang needs --cues")
    cta_set = None
    if args.cta is not None:
        try:
            cta_set = cues.load(args.cta)
        except (cues.CueError, OSError, yaml.YAMLError) as exc:
            ap.error(str(exc))
    intros = {}
    for item in args.intro:
        lang, _, svg = item.partition("=")
        if not svg or not Path(svg).is_file():
            ap.error(f"--intro needs LANG=SVG with an existing file, got {item!r}")
        intros[lang] = Path(svg).resolve()
    overrides = {}
    for item in args.detect_prominence:
        name, _, db = item.partition("=")
        if not db:
            ap.error(f"--detect-prominence needs FILE=DB, got {item!r}")
        overrides[name] = float(db)

    if args.max_slides < 1:
        ap.error("--max-slides must be at least 1")
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            print(f"plotvid.folder: {tool} not found on PATH", file=sys.stderr)
            return 2
    try:
        chunks_dir = args.chunks.resolve() if args.chunks is not None else None
        out = process(args.folder, args.config, args.slide_s, overrides, intros, args.plan,
                      args.max_slides, args.jobs, cue_set, args.cue_lang, only,
                      args.plan_only, chunks_dir, cta_set, args.intro_s)
    except (RuntimeError, config.ConfigError, cues.CueError, OSError, ValueError,
            subprocess.CalledProcessError) as exc:
        print(f"plotvid.folder: {exc}", file=sys.stderr)
        return 1
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
