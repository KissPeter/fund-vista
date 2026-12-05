"""Text cues: rules, timeline, pill SVG. No ffmpeg."""

from __future__ import annotations

from pathlib import Path

import pytest

from plotvid import cues

COMMON = Path(__file__).resolve().parent.parent / "common"


def _cue(id_, anchor, offset, dur, style="label"):
    return cues.Cue(id_, style, anchor, offset, dur, {"en": "x", "hu": "y"})


def test_bundled_cue_files_load_with_both_languages():
    for name in ("cues-ribbon.yaml", "cues-ribbon-screen.yaml"):
        cs = cues.load(COMMON / name)
        assert cs.langs == ["en", "hu"]


def test_timeline_of_a_ribbon_clip():
    # intro 2, three footage parts, slideshow 6, outro 2.5; 0.5 s crossfades
    anchors = cues.timeline([2.0, 13.0, 12.0, 13.0, 6.0, 2.5], 0.5, True, 3, True, 3.0)
    assert anchors["start"] == 0.0
    assert anchors["footage:0"] == 1.5
    assert anchors["footage:1"] == pytest.approx(14.0)
    assert anchors["footage:2"] == pytest.approx(25.5)
    assert anchors["slides_last"] == pytest.approx(41.0)  # slideshow starts at 38, lasts 6, last photo 3 s
    assert anchors["outro"] == pytest.approx(sum([2.0, 13.0, 12.0, 13.0, 6.0]) - 5 * 0.5)
    assert anchors["end"] == pytest.approx(sum([2.0, 13.0, 12.0, 13.0, 6.0, 2.5]) - 5 * 0.5)


@pytest.mark.parametrize("lang", ["en", "hu"])
def test_ribbon_cues_fit_a_typical_clip(lang):
    cs = cues.load(COMMON / "cues-ribbon.yaml")
    for footage in ([13.7, 11.4, 13.5], [10.9, 11.8, 11.8], [13.7, 13.7, 13.7]):
        durs = [2.0, *footage, 6.0, 2.5]
        anchors = cues.timeline(durs, 0.5, True, 3, True, 3.0)
        placed = cues.place(cs, anchors, lang)
        cues.validate(placed, anchors["end"], anchors["outro"], cs.min_gap_s)
        shown = sum(p.end_s - p.start_s for p in placed)
        assert shown / anchors["end"] < 0.25


def test_screen_cues_fit_the_recording():
    cs = cues.load(COMMON / "cues-ribbon-screen.yaml")
    placed = cues.place(cs, {"start": 0.0, "end": 8.14}, "hu")
    cues.validate(placed, 8.14, None, cs.min_gap_s)
    assert sum(p.end_s - p.start_s for p in placed) / 8.14 <= 0.5


def test_too_much_text_is_rejected():
    placed = [cues.Placed(_cue("a", "start", 1, 3), 1.0, 4.0), cues.Placed(_cue("b", "start", 9, 3), 9.0, 12.0)]
    with pytest.raises(cues.CueError, match="more than 50%"):
        cues.validate(placed, 10.0, None)


def test_close_cues_early_start_and_outro_overlap_are_rejected():
    close = [cues.Placed(_cue("a", "start", 1, 2), 1.0, 3.0), cues.Placed(_cue("b", "start", 4, 2), 4.0, 6.0)]
    with pytest.raises(cues.CueError, match="apart"):
        cues.validate(close, 60.0, None)
    with pytest.raises(cues.CueError, match="before 0.3"):
        cues.validate([cues.Placed(_cue("a", "start", 0, 2), 0.1, 2.1)], 60.0, None)
    with pytest.raises(cues.CueError, match="inside the outro"):
        cues.validate([cues.Placed(_cue("a", "start", 0, 2), 50.0, 52.0)], 60.0, 51.0)


def test_missing_language_or_anchor_is_an_error():
    cs = cues.CueSet((_cue("a", "footage:5", 0, 2),))
    with pytest.raises(cues.CueError, match="no anchor"):
        cues.place(cs, {"start": 0.0}, "en")
    with pytest.raises(cues.CueError, match="no text for language"):
        cues.place(cues.CueSet((_cue("a", "start", 1, 2),)), {"start": 0.0}, "de")


