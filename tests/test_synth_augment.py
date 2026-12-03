"""Page augmentation: reproducibility, per-op smoke, geometry tracking, visibility accounting, profiles."""

import numpy as np
import pytest
from PIL import Image, ImageDraw

from dualpath.synth.augment import OPS, Field, augment_page, load_profiles, pick_dpi

W, H, DPI = 600, 780, 72
RECTS = [(60, 60, 200, 84), (330, 60, 520, 84), (60, 200, 140, 224), (400, 300, 540, 330),
         (60, 520, 260, 548), (320, 640, 440, 664)]
TAGS = ["identity", "identity", "value", "value", "value", "value"]


def page(rects=RECTS) -> Image.Image:
    im = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(im)
    for r in rects:
        d.rectangle([r[0], r[1], r[2] - 1, r[3] - 1], fill=0)
    return im


def fields(rects=RECTS, tags=TAGS) -> list[Field]:
    return [Field(r, t) for r, t in zip(rects, tags)]


def run(ops, seed=1, color="gray", **kw):
    return augment_page(page(), DPI, fields(), {"color": color, "ops": ops, **kw}, seed)


def shrunk_dark_fraction(res, i, shrink=0.25) -> float:
    q = np.array(res.quads[i], float)
    c = q.mean(axis=0)
    q = c + (q - c) * (1 - shrink)
    m = Image.new("L", res.image.size, 0)
    ImageDraw.Draw(m).polygon([tuple(p) for p in q], fill=255)
    inside = np.asarray(m) > 0
    gray = np.asarray(res.image.convert("L"))
    return float((gray[inside] < 110).mean())


def test_deterministic_and_seed_sensitive():
    ops = [{"op": "rotate", "degrees": [-3.0, 3.0]}, {"op": "gaussian_noise", "sigma": [3.0, 8.0]},
           {"op": "stamp"}, {"op": "jpeg", "quality": [40, 80]}, {"op": "uneven_illumination"}]
    a, b, c = run(ops, 5), run(ops, 5), run(ops, 6)
    assert a.image.tobytes() == b.image.tobytes()
    assert (a.rects, a.quads, a.visibility, a.ops, a.matrix) == (b.rects, b.quads, b.visibility, b.ops, b.matrix)
    assert a.image.tobytes() != c.image.tobytes()
    named = augment_page(page(), DPI, fields(), "poor_scan", 3)
    again = augment_page(page(), DPI, fields(), load_profiles()["poor_scan"], 3)
    assert named.image.tobytes() == again.image.tobytes()


@pytest.mark.parametrize("name", sorted(OPS))
def test_each_op_alone(name):
    res = run([{"op": name}], seed=2, color="rgb")
    assert res.image.mode == "RGB"
    assert [o["op"] for o in res.ops] == [name]
    assert len(res.rects) == len(res.quads) == len(res.visibility) == len(RECTS)
    for v in res.visibility:
        assert 0 <= v["visible"] <= 1


GEOMETRY = [
    {"op": "rotate", "degrees": [-6.0, 6.0]},
    {"op": "skew", "x": [-2.0, 2.0], "y": [-1.0, 1.0]},
    {"op": "perspective", "strength": [0.02, 0.06]},
    {"op": "stretch", "sx": [0.9, 1.1], "sy": [0.9, 1.1]},
    {"op": "orientation", "angle": 90},
    {"op": "resample", "scale": [0.6, 1.4]},
]


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("op", GEOMETRY, ids=lambda o: o["op"])
def test_geometry_tracks_boxes(op, seed):
    res = run([op], seed)
    assert res.rects and all(r is not None for r in res.rects)
    gray = np.asarray(res.image.convert("L"))
    for i, r in enumerate(res.rects):
        assert shrunk_dark_fraction(res, i) > 0.6, (op, seed, i)
        x0, y0, x1, y1 = (int(round(v)) for v in r)
        pad = 4
        sub = gray[max(0, y0 - pad):y1 + pad, max(0, x0 - pad):x1 + pad] < 110
        ys, xs = np.nonzero(sub)
        cx, cy = xs.mean() + max(0, x0 - pad), ys.mean() + max(0, y0 - pad)
        qc = np.array(res.quads[i]).mean(axis=0)
        assert abs(cx - qc[0]) < 2.5 and abs(cy - qc[1]) < 2.5
        assert x0 <= cx <= x1 and y0 <= cy <= y1
    assert all(v["visible"] == 1.0 and v["cause"] == "none" for v in res.visibility)


