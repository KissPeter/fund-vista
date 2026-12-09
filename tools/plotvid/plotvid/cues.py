"""Timed text cues on a finished 9:16 clip: hook, step labels, call to action.

A cue file (YAML) lists a few cues. Each one is anchored to a point of the clip
(``start``, ``footage:N``, ``slides_last``, ``outro``, ``end``), shown for a
fixed time with a short fade, and has its text per language. Between cues there is
no text: ``validate`` fails a clip that shows text for more than half of its length,
puts cues closer than ``min_gap_s``, starts one before ``MIN_START_S`` or lets one
run into the outro card.

Each cue is one static pill rendered with librsvg, faded in and out by ffmpeg, so
the motion never competes with the plotter. Positions are defined for a 1080x1920
canvas and scale with the clip width. Design: ``docs/ribbon-video-overlay-design.md``
in the shop repository.
"""

from __future__ import annotations

import json
import math
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

import yaml

CANVAS_W, CANVAS_H = 1080, 1920
FADE_S = 0.25
MIN_START_S = 0.3
MAX_SHOWN_SHARE = 0.5
DEFAULT_MIN_GAP_S = 3.0

PILL = "#000000"
PILL_OPACITY = 0.9
PEN_COLOURS = ("#f2c400", "#e03a3a", "#2f6fd6", "#2e9e57", "#8e44ad", "#e86aa8")
TEXT = "#ffd23f"  # yellow on black: the strongest contrast over both the dark plotter and white paper
MAX_PILL_W = 960
LINE_SPACING = 1.15


@dataclass(frozen=True)
class Style:
    font_px: int
    height: int
    y: int  # pill centre on the 1080x1920 canvas
    rule: bool  # six-pen colour rule under the text
    text: str


STYLES: dict[str, Style] = {
    # Plot videos: hook and CTA upper-middle, labels at the upper-third anchor.
    "hook": Style(88, 170, 420, True, TEXT),
    "label": Style(64, 112, 570, False, TEXT),
    "cta": Style(72, 150, 420, True, TEXT),
    # The CTA endcard over the outro card: bigger text, a touch lower than the hook.
    "endcard": Style(76, 160, 520, True, TEXT),
    # Screen recording of the shop: one step below the tab bar.
    "screen_hook": Style(72, 130, 490, True, TEXT),
    "screen_label": Style(62, 110, 490, False, TEXT),
}

ANCHOR_FIXED = ("start", "end", "outro", "slides_last")


class CueError(ValueError):
    pass


@dataclass(frozen=True)
class Cue:
    id: str
    style: str
    anchor: str
    offset_s: float
    dur_s: float
    text: dict[str, str]
    over_outro: bool = False  # designed to sit over the outro card (the CTA endcard)


@dataclass(frozen=True)
class CueSet:
    cues: tuple[Cue, ...]
    min_gap_s: float = DEFAULT_MIN_GAP_S

    @property
    def langs(self) -> list[str]:
        return sorted(set.intersection(*(set(c.text) for c in self.cues)))


def _valid_anchor(anchor: str) -> bool:
    if anchor in ANCHOR_FIXED:
        return True
    head, _, tail = anchor.partition(":")
    return head == "footage" and tail.isdigit()