def test_bad_cue_file(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("cues:\n  - {style: nope, anchor: start, dur_s: 2, text: {en: x}}\n")
    with pytest.raises(cues.CueError, match="unknown style"):
        cues.load(bad)
    bad.write_text("cues:\n  - {style: hook, anchor: middle, dur_s: 2, text: {en: x}}\n")
    with pytest.raises(cues.CueError, match="unknown anchor"):
        cues.load(bad)


def test_cue_svg_is_centred_escaped_and_in_the_safe_zone():
    svg = cues.cue_svg("hook", "Hat toll & <egy> szalag")
    assert "&amp;" in svg and "&lt;egy&gt;" in svg
    assert svg.count('fill="#') >= 8  # pill, text and the six pen rules
    for name, st in cues.STYLES.items():
        for lines in (1, 2):  # a long text wraps to two lines and the pill grows
            h = cues.pill_height(name, lines)
            assert 270 < st.y - h / 2 and st.y + h / 2 < 1300, (name, lines)
        assert st.y < 640 or name.startswith("screen"), name


def test_pill_never_exceeds_the_margins():
    svg = cues.cue_svg("hook", "x" * 200)
    import re
    x, w = map(float, re.search(r'<rect x="([\d.]+)" y="[\d.]+" width="([\d.]+)"', svg).groups())
    assert x >= 60 and x + w <= 1020


def test_long_cue_text_wraps_to_two_lines_inside_the_pill():
    import re
    for cs in ("cues-ribbon.yaml", "cues-ribbon-screen.yaml"):
        for cue in cues.load(COMMON / cs).cues:
            for text in cue.text.values():
                lines = cues.wrap(text, cues.STYLES[cue.style].font_px)
                assert len(lines) <= 2 and " ".join(lines) == text
                svg = cues.cue_svg(cue.style, text)
                assert svg.count("<text") == len(lines)
                x, w = map(float, re.search(r'<rect x="([\d.]+)" y="[\d.]+" width="([\d.]+)"', svg).groups())
                assert x >= 60 and x + w <= 1020
    assert cues.wrap("Short", 64) == ["Short"]
    assert len(cues.wrap("Itt fonódik át mind a hat szál", 64)) in (1, 2)


def test_bad_numbers_and_oversized_text_are_cue_errors(tmp_path):
    f = tmp_path / "c.yaml"
    base = "cues:\n  - {style: label, anchor: start, offset_s: %s, dur_s: 2, text: {en: %s}}\n"
    f.write_text(base % (".nan", "x"))
    with pytest.raises(cues.CueError, match="finite"):
        cues.load(f)
    f.write_text(base % ("1", "x" * 90))
    with pytest.raises(cues.CueError, match="too long"):
        cues.load(f)
    f.write_text("min_gap_s: soon\ncues:\n  - {style: label, anchor: start, dur_s: 2, text: {en: x}}\n")
    with pytest.raises(cues.CueError, match="min_gap_s"):
        cues.load(f)
    f.write_text("cues:\n  - {style: [a], anchor: start, dur_s: 2, text: {en: x}}\n")
    with pytest.raises(cues.CueError):
        cues.load(f)


def test_plot_template_loads_and_fits_a_typical_clip():
    cs = cues.load(COMMON / "cues-plot.yaml")
    assert [c.id for c in cs.cues] == ["hook", "label-1", "label-2", "cta"]
    anchors = cues.timeline([2.0, 8.0, 8.0, 8.0, 6.0, 2.5], 0.5, True, 3, True, 3.0)
    for lang in ("en", "hu"):
        cues.validate(cues.place(cs, anchors, lang), anchors["end"], anchors["outro"], cs.min_gap_s)


def test_with_texts_replaces_every_text_and_checks_ids_and_fit():
    cs = cues.load(COMMON / "cues-plot.yaml")
    ok = {c.id: {"en": f"E {c.id}", "hu": f"H {c.id}"} for c in cs.cues}
    new = cues.with_texts(cs, ok)
    assert new.cues[0].text == {"en": "E hook", "hu": "H hook"} and new.cues[0].anchor == "start"
    with pytest.raises(cues.CueError, match="exactly the cue ids"):
        cues.with_texts(cs, {"hook": ok["hook"]})
    with pytest.raises(cues.CueError, match="too long"):
        cues.with_texts(cs, {**ok, "hook": {"en": "x" * 90, "hu": "y"}})
    with pytest.raises(cues.CueError, match="mapping"):
        cues.with_texts(cs, {**ok, "cta": "plain"})


def test_footage_share_anchor_fits_short_clips():
    cs = cues.load(COMMON / "cues-plot.yaml")
    # a jet clip: intro 2 s, four 6.5 s segments, three photos of 3 s, outro 2.5 s
    durs = [2.0, 6.5, 6.5, 6.5, 6.5, 9.0, 2.5]
    anchors = cues.timeline(durs, 0.5, True, 4, True, 3.0)
    assert anchors["footage_end"] == pytest.approx(anchors["footage:3"] + 6.5 - 0.5)
    for lang in ("en", "hu"):
        placed = cues.place(cs, anchors, lang)
        cues.validate(placed, anchors["end"], anchors["outro"], cs.min_gap_s)
    for bad in ("footage@0", "footage@1", "footage@x"):
        assert not cues._valid_anchor(bad)
    assert cues._valid_anchor("footage@0.5")
    with pytest.raises(cues.CueError, match="no footage"):
        cues.place(cs, {"start": 0.0, "end": 8.0}, "en")