def test_geometry_combined_and_matrix_maps_corners():
    res = run(GEOMETRY, seed=3)
    M = np.array(res.matrix)
    for f, q in zip(fields(), res.quads):
        x0, y0, x1, y1 = f.rect
        for (x, y), (u, v) in zip([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], q):
            p = M @ [x, y, 1]
            assert abs(p[0] / p[2] - u) < 1e-2 and abs(p[1] / p[2] - v) < 1e-2
    assert res.dpi != DPI
    for i, r in enumerate(res.rects):
        if r is not None:
            assert shrunk_dark_fraction(res, i) > 0.6


def test_orientation_swaps_frame_and_boxes():
    res = run([{"op": "orientation", "angle": 90}])
    assert res.image.size == (H, W)
    x0, y0, x1, y1 = RECTS[0]
    assert res.rects[0] == pytest.approx((H - y1, x0, H - y0, x1), abs=0.01)


def test_translate_crop_half_field_leaves_frame():
    rect = (100, 100, 200, 140)
    im = page([rect])
    res = augment_page(im, DPI, [Field(rect)], {"color": "gray", "ops": [
        {"op": "translate_crop", "shift_x": -150 / W}]}, 1)
    assert res.visibility[0]["visible"] == pytest.approx(0.5, abs=0.01)
    assert res.visibility[0]["cause"] == "crop"
    assert res.rects[0] == pytest.approx((0, 100, 50, 140), abs=0.01)
    far = augment_page(im, DPI, [Field(rect)], {"color": "gray", "ops": [{"op": "translate_crop", "shift_x": -0.9}]}, 1)
    assert far.rects[0] is None and far.visibility[0] == {"visible": 0.0, "cause": "crop"}


def test_crop_margins_shrink_frame():
    res = run([{"op": "translate_crop", "crop": 0.1, "crop_sides": 2}], seed=4)
    assert res.image.size[0] < W or res.image.size[1] < H
    assert res.ops[0]["crop_px"]


def test_redaction_box():
    res = run([{"op": "redaction_box", "count": 2}], seed=1)
    red = set(res.ops[0]["fields"])
    assert red == {0, 1}
    for i, v in enumerate(res.visibility):
        if i in red:
            assert v["visible"] < 0.1 and v["cause"] == "redaction"
        else:
            assert v["visible"] >= 0.95 and v["cause"] == "none"


def test_redaction_skipped_without_identity_fields():
    res = augment_page(page(), DPI, [Field(r, "value") for r in RECTS], {"ops": [{"op": "redaction_box"}]}, 1)
    assert res.ops == []


def test_obstruction_and_stamp_report_causes():
    ob = run([{"op": "obstruction", "kind": "sticky", "size": 0.5, "over_field": 1.0}], seed=1)
    assert any(v["cause"] == "obstruction" and v["visible"] < 0.9 for v in ob.visibility)
    st = run([{"op": "stamp", "overlap": 1.0, "size_pt": 30.0}], seed=2)
    assert any(v["cause"] == "stamp" for v in st.visibility)
    for v in st.visibility:
        assert v["visible"] >= 0.3  # stamp ink is semi-transparent