def load(path: Path) -> CueSet:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("cues"), list) or not data["cues"]:
        raise CueError(f"{path}: needs a non-empty 'cues' list")
    cues = []
    for i, raw in enumerate(data["cues"]):
        try:
            cue = Cue(id=str(raw.get("id", f"cue{i + 1}")), style=str(raw["style"]),
                      anchor=str(raw["anchor"]), offset_s=float(raw.get("offset_s", 0.0)),
                      dur_s=float(raw["dur_s"]),
                      text={str(k): str(v) for k, v in raw["text"].items()},
                      over_outro=bool(raw.get("over_outro", False)))
        except (KeyError, AttributeError, TypeError, ValueError) as exc:
            raise CueError(f"{path}: cue {i + 1} is malformed: {exc!r}") from exc
        if not (math.isfinite(cue.offset_s) and math.isfinite(cue.dur_s)):
            raise CueError(f"{path}: cue {cue.id}: offset_s and dur_s must be finite numbers")
        if cue.style not in STYLES:
            raise CueError(f"{path}: cue {cue.id}: unknown style {cue.style!r}, use {sorted(STYLES)}")
        if not _valid_anchor(cue.anchor):
            raise CueError(f"{path}: cue {cue.id}: unknown anchor {cue.anchor!r}")
        if cue.dur_s <= 2 * FADE_S:
            raise CueError(f"{path}: cue {cue.id}: dur_s must exceed {2 * FADE_S} s")
        if not cue.text:
            raise CueError(f"{path}: cue {cue.id}: no text")
        for lang, text in cue.text.items():  # wrap to at most 4 lines; the pill/font scales to fit
            lines = wrap(text, STYLES[cue.style].font_px)
            if len(lines) > 4:
                raise CueError(f"{path}: cue {cue.id} ({lang}): text is too long for the pill (more than 4 lines)")
            widest = max(_text_width(t, STYLES[cue.style].font_px) for t in lines)
            if widest + 90 > MAX_PILL_W and (MAX_PILL_W - 90) / widest < 0.5:
                # unbreakable or far too long: scaling would make the font unreadable
                raise CueError(f"{path}: cue {cue.id} ({lang}): text is too long for the pill "
                               f"(the font would shrink below half size)")
        cues.append(cue)
    try:
        gap = float(data.get("min_gap_s", DEFAULT_MIN_GAP_S))
    except (TypeError, ValueError) as exc:
        raise CueError(f"{path}: min_gap_s must be a number") from exc
    if not math.isfinite(gap) or gap < 0:
        raise CueError(f"{path}: min_gap_s must be a finite number, 0 or more")
    return CueSet(tuple(cues), gap)


@dataclass(frozen=True)
class Placed:
    cue: Cue
    start_s: float
    end_s: float


def timeline(durations: list[float], crossfade_s: float, intro: bool, n_footage: int,
             has_slides: bool, slide_s: float) -> dict[str, float]:
    """Anchor times of a folder clip made of ``[intro?] footage... [slides?] outro``
    parts of the given lengths, joined with ``crossfade_s`` overlaps."""
    starts = [sum(durations[:k]) - k * crossfade_s for k in range(len(durations))]
    total = sum(durations) - crossfade_s * (len(durations) - 1)
    first = 1 if intro else 0
    out = {"start": 0.0, "end": total, "outro": starts[-1]}
    for i in range(n_footage):
        out[f"footage:{i}"] = starts[first + i]
    if has_slides:
        k = first + n_footage
        out["slides_last"] = starts[k] + durations[k] - slide_s
    return out


def place(cueset: CueSet, anchors: dict[str, float], lang: str) -> list[Placed]:
    placed = []
    for cue in cueset.cues:
        if lang not in cue.text:
            raise CueError(f"cue {cue.id} has no text for language {lang!r}")
        if cue.anchor not in anchors:
            raise CueError(f"cue {cue.id}: this clip has no anchor {cue.anchor!r}")
        start = anchors[cue.anchor] + cue.offset_s
        placed.append(Placed(cue, start, start + cue.dur_s))
    return sorted(placed, key=lambda p: p.start_s)


def validate(placed: list[Placed], total_s: float, outro_start_s: float | None,
             min_gap_s: float = DEFAULT_MIN_GAP_S) -> None:
    """Raise CueError unless the cues keep the rules in the module docstring."""
    problems = []
    shown = sum(p.end_s - p.start_s for p in placed)
    if shown > MAX_SHOWN_SHARE * total_s:
        problems.append(f"text is on screen {shown:.1f} s of {total_s:.1f} s "
                        f"(more than {MAX_SHOWN_SHARE:.0%})")
    for p in placed:
        if p.start_s < MIN_START_S:
            problems.append(f"{p.cue.id} starts at {p.start_s:.2f} s, before {MIN_START_S} s")
        if p.end_s > total_s:
            problems.append(f"{p.cue.id} ends at {p.end_s:.2f} s, after the clip ({total_s:.2f} s)")
        if outro_start_s is not None and p.end_s > outro_start_s and not p.cue.over_outro:
            problems.append(f"{p.cue.id} ends at {p.end_s:.2f} s, inside the outro "
                            f"(from {outro_start_s:.2f} s)")
    for a, b in zip(placed, placed[1:]):
        if b.start_s - a.end_s < min_gap_s:
            problems.append(f"{a.cue.id} and {b.cue.id} are {b.start_s - a.end_s:.2f} s apart "
                            f"(least {min_gap_s} s)")
    if problems:
        raise CueError("; ".join(problems))


_FONTS = ("/System/Library/Fonts/Helvetica.ttc", "/Library/Fonts/Arial Bold.ttf",
          "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")


def _text_width(text: str, px: int) -> float:
    """Text width at ``px``, measured with a bold system font when there is one,
    else estimated. It only sizes the pill; the SVG text is centred."""
    try:
        from PIL import ImageFont
        for font in _FONTS:
            if Path(font).is_file():
                index = 1 if font.endswith(".ttc") else 0
                return ImageFont.truetype(font, 40, index=index).getlength(text) * px / 40
    except (ImportError, OSError):
        pass
    return 0.6 * px * len(text)


def wrap(text: str, px: int, max_chars: int = 30, max_lines: int = 4) -> list[str]:
    """Wrap ``text`` into 1..max_lines lines, breaking at whitespace after ~max_chars.
    A ``\\n`` in the text forces a line break; every part is wrapped on its own."""
    lines: list[str] = []
    for part in text.split("\n"):
        if _text_width(part, px) + 90 <= MAX_PILL_W:
            lines.append(part)
            continue
        words = part.split()
        if not words:
            lines.append(part)
            continue
        cur: list[str] = []
        cur_len = 0
        for w in words:
            add = len(w) + (1 if cur else 0)
            if cur and cur_len >= max_chars and len(lines) < max_lines - 1:
                lines.append(" ".join(cur))
                cur = [w]
                cur_len = len(w)
            else:
                cur.append(w)
                cur_len += add
        if cur:
            lines.append(" ".join(cur))
    # If still over max_lines (shouldn't happen), pack remainder into last line.
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [" ".join(lines[max_lines - 1 :])]
    return lines


def pill_height(style_name: str, lines: int) -> float:
    st = STYLES[style_name]
    return st.height + (lines - 1) * st.font_px * LINE_SPACING


def cue_svg(style_name: str, text: str, y: int | None = None) -> str:
    """A transparent 1080x1920 SVG with one cue: a black pill, centred yellow text
    (two lines when it is long), and for hook and CTA a six-pen colour rule."""
    st = STYLES[style_name]
    cy = st.y if y is None else y
    lines = wrap(text, st.font_px)
    max_line_w = max(_text_width(t, st.font_px) for t in lines)
    scale = 1.0
    if max_line_w + 90 > MAX_PILL_W:
        scale = (MAX_PILL_W - 90) / max(1.0, max_line_w)
    font_px = st.font_px * scale
    step = font_px * LINE_SPACING
    height = st.height * scale + (len(lines) - 1) * step
    width = min(max_line_w * scale + 90, MAX_PILL_W)
    x = CANVAS_W / 2 - width / 2
    rule = ""
    if st.rule:
        seg = (width - 120) / len(PEN_COLOURS)
        ry = cy + height / 2 - 24 * scale
        rule = "".join(f'<rect x="{x + 60 + i * seg:.1f}" y="{ry:.1f}" width="{seg - 6:.1f}" '
                       f'height="{max(4, 8 * scale):.1f}" rx="4" fill="{c}"/>' for i, c in enumerate(PEN_COLOURS))
    first = cy - (len(lines) - 1) * step / 2 + font_px * 0.35 - (12 * scale if st.rule else 0)
    body = "".join(
        f'<text x="{CANVAS_W / 2}" y="{first + k * step:.1f}" text-anchor="middle" '
        f'font-family="Inter Tight, Helvetica Neue, Arial, sans-serif" font-weight="700" '
        f'font-size="{font_px:.1f}" fill="{st.text}">{escape(line)}</text>'
        for k, line in enumerate(lines))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {CANVAS_W} {CANVAS_H}" '
            f'width="{CANVAS_W}" height="{CANVAS_H}">'
            f'<rect x="{x:.1f}" y="{cy - height / 2:.1f}" width="{width:.1f}" height="{height:.1f}" '
            f'rx="{min(height / 2.6, 44):.1f}" fill="{PILL}" fill-opacity="{PILL_OPACITY}"/>'
            f'{rule}{body}</svg>')