def test_occluder_visibility_survives_geometry():
    ops = [{"op": "redaction_box", "count": 1}, {"op": "rotate", "degrees": 4.0}, {"op": "perspective", "strength": 0.03}]
    res = run(ops, seed=1)
    hit = res.ops[0]["fields"][0]
    assert res.visibility[hit]["visible"] < 0.15 and res.visibility[hit]["cause"] == "redaction"
    assert all(v["visible"] > 0.9 for i, v in enumerate(res.visibility) if i != hit)


PHOTOMETRIC = ["uneven_illumination", "shadow", "brightness_contrast", "gamma", "gaussian_blur", "motion_blur",
               "sharpen", "gaussian_noise", "speckle_noise", "grayscale", "threshold", "adaptive_threshold", "jpeg",
               "recompress", "faded_print", "background_discoloration", "photocopy"]


def test_photometric_only_leaves_geometry_and_visibility_alone():
    res = run([{"op": n} for n in PHOTOMETRIC], seed=3, color="rgb")
    assert res.image.size == (W, H)
    assert [tuple(r) for r in res.rects] == [tuple(float(v) for v in r) for r in RECTS]
    assert all(v == {"visible": 1.0, "cause": "none"} for v in res.visibility)
    assert np.allclose(res.matrix, np.eye(3))
    assert res.dpi == DPI


def test_tone_ops_binarize_and_modes():
    th = run([{"op": "threshold"}], color="gray")
    assert th.image.mode == "L" and set(np.unique(np.asarray(th.image))) <= {0, 255}
    ad = run([{"op": "adaptive_threshold"}], color="gray")
    assert set(np.unique(np.asarray(ad.image))) <= {0, 255}


def test_probability_zero_and_group():
    assert run([{"op": "rotate", "p": 0.0, "degrees": 5.0}]).ops == []
    fired = [len(run([{"op": "threshold", "group": "t"}, {"op": "adaptive_threshold", "group": "t"}], seed=s).ops) for s in range(4)]
    assert fired == [1, 1, 1, 1]
    with pytest.raises(ValueError):
        run([{"op": "no_such_op"}])


def test_stage_order_is_fixed_by_code():
    res = run([{"op": "jpeg"}, {"op": "gaussian_blur"}, {"op": "rotate", "degrees": 1.0}, {"op": "stamp"}], seed=1)
    assert [o["op"] for o in res.ops] == ["stamp", "rotate", "gaussian_blur", "jpeg"]


PROFILE_NAMES = ["digital", "clean_scan", "typical_scan", "poor_scan", "camera_capture", "stress_test"]


def test_profiles_load():
    profiles = load_profiles()
    assert list(profiles) == PROFILE_NAMES
    for name, p in profiles.items():
        assert p["description"] and p["color"] in ("gray", "rgb") and p["dpi"]
        for op in p["ops"]:
            assert op["op"] in OPS and 0 <= op.get("p", 1) <= 1
    assert profiles["digital"]["ops"] == []
    assert pick_dpi("clean_scan", 1) == 300 and pick_dpi("stress_test", 2) in (100, 150)


@pytest.mark.parametrize("name", PROFILE_NAMES)
def test_profile_runs_on_page_with_fields(name):
    prof = load_profiles()[name]
    n_ops = []
    for seed in range(8):
        res = augment_page(page(), DPI, fields(), name, seed)
        assert res.image.mode == ("L" if prof["color"] == "gray" else "RGB")
        assert len(res.rects) == len(RECTS)
        n_ops.append(len(res.ops))
        for r, q, v in zip(res.rects, res.quads, res.visibility):
            assert 0 <= v["visible"] <= 1
            if r is None:
                assert v["visible"] == 0
            else:
                assert r[0] < r[2] and r[1] < r[3]
        names = [o["op"] for o in res.ops]
        assert len(names) < len(prof["ops"]) or not prof["ops"]
    if name == "digital":
        assert max(n_ops) == 0


def test_camera_capture_always_has_perspective_and_jpeg():
    for seed in range(4):
        names = [o["op"] for o in augment_page(page(), DPI, fields(), "camera_capture", seed).ops]
        assert "perspective" in names and "jpeg" in names