def _probe(src: Path) -> tuple[int, int, float, float]:
    info = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height,r_frame_rate:format=duration", "-of", "json", str(src)]))
    num, den = map(int, info["streams"][0]["r_frame_rate"].split("/"))
    return (info["streams"][0]["width"], info["streams"][0]["height"], num / den,
            float(info["format"]["duration"]))


def apply(cueset: CueSet, anchors: dict[str, float], lang: str, src: Path, dst: Path,
          outro_start_s: float | None = None) -> Path:
    """``src`` with the cues of ``lang`` overlaid, written to ``dst``; audio is copied.
    ``anchors`` are the clip's anchor times (see ``timeline``), ``outro_start_s`` the
    outro card's start, if any."""
    width, height, fps, duration = _probe(src)
    if abs(width / height - CANVAS_W / CANVAS_H) > 0.01:
        raise CueError(f"{src.name} is {width}x{height}: cue positions are defined for 9:16")
    placed = place(cueset, anchors, lang)
    validate(placed, duration, outro_start_s, cueset.min_gap_s)
    with tempfile.TemporaryDirectory(prefix="plotvid_cues_") as tmp_name:
        tmp = Path(tmp_name)
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src)]
        chain, last = [], "0:v"
        for i, p in enumerate(placed):
            svg, png = tmp / f"c{i}.svg", tmp / f"c{i}.png"
            svg.write_text(cue_svg(p.cue.style, p.cue.text[lang]), encoding="utf-8")
            subprocess.run(["rsvg-convert", "-w", str(width), "-f", "png", "-o", str(png), str(svg)],
                           check=True)
            cmd += ["-loop", "1", "-framerate", f"{fps}", "-t", f"{duration:.3f}", "-i", str(png)]
            chain.append(f"[{i + 1}:v]format=rgba,fade=t=in:st={p.start_s:.3f}:d={FADE_S}:alpha=1,"
                         f"fade=t=out:st={p.end_s - FADE_S:.3f}:d={FADE_S}:alpha=1[c{i}]")
            out = f"v{i}"
            chain.append(f"[{last}][c{i}]overlay=enable='between(t,{p.start_s:.3f},{p.end_s:.3f})'"
                         f":format=auto[{out}]")
            last = out
        cmd += ["-filter_complex", ";".join(chain), "-map", f"[{last}]", "-map", "0:a?",
                "-c:v", "libx264", "-crf", "20", "-preset", "medium", "-pix_fmt", "yuv420p",
                "-c:a", "copy", str(dst)]
        subprocess.run(cmd, check=True)
    return dst


def main(argv: list[str] | None = None) -> int:
    """Cue a finished clip: ``python -m plotvid.cues CUES.yaml IN.mp4 OUT.mp4 --lang hu``.
    Only the anchors ``start`` and ``end`` exist for a clip not made by plotvid-folder."""
    import argparse
    import sys

    ap = argparse.ArgumentParser(prog="plotvid.cues", description=main.__doc__)
    ap.add_argument("cues", type=Path)
    ap.add_argument("src", type=Path)
    ap.add_argument("dst", type=Path)
    ap.add_argument("--lang", required=True)
    args = ap.parse_args(argv)
    try:
        cueset = load(args.cues)
        duration = _probe(args.src)[3]
        apply(cueset, {"start": 0.0, "end": duration}, args.lang, args.src, args.dst)
    except (CueError, OSError, subprocess.CalledProcessError, yaml.YAMLError, KeyError,
            IndexError) as exc:
        print(f"plotvid.cues: {exc}", file=sys.stderr)
        return 1
    print(f"-> {args.dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
