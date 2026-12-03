"""Page-image degradation pipeline with ground-truth box tracking.

`augment_page(image, dpi, fields, profile, seed)` takes a clean page raster plus the ground-truth boxes on it and
returns a degraded raster, where every box ends up in the output, and how much of each box is still visible.

Data shapes
  Field   one ground-truth box (pixel coords of the input image) and a tag.
  profile {"color": "gray"|"rgb", "background": "white"|"dark"|"mixed", "ops": [{"op", "p", **params}]}; see profiles.yaml.
          A param is a scalar (fixed), [lo, hi] (uniform; randint when both are ints, so write floats for
          continuous ranges) or {"choice": [...]}. An op may carry "group": at most one op per group fires.
  Result  image, per-field rect / quad / visibility, applied ops (with the parameters actually sampled), effective
          dpi and the composite 3x3 input->output homography.

Stages run in a fixed order whatever the order in the profile:
  1 page artifacts (page coordinates; stage-1 occluders feed the occlusion maps)
  2 geometry (one homography, one bicubic resample)
  3 illumination  4 optics  5 sensor  6 tone  7 compression / scanner edge
Visibility is computed in output space from the warped occlusion maps and the analytic out-of-frame area.
"""

from __future__ import annotations

import io
import math
import random
from dataclasses import dataclass, field as dc_field
from functools import lru_cache
from pathlib import Path

import matplotlib
import numpy as np
import yaml
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

MPL_FONTS = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
HAND_FONTS = ["DejaVuSans-Oblique.ttf", "DejaVuSerif-Italic.ttf", "DejaVuSansMono-Oblique.ttf"]
PROFILES_PATH = Path(__file__).with_name("profiles.yaml")
INKS = {"blue": (25, 45, 165), "black": (35, 35, 40), "red": (185, 35, 40), "green": (30, 115, 70)}
STAMP_INKS = {"red": (200, 30, 40), "blue": (35, 55, 175)}
NOTES = ["ok", "OK", "verified", "see counselor", "rec'd", "need sig.", "??", "per phone call", "checked",
         "pending", "resubmit", "approved", "no GPA", "call home", "3/14 JM", "copy to file"]
STAMPS = ["RECEIVED", "COPY", "FILED", "PROCESSED", "OFFICE COPY", "FAXED"]
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


@dataclass
class Field:
    rect: tuple[float, float, float, float]  # x0, y0, x1, y1 in pixels of the input image
    tag: str = ""  # "identity" fields are eligible for random redaction


@dataclass
class Result:
    image: Image.Image  # mode "L" or "RGB"
    rects: list[tuple | None]  # per field: axis-aligned box in output pixels, clipped; None when fully outside
    quads: list[list[tuple] | None]  # per field: transformed corners (tl, tr, br, bl), unclipped
    visibility: list[dict]  # per field: {"visible": 0..1, "cause": ...}
    ops: list[dict]  # applied ops in execution order, with sampled parameters
    dpi: float
    matrix: list[list[float]]  # 3x3 homography, input px -> output px


def load_profiles(path=None) -> dict:
    with open(path or PROFILES_PATH) as f:
        return yaml.safe_load(f)


def pick_dpi(profile: dict | str, seed: int) -> float:
    """Raster dpi for the dataset builder to render the PDF at: one of the profile's `dpi` choices."""
    prof = _resolve(profile)
    return random.Random(seed ^ 0x5EED).choice(list(prof.get("dpi", [200])))


# ----------------------------------------------------------------------------------------------- context


class _Ctx:
    def __init__(self, a: np.ndarray, dpi: float, fields: list[Field], rng: random.Random,
                 nrng: np.random.Generator):
        self.a = a  # uint8 HxWx3 (or HxW once gray)
        h, w = a.shape[:2]
        self.occ = np.zeros((h, w), np.float32)
        self.cause = np.zeros((h, w), np.uint8)
        self.causes = ["none"]
        self.fields, self.rng, self.nrng = fields, rng, nrng
        self.dpi = dpi
        self.M = np.eye(3)
        self.size = (w, h)
        self.fill = (255, 255, 255)

    @property
    def pt(self) -> float:  # pixels per typographic point at the current effective dpi
        return self.dpi / 72

    def cid(self, name: str) -> int:
        if name not in self.causes:
            self.causes.append(name)
        return self.causes.index(name)

    def compose(self, M: np.ndarray, size: tuple[int, int] | None = None) -> None:
        self.M = M @ self.M
        if size:
            self.size = (max(8, int(size[0])), max(8, int(size[1])))

    def occlude(self, x0: int, y0: int, amount: np.ndarray, cause: str) -> None:
        r = _region(self.a, x0, y0, amount.shape[1], amount.shape[0])
        if r is None:
            return
        ps, ls = r
        amt = amount[ls]
        old = self.occ[ps]
        win = amt > old
        self.cause[ps][win] = self.cid(cause)
        self.occ[ps] = 1 - (1 - old) * (1 - amt)


_SKIP = object()
OPS: dict[str, tuple[int, callable]] = {}


def _op(name: str, stage: int):
    def deco(fn):
        OPS[name] = (stage, fn)
        return fn
    return deco


# ----------------------------------------------------------------------------------------------- helpers


def _sample(rng: random.Random, v):
    if isinstance(v, dict) and "choice" in v:
        return rng.choice(v["choice"])
    if isinstance(v, (list, tuple)) and len(v) == 2 and all(
            isinstance(x, (int, float)) and not isinstance(x, bool) for x in v):
        a, b = v
        if isinstance(a, int) and isinstance(b, int):
            return rng.randint(min(a, b), max(a, b))
        return rng.uniform(a, b)
    return v


def _py(x):
    if isinstance(x, dict):
        return {k: _py(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_py(v) for v in x]
    if isinstance(x, np.generic):
        return x.item()
    return x


def _resolve(profile: dict | str) -> dict:
    if isinstance(profile, str):
        profiles = load_profiles()
        if profile not in profiles:
            raise KeyError(f"unknown profile {profile!r}; have {sorted(profiles)}")
        return profiles[profile]
    return profile


@lru_cache(maxsize=32)
def _font(name: str, px: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(MPL_FONTS / name), max(6, px))


def _region(a: np.ndarray, x0: int, y0: int, w: int, h: int):
    """Slices of the page and of a w x h local patch placed at (x0, y0), clipped to the page; None if disjoint."""
    H, W = a.shape[:2]
    X0, Y0, X1, Y1 = max(0, x0), max(0, y0), min(W, x0 + w), min(H, y0 + h)
    if X1 <= X0 or Y1 <= Y0:
        return None
    return (slice(Y0, Y1), slice(X0, X1)), (slice(Y0 - y0, Y1 - y0), slice(X0 - x0, X1 - x0))


def _paint(ctx: _Ctx, x0: int, y0: int, alpha: np.ndarray, color, mode: str = "over") -> None:
    r = _region(ctx.a, x0, y0, alpha.shape[1], alpha.shape[0])
    if r is None:
        return
    ps, ls = r
    al = alpha[ls][..., None]
    cur = ctx.a[ps].astype(np.float32)
    col = np.asarray(color, np.float32)
    if col.ndim == 3:
        col = col[ls]
    tgt = cur * col / 255 if mode == "multiply" else col
    ctx.a[ps] = np.rint(np.clip(cur + (tgt - cur) * al, 0, 255)).astype(np.uint8)


def _mask(w: int, h: int, ss: int, fn) -> np.ndarray:
    """Antialiased float mask: fn(draw) paints white on a supersampled canvas that is then box-reduced."""
    m = Image.new("L", (w * ss, h * ss), 0)
    fn(ImageDraw.Draw(m))
    return np.asarray(m.reduce(ss), np.float32) / 255


def _lowfreq(nrng: np.random.Generator, h: int, w: int, cells=(3, 4)) -> np.ndarray:
    g = nrng.random(cells).astype(np.float32)
    g = (g - g.min()) / max(float(np.ptp(g)), 1e-6)
    im = Image.fromarray(g, "F").resize((w, h), Image.BICUBIC)
    return np.clip(np.asarray(im), 0, 1)


def _f32(a: np.ndarray) -> np.ndarray:
    return a.astype(np.float32)


def _u8(f: np.ndarray) -> np.ndarray:
    return np.rint(np.clip(f, 0, 255)).astype(np.uint8)


def _bc(m: np.ndarray, a: np.ndarray) -> np.ndarray:
    return m[..., None] if a.ndim == 3 else m


def _gray(ctx: _Ctx) -> None:
    if ctx.a.ndim == 3:
        ctx.a = np.array(Image.fromarray(ctx.a).convert("L"))


def _hand_text(rng: random.Random, text: str, size_px: float, ss: int = 2) -> np.ndarray:
    """Jittered italic glyphs as an antialiased float mask (per-glyph size, rotation, baseline jitter)."""
    name = rng.choice(HAND_FONTS)
    px = round(size_px * ss)
    sw = 1 if px >= 20 else 0
    glyphs, width = [], 4 * ss
    for ch in text:
        f = _font(name, round(px * rng.uniform(0.9, 1.1)))
        adv = int(f.getlength(ch)) + 2
        g = Image.new("L", (adv + 8 * ss, int(px * 1.7)), 0)
        ImageDraw.Draw(g).text((4 * ss, int(px * 0.2)), ch, font=f, fill=255, stroke_width=sw)
        glyphs.append((g.rotate(rng.uniform(-8, 8), resample=Image.BICUBIC), width, int(rng.uniform(-0.07, 0.07) * px)))
        width += adv + rng.randint(-1, 2) * ss
    canvas = Image.new("L", (width + 8 * ss, int(px * 1.9)), 0)
    for g, x, dy in glyphs:
        canvas.paste(ImageChops.lighter(canvas.crop((x, int(px * 0.1) + dy, x + g.width, int(px * 0.1) + dy + g.height)), g),
                     (x, int(px * 0.1) + dy))
    canvas = canvas.rotate(rng.uniform(-9, 5), resample=Image.BICUBIC, expand=True)
    w, h = canvas.size
    canvas = canvas.crop((0, 0, w - w % ss, h - h % ss))
    return np.asarray(canvas.reduce(ss), np.float32) / 255


def _stroke_mask(polylines, width_px: float, pad: float, ss: int = 3):
    """Antialiased mask of polylines (page px). Returns (x0, y0, mask)."""
    pts = np.array([p for pl in polylines for p in pl], np.float64)
    x0, y0 = int(math.floor(pts[:, 0].min() - pad)), int(math.floor(pts[:, 1].min() - pad))
    x1, y1 = int(math.ceil(pts[:, 0].max() + pad)), int(math.ceil(pts[:, 1].max() + pad))
    w, h = x1 - x0, y1 - y0

    def draw(d):
        for pl in polylines:
            d.line([((x - x0) * ss, (y - y0) * ss) for x, y in pl], fill=255, width=max(1, round(width_px * ss)), joint="curve")
    return x0, y0, _mask(w, h, ss, draw)


def _ink(ctx: _Ctx, x0: int, y0: int, mask: np.ndarray, color, alpha: float, occ: float, cause: str) -> None:
    _paint(ctx, x0, y0, np.clip(mask * alpha, 0, 1), color, "multiply")
    ctx.occlude(x0, y0, occ * np.clip(mask * 2, 0, 1), cause)


def _pick_field(ctx: _Ctx) -> Field | None:
    return ctx.rng.choice(ctx.fields) if ctx.fields else None


# ----------------------------------------------------------------------------------------------- stage 1


@_op("handwritten_annotation", 1)
def _annotation(ctx: _Ctx, kind="any", count=1, size_pt=11.0, ink="any"):
    rng, pt = ctx.rng, ctx.pt
    H, W = ctx.a.shape[:2]
    done = []
    for _ in range(int(count)):
        k = rng.choice(["note", "check", "circle"]) if kind == "any" else kind
        col = INKS[rng.choice(sorted(INKS)) if ink == "any" else ink]
        f = _pick_field(ctx)
        if k == "note":
            mask = _hand_text(rng, rng.choice(NOTES), size_pt * pt * rng.uniform(0.9, 1.25))
            mh, mw = mask.shape
            if f and rng.random() < 0.5:
                fx0, fy0, fx1, fy1 = f.rect
                x = fx1 + 5 * pt if fx1 + 5 * pt + mw < W * 0.97 else fx0 - mw - 5 * pt
                y = (fy0 + fy1) / 2 - mh / 2
            else:
                x = rng.uniform(0.04 * W, max(0.05 * W, 0.92 * W - mw))
                y = rng.uniform(0.035, 0.07) * H if rng.random() < 0.5 else rng.uniform(0.92, 0.95) * H - mh
            x, y = int(x), int(y)
            _ink(ctx, x, y, mask, col, 0.9, 0.6, "annotation")
            done.append({"kind": "note", "at": [x, y, x + mw, y + mh]})
            continue
        if f:
            fx0, fy0, fx1, fy1 = f.rect
        else:
            fx0, fy0 = rng.uniform(0.1, 0.6) * W, rng.uniform(0.1, 0.8) * H
            fx1, fy1 = fx0 + 0.2 * W, fy0 + 12 * pt
        cx, cy = (fx0 + fx1) / 2, (fy0 + fy1) / 2
        if k == "check":
            s = size_pt * pt * rng.uniform(0.9, 1.5)
            ox = fx0 - 1.6 * s if fx0 > 2 * s else fx1 + 0.4 * s
            j = lambda: rng.uniform(-0.07, 0.07) * s
            p0, p1, p2 = (ox + j(), cy + 0.05 * s + j()), (ox + 0.38 * s + j(), cy + 0.55 * s + j()), (ox + 1.15 * s + j(), cy - 0.6 * s + j())
            pls = [[p0, ((p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2 + j()), p1], [p1, ((p1[0] + p2[0]) / 2 + j(), (p1[1] + p2[1]) / 2), p2]]
        else:
            a_r, b_r = (fx1 - fx0) / 2 + rng.uniform(3, 6) * pt, (fy1 - fy0) / 2 + rng.uniform(2, 4) * pt
            t0, phi, tilt = rng.uniform(0, 2 * math.pi), rng.uniform(0, 6.28), math.radians(rng.uniform(-4, 4))
            ts = np.linspace(t0, t0 + 2 * math.pi + rng.uniform(0.2, 0.7), 70)
            rf = 1 + 0.03 * np.sin(2 * ts + phi) + 0.06 * (ts - t0) / (2 * math.pi)
            ex, ey = a_r * rf * np.cos(ts), b_r * rf * np.sin(ts)
            pls = [[(cx + ex[i] * math.cos(tilt) - ey[i] * math.sin(tilt) + rng.uniform(-0.4, 0.4) * pt,
                     cy + ex[i] * math.sin(tilt) + ey[i] * math.cos(tilt) + rng.uniform(-0.4, 0.4) * pt) for i in range(len(ts))]]
        x0, y0, m = _stroke_mask(pls, rng.uniform(1.1, 1.6) * pt, 3 * pt)
        _ink(ctx, x0, y0, m, col, 0.88, 0.6, "annotation")
        done.append({"kind": k, "at": [x0, y0, x0 + m.shape[1], y0 + m.shape[0]]})
    return {"items": done}


@_op("stamp", 1)
def _stamp(ctx: _Ctx, text="any", ink="any", angle=(-20.0, 20.0), size_pt=(15.0, 24.0), overlap=0.5, alpha=0.7):
    rng, nrng, pt, ss = ctx.rng, ctx.nrng, ctx.pt, 2
    H, W = ctx.a.shape[:2]
    text = rng.choice(STAMPS) if text == "any" else text
    ink = rng.choice(sorted(STAMP_INKS)) if ink == "any" else ink
    ang = rng.uniform(*angle) if isinstance(angle, (list, tuple)) else float(angle)
    size = rng.uniform(*size_pt) if isinstance(size_pt, (list, tuple)) else float(size_pt)
    px = round(size * pt * ss)
    big = _font("DejaVuSans-Bold.ttf", px)
    small = _font("DejaVuSans-Bold.ttf", round(px * 0.55))
    lines = [(text, big)]
    if rng.random() < 0.6:
        lines.append((f"{rng.choice(MONTHS)} {rng.randint(1, 28):02d} {rng.choice([2025, 2026])}", small))
    boxes = [ImageDraw.Draw(Image.new("L", (1, 1))).textbbox((0, 0), s, font=f) for s, f in lines]
    pad = int(px * 0.35)
    w = max(b[2] - b[0] for b in boxes) + 2 * pad
    h = sum(b[3] - b[1] for b in boxes) + int(px * 0.3) * (len(lines) - 1) + 2 * pad
    bw = max(2, round(px * 0.09))
    img = Image.new("L", (w + 4, h + 4), 0)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, w + 1, h + 1), radius=int(px * 0.15), outline=255, width=bw)
    y = 2 + pad
    for (s, f), b in zip(lines, boxes):
        d.text((2 + (w - (b[2] - b[0])) // 2 - b[0], y - b[1]), s, font=f, fill=255)
        y += b[3] - b[1] + int(px * 0.3)
    img = img.rotate(ang, resample=Image.BICUBIC, expand=True)
    iw, ih = img.size
    img = img.crop((0, 0, iw - iw % ss, ih - ih % ss))
    m = np.asarray(img, np.float32) / 255
    tex = 0.72 + 0.4 * _lowfreq(nrng, m.shape[0], m.shape[1], (4, 5))
    holes = nrng.random(m.shape) < 0.02
    m = np.clip(m * tex * np.where(holes, 0.5, 1.0), 0, 1)
    m = m.reshape(m.shape[0] // ss, ss, m.shape[1] // ss, ss).mean(axis=(1, 3))
    mh, mw = m.shape
    if ctx.fields and rng.random() < overlap:
        fx0, fy0, fx1, fy1 = rng.choice(ctx.fields).rect
        cx, cy = (fx0 + fx1) / 2 + rng.uniform(-0.3, 0.3) * mw, (fy0 + fy1) / 2 + rng.uniform(-0.3, 0.3) * mh
    else:
        cx, cy = rng.uniform(0.2, 0.8) * W, rng.uniform(0.1, 0.9) * H
    x0, y0 = int(cx - mw / 2), int(cy - mh / 2)
    _paint(ctx, x0, y0, np.clip(m * alpha, 0, 1), STAMP_INKS[ink], "multiply")
    ctx.occlude(x0, y0, 0.5 * np.clip(m * 2, 0, 1), "stamp")
    return {"text": text, "ink": ink, "angle": ang, "at": [x0, y0, x0 + mw, y0 + mh]}


@_op("redaction_box", 1)
def _redaction(ctx: _Ctx, count=(1, 2), pad_pt=1.5):
    idx = [i for i, f in enumerate(ctx.fields) if f.tag == "identity"]
    if not idx:
        return _SKIP
    chosen = ctx.rng.sample(idx, min(len(idx), int(_sample(ctx.rng, count))))
    pad = pad_pt * ctx.pt
    for i in chosen:
        x0, y0, x1, y1 = ctx.fields[i].rect
        X0, Y0, X1, Y1 = int(math.floor(x0 - pad)), int(math.floor(y0 - pad)), int(math.ceil(x1 + pad)), int(math.ceil(y1 + pad))
        ones = np.ones((Y1 - Y0, X1 - X0), np.float32)
        _paint(ctx, X0, Y0, ones, (8, 8, 8))
        ctx.occlude(X0, Y0, ones, "redaction")
    return {"fields": chosen}


@_op("obstruction", 1)
def _obstruction(ctx: _Ctx, kind="any", size=(0.08, 0.2), over_field=0.6):
    rng, nrng, pt, ss = ctx.rng, ctx.nrng, ctx.pt, 2
    H, W = ctx.a.shape[:2]
    kind = rng.choice(["sticky", "clip"]) if kind == "any" else kind
    ang = rng.uniform(-14, 14)
    if kind == "sticky":
        w = int(rng.uniform(*size) * W) if isinstance(size, (list, tuple)) else int(size * W)
        h = int(w * rng.uniform(0.8, 1.1))
        base = np.array(rng.choice([(255, 238, 120), (255, 205, 225), (170, 228, 255), (200, 245, 170)]), np.float32)
        grad = np.linspace(1.0, 0.9, h * ss, dtype=np.float32)[:, None, None]
        body = np.ones((h * ss, w * ss, 3), np.float32) * base * grad
        body_img = Image.fromarray(_u8(body))
        d = ImageDraw.Draw(body_img)
        d.rectangle((0, 0, w * ss, int(h * ss * 0.04)), fill=_tuple(base * 0.93))
        txt = _hand_text(rng, rng.choice(NOTES[:8] + ["call me", "missing p.2"]), 0.2 * w, ss=1)
        ty = int(0.3 * h * ss)
        tm = Image.fromarray(_u8(txt * 255)).convert("L")
        body_img.paste(INKS["blue"], (int(0.08 * w * ss), ty), tm.resize((min(tm.width, int(0.84 * w * ss)), tm.height)))
        shape = Image.new("L", body_img.size, 0)
        ImageDraw.Draw(shape).rectangle((0, 0, w * ss - 1, h * ss - 1), fill=255)
        body_img = body_img.rotate(ang, resample=Image.BICUBIC, expand=True)
        shape = shape.rotate(ang, resample=Image.BICUBIC, expand=True)
        iw, ih = shape.size
        box = (0, 0, iw - iw % ss, ih - ih % ss)
        body_rgb = np.asarray(body_img.crop(box).reduce(ss), np.float32)
        m = np.asarray(shape.crop(box).reduce(ss), np.float32) / 255
    else:
        cw = rng.uniform(0.018, 0.03) * W
        ch = cw * rng.uniform(3.0, 3.6)
        pad = int(cw * 0.5)
        iw, ih = int(cw + 2 * pad), int(ch + 2 * pad)
        sw = max(2, round(0.12 * cw * ss))
        grayc = 150

        def clip(d):
            o = pad * ss
            c, hh = cw * ss, ch * ss
            d.line([(o, o + hh * 0.2), (o, o + hh - c / 2)], fill=255, width=sw)
            d.arc((o, o + hh - c, o + c, o + hh), 0, 180, fill=255, width=sw)
            d.line([(o + c, o + hh - c / 2), (o + c, o + hh * 0.08)], fill=255, width=sw)
            d.arc((o + 0.2 * c, o + hh * 0.08 - 0.3 * c, o + c * 0.8, o + hh * 0.08 + 0.3 * c), 180, 360, fill=255, width=sw)
            d.line([(o + 0.2 * c, o + hh * 0.08), (o + 0.2 * c, o + hh * 0.75)], fill=255, width=sw)
            d.line([(o + 0.8 * c, o + hh * 0.08), (o + 0.8 * c, o + hh * 0.62)], fill=255, width=sw)
            d.arc((o + 0.38 * c, o + hh * 0.62 - 0.0 * c, o + 0.8 * c, o + hh * 0.62 + 0.42 * c), 0, 180, fill=255, width=sw)
            d.line([(o + 0.38 * c, o + hh * 0.62 + 0.21 * c), (o + 0.38 * c, o + hh * 0.3)], fill=255, width=sw)
        m_full = Image.new("L", (iw * ss, ih * ss), 0)
        clip(ImageDraw.Draw(m_full))
        m_full = m_full.rotate(ang, resample=Image.BICUBIC, expand=True)
        fw, fh = m_full.size
        m = np.asarray(m_full.crop((0, 0, fw - fw % ss, fh - fh % ss)).reduce(ss), np.float32) / 255
        body_rgb = np.broadcast_to(np.array((grayc, grayc + 3, grayc + 10), np.float32), m.shape + (3,))
    mh, mw = m.shape
    if ctx.fields and rng.random() < over_field:
        fx0, fy0, fx1, fy1 = rng.choice(ctx.fields).rect
        cx, cy = (fx0 + fx1) / 2 + rng.uniform(-0.25, 0.25) * mw, (fy0 + fy1) / 2 + rng.uniform(-0.25, 0.25) * mh
    elif kind == "clip":
        cx, cy = rng.uniform(0.1, 0.9) * W, rng.uniform(0.01, 0.12) * H + mh / 2
    else:
        cx, cy = rng.uniform(0.15, 0.85) * W, rng.uniform(0.1, 0.9) * H
    x0, y0 = int(cx - mw / 2), int(cy - mh / 2)
    shadow = np.asarray(Image.fromarray(_u8(m * 255)).filter(ImageFilter.GaussianBlur(2.2 * pt)), np.float32) / 255
    _paint(ctx, x0 + int(2.5 * pt), y0 + int(3.5 * pt), shadow * 0.4, (0, 0, 0), "over")
    _paint(ctx, x0, y0, m, body_rgb, "over")
    ctx.occlude(x0, y0, (m > 0.4).astype(np.float32) if kind == "clip" else m, "obstruction")
    return {"kind": kind, "at": [x0, y0, x0 + mw, y0 + mh]}


def _tuple(a) -> tuple:
    return tuple(int(v) for v in np.clip(a, 0, 255))


@_op("hole_punch", 1)
def _hole_punch(ctx: _Ctx, side="left", count=(2, 3), diameter_pt=18.0, margin_pt=28.0, color="any"):
    rng, pt, ss = ctx.rng, ctx.pt, 3
    H, W = ctx.a.shape[:2]
    n = int(_sample(rng, count))
    color = rng.choice(["dark", "white"]) if color == "any" else color
    r = diameter_pt * pt / 2
    spacing = 0.385 if n >= 3 else 0.25
    span = H if side == "left" else W
    size = int(2 * r) + 6
    for k in range(n):
        along = span * (0.5 + (k - (n - 1) / 2) * spacing) + rng.uniform(-0.006, 0.006) * span
        across = (margin_pt + rng.uniform(-5, 5)) * pt
        cx, cy = (across, along) if side == "left" else (along, across)
        x0, y0 = int(cx - size / 2), int(cy - size / 2)
        c = size * ss / 2
        disc = _mask(size, size, ss, lambda d: d.ellipse((c - r * ss, c - r * ss, c + r * ss, c + r * ss), fill=255))
        ring = _mask(size, size, ss, lambda d: d.ellipse((c - r * ss - 2 * ss, c - r * ss - 2 * ss, c + r * ss + 2 * ss,
                                                         c + r * ss + 2 * ss), fill=255))
        _paint(ctx, x0, y0, ring * 0.35, (90, 90, 90), "over")
        _paint(ctx, x0, y0, disc, (28, 28, 30) if color == "dark" else (252, 252, 252), "over")
        ctx.occlude(x0, y0, disc, "punch")
    return {"side": side, "count": n, "color": color}


@_op("fold_crease", 1)
def _fold(ctx: _Ctx, strength=(0.05, 0.12), vertical=0.15):
    rng, nrng, pt = ctx.rng, ctx.nrng, ctx.pt
    H, W = ctx.a.shape[:2]
    vert = rng.random() < vertical
    frac = rng.choice([1 / 3, 0.5, 2 / 3]) + rng.uniform(-0.012, 0.012)
    tilt = math.radians(rng.uniform(-0.5, 0.5))
    s = strength if not isinstance(strength, (list, tuple)) else rng.uniform(*strength)
    xs = np.arange(W, dtype=np.float32)[None, :]
    ys = np.arange(H, dtype=np.float32)[:, None]
    if vert:
        d = (xs - frac * W) * math.cos(tilt) + (ys - H / 2) * math.sin(tilt)
    else:
        d = (ys - frac * H) * math.cos(tilt) + (xs - W / 2) * math.sin(tilt)
    d = d / pt
    light = np.exp(-(d / 0.9) ** 2)
    dark = np.exp(-((d - 1.4) / 1.1) ** 2)
    shade = 0.5 * (1 + np.tanh(d / 14))
    f = _f32(ctx.a)
    f = f * _bc(1 - s * 1.2 * dark - s * 0.35 * shade, f) + _bc(255 * s * 3.0 * light, f)
    ctx.a = _u8(f)
    ctx.occlude(0, 0, 0.2 * (np.abs(d) < 0.9).astype(np.float32), "fold")
    return {"vertical": vert, "position": frac, "tilt_deg": math.degrees(tilt), "strength": s}


@_op("faded_print", 1)
def _faded(ctx: _Ctx, fade=0.3, unevenness=0.5):
    H, W = ctx.a.shape[:2]
    lf = _lowfreq(ctx.nrng, H, W, (3, 4))
    k = fade * (1 - unevenness / 2 + unevenness * lf)
    f = _f32(ctx.a)
    ctx.a = _u8(255 - (255 - f) * _bc(1 - k, f))


@_op("background_discoloration", 1)
def _discolor(ctx: _Ctx, tint="any", strength=0.15):
    rng = ctx.rng
    H, W = ctx.a.shape[:2]
    tint = rng.choice(["yellow", "cream", "gray"]) if tint == "any" else tint
    col = np.array({"yellow": (255, 236, 160), "cream": (250, 240, 215), "gray": (200, 200, 200)}[tint], np.float32)
    lf = 0.4 + 0.6 * _lowfreq(ctx.nrng, H, W, (3, 4))
    f = _f32(ctx.a)
    ctx.a = _u8(f * (1 - (strength * lf)[..., None] * (1 - col / 255)))
    return {"tint": tint}


@_op("photocopy", 1)
def _photocopy(ctx: _Ctx, contrast=1.5, speckle=1.5e-4, edge=0.45, edge_width=0.03, streaks=(0, 2)):
    nrng, rng = ctx.nrng, ctx.rng
    H, W = ctx.a.shape[:2]
    g = _f32(ctx.a).mean(axis=2) if ctx.a.ndim == 3 else _f32(ctx.a)
    g = (g - 140) * contrast + 140
    blobs = nrng.random((H, W)) < speckle
    blobs = np.asarray(Image.fromarray(blobs.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(3))) > 0
    g = np.where(blobs, g * 0.25, g)
    xs = np.minimum(np.arange(W), W - 1 - np.arange(W))[None, :]
    ys = np.minimum(np.arange(H), H - 1 - np.arange(H))[:, None]
    dist = np.minimum(xs, ys).astype(np.float32) / (edge_width * max(H, W))
    g = g * (1 - edge * np.clip(1 - dist, 0, 1) ** 2)
    n = int(streaks) if not isinstance(streaks, (list, tuple)) else rng.randint(*streaks)
    for _ in range(n):
        x, w = rng.randrange(W), rng.randint(2, 4)
        g[:, x:x + w] *= 1 - rng.uniform(0.08, 0.25)
    ctx.a = np.repeat(_u8(g)[..., None], 3, axis=2)
    return {"streaks": n}


# ----------------------------------------------------------------------------------------------- stage 2


def _T(x: float, y: float) -> np.ndarray:
    return np.array([[1, 0, x], [0, 1, y], [0, 0, 1.0]])


def _about(M: np.ndarray, cx: float, cy: float) -> np.ndarray:
    return _T(cx, cy) @ M @ _T(-cx, -cy)


@_op("rotate", 2)
def _rotate(ctx: _Ctx, degrees=0.0):
    t = math.radians(degrees)
    w, h = ctx.size
    ctx.compose(_about(np.array([[math.cos(t), -math.sin(t), 0], [math.sin(t), math.cos(t), 0], [0, 0, 1]]), w / 2, h / 2))


@_op("skew", 2)
def _skew(ctx: _Ctx, x=0.0, y=0.0):
    w, h = ctx.size
    ctx.compose(_about(np.array([[1, math.tan(math.radians(x)), 0], [math.tan(math.radians(y)), 1, 0], [0, 0, 1]]), w / 2, h / 2))


def _homography(src, dst) -> np.ndarray:
    A, b = [], []
    for (x, y), (u, v) in zip(src, dst):
        A.append([x, y, 1, 0, 0, 0, -u * x, -u * y]); b.append(u)
        A.append([0, 0, 0, x, y, 1, -v * x, -v * y]); b.append(v)
    h = np.linalg.solve(np.array(A, np.float64), np.array(b, np.float64))
    return np.append(h, 1.0).reshape(3, 3)


@_op("perspective", 2)
def _perspective(ctx: _Ctx, strength=0.03, inward=0.5):
    w, h = ctx.size
    src = [(0, 0), (w, 0), (w, h), (0, h)]
    dst = []
    for x, y in src:
        ix, iy = (1 if x == 0 else -1), (1 if y == 0 else -1)
        dst.append((x + ix * inward * strength * w + ctx.rng.uniform(-strength, strength) * w,
                    y + iy * inward * strength * h + ctx.rng.uniform(-strength, strength) * h))
    ctx.compose(_homography(src, dst))
    return {"corners": [(round(u, 1), round(v, 1)) for u, v in dst]}


@_op("stretch", 2)
def _stretch(ctx: _Ctx, sx=1.0, sy=1.0):
    w, h = ctx.size
    nw, nh = max(8, round(w * sx)), max(8, round(h * sy))
    ctx.compose(np.diag([nw / w, nh / h, 1.0]), (nw, nh))
    ctx.dpi *= math.sqrt((nw / w) * (nh / h))


@_op("translate_crop", 2)
def _translate_crop(ctx: _Ctx, shift_x=0.0, shift_y=0.0, crop=0.0, crop_sides=0):
    w, h = ctx.size
    sides = ctx.rng.sample(["l", "t", "r", "b"], min(4, int(crop_sides))) if crop else []
    m = {s: crop * ctx.rng.uniform(0.6, 1.0) * (w if s in "lr" else h) for s in sides}
    left, top, right, bottom = (m.get(s, 0.0) for s in "ltrb")
    nw, nh = max(0.4 * w, w - left - right), max(0.4 * h, h - top - bottom)
    ctx.compose(_T(-left + shift_x * w, -top + shift_y * h), (round(nw), round(nh)))
    return {"crop_px": {s: round(v, 1) for s, v in m.items()}}


@_op("orientation", 2)
def _orientation(ctx: _Ctx, angle=90):
    w, h = ctx.size
    a = int(angle) % 360
    if a == 90:
        ctx.compose(np.array([[0, -1, h], [1, 0, 0], [0, 0, 1.0]]), (h, w))
    elif a == 180:
        ctx.compose(np.array([[-1, 0, w], [0, -1, h], [0, 0, 1.0]]))
    elif a == 270:
        ctx.compose(np.array([[0, 1, 0], [-1, 0, w], [0, 0, 1.0]]), (h, w))
    elif a != 0:
        raise ValueError(f"orientation must be 0/90/180/270, got {angle}")


@_op("resample", 2)
def _resample(ctx: _Ctx, scale=1.0):
    w, h = ctx.size
    nw, nh = max(8, round(w * scale)), max(8, round(h * scale))
    ctx.compose(np.diag([nw / w, nh / h, 1.0]), (nw, nh))
    ctx.dpi *= scale


def _warp(ctx: _Ctx) -> None:
    """Apply the composite homography once: bicubic for the image (after an antialiasing prefilter when it
    shrinks), bilinear for the occlusion opacity, nearest for the cause map."""
    M, size = ctx.M, ctx.size
    H, W = ctx.a.shape[:2]
    if size == (W, H) and np.allclose(M, np.eye(3), atol=1e-9):
        return
    c = np.array([W / 2, H / 2])

    def at(p):
        v = M @ np.array([p[0], p[1], 1.0])
        return v[:2] / v[2]
    J = np.stack([at(c + (1, 0)) - at(c), at(c + (0, 1)) - at(c)], axis=1)
    smin = float(np.linalg.svd(J)[1].min())
    src = Image.fromarray(ctx.a)
    Mp = M
    if smin < 0.8:
        f = max(smin, 0.1)
        sz = (max(8, round(W * f)), max(8, round(H * f)))
        src = src.resize(sz, Image.LANCZOS)
        Mp = M @ np.diag([W / sz[0], H / sz[1], 1.0])
    inv = np.linalg.inv(Mp)
    coeffs = tuple((inv / inv[2, 2]).flatten()[:8])
    ctx.a = np.array(src.transform(size, Image.PERSPECTIVE, coeffs, Image.BICUBIC, fillcolor=ctx.fill))
    inv0 = np.linalg.inv(M)
    c0 = tuple((inv0 / inv0[2, 2]).flatten()[:8])
    if ctx.occ.any():
        ctx.occ = np.clip(np.array(Image.fromarray(ctx.occ, "F").transform(size, Image.PERSPECTIVE, c0, Image.BILINEAR, fillcolor=0.0)), 0, 1)
        ctx.cause = np.array(Image.fromarray(ctx.cause).transform(size, Image.PERSPECTIVE, c0, Image.NEAREST, fillcolor=0))
    else:
        ctx.occ = np.zeros((size[1], size[0]), np.float32)
        ctx.cause = np.zeros((size[1], size[0]), np.uint8)


# ----------------------------------------------------------------------------------------------- stage 3


@_op("uneven_illumination", 3)
def _uneven(ctx: _Ctx, strength=0.25):
    H, W = ctx.a.shape[:2]
    ang = ctx.rng.uniform(0, 2 * math.pi)
    xx = (np.arange(W, dtype=np.float32)[None, :] / W - 0.5)
    yy = (np.arange(H, dtype=np.float32)[:, None] / H - 0.5)
    grad = np.clip((xx * math.cos(ang) + yy * math.sin(ang)) / 0.9 + 0.5, 0, 1)
    lf = _lowfreq(ctx.nrng, H, W, (3, 3))
    f = _f32(ctx.a)
    ctx.a = _u8(f * _bc(1 - strength * (0.65 * grad + 0.35 * lf), f))
    return {"angle_deg": math.degrees(ang)}


@_op("shadow", 3)
def _shadow(ctx: _Ctx, strength=0.35, softness=0.12, coverage=(0.1, 0.35)):
    rng = ctx.rng
    H, W = ctx.a.shape[:2]
    edge = rng.choice("ltrb")
    cov = rng.uniform(*coverage) if isinstance(coverage, (list, tuple)) else float(coverage)
    tilt = rng.uniform(-0.3, 0.3)
    xs = np.arange(W, dtype=np.float32)[None, :] / W
    ys = np.arange(H, dtype=np.float32)[:, None] / H
    u = {"l": xs + tilt * (ys - 0.5), "r": 1 - xs + tilt * (ys - 0.5),
         "t": ys + tilt * (xs - 0.5), "b": 1 - ys + tilt * (xs - 0.5)}[edge]
    s = np.clip((cov - u) / softness * 0.5 + 0.5, 0, 1)
    s = s * s * (3 - 2 * s)
    f = _f32(ctx.a)
    ctx.a = _u8(f * _bc(1 - strength * s, f))
    return {"edge": edge, "coverage": cov}


@_op("brightness_contrast", 3)
def _bright(ctx: _Ctx, brightness=0.0, contrast=1.0):
    ctx.a = _u8((_f32(ctx.a) - 128) * contrast + 128 + brightness)


@_op("gamma", 3)
def _gamma(ctx: _Ctx, gamma=1.0):
    ctx.a = _u8(255 * (_f32(ctx.a) / 255) ** gamma)


# ----------------------------------------------------------------------------------------------- stage 4


@_op("gaussian_blur", 4)
def _blur(ctx: _Ctx, sigma=0.6):
    ctx.a = np.array(Image.fromarray(ctx.a).filter(ImageFilter.GaussianBlur(sigma)))


@_op("motion_blur", 4)
def _motion(ctx: _Ctx, length=6.0, angle=(0.0, 180.0)):
    ang = math.radians(ctx.rng.uniform(*angle) if isinstance(angle, (list, tuple)) else angle)
    n = max(2, int(round(length)) + 1)
    pad = int(math.ceil(length / 2)) + 2
    H, W = ctx.a.shape[:2]
    padded = np.pad(ctx.a, ((pad, pad), (pad, pad)) + ((0, 0),) * (ctx.a.ndim - 2), mode="edge")
    im = Image.fromarray(padded)
    acc = np.zeros(padded.shape, np.float32)
    for t in np.linspace(-0.5, 0.5, n):
        dx, dy = t * length * math.cos(ang), t * length * math.sin(ang)
        acc += np.asarray(im.transform(im.size, Image.AFFINE, (1, 0, -dx, 0, 1, -dy), Image.BILINEAR))
    ctx.a = _u8(acc[pad:pad + H, pad:pad + W] / n)
    return {"angle_deg": math.degrees(ang)}


@_op("sharpen", 4)
def _sharpen(ctx: _Ctx, radius=1.5, percent=80, threshold=2):
    ctx.a = np.array(Image.fromarray(ctx.a).filter(ImageFilter.UnsharpMask(radius, int(percent), int(threshold))))


# ----------------------------------------------------------------------------------------------- stage 5


@_op("gaussian_noise", 5)
def _gnoise(ctx: _Ctx, sigma=6.0):
    shape = ctx.a.shape
    lum = ctx.nrng.standard_normal(shape[:2] + ((1,) if len(shape) == 3 else ()), dtype=np.float32) * sigma
    f = _f32(ctx.a) + lum
    if len(shape) == 3:
        f += ctx.nrng.standard_normal(shape, dtype=np.float32) * (0.3 * sigma)
    ctx.a = _u8(f)


@_op("speckle_noise", 5)
def _speckle(ctx: _Ctx, amount=0.004):
    H, W = ctx.a.shape[:2]
    r = ctx.nrng.random((H, W))
    ctx.a = ctx.a.copy()
    ctx.a[r < amount / 2] = 0
    ctx.a[(r >= amount / 2) & (r < amount)] = 255


# ----------------------------------------------------------------------------------------------- stage 6


@_op("grayscale", 6)
def _grayscale(ctx: _Ctx):
    _gray(ctx)


def _otsu(g: np.ndarray) -> int:
    hist = np.bincount(g.ravel(), minlength=256).astype(np.float64)
    p = hist / hist.sum()
    w0 = np.cumsum(p)
    mu = np.cumsum(p * np.arange(256))
    with np.errstate(divide="ignore", invalid="ignore"):
        var = (mu[-1] * w0 - mu) ** 2 / (w0 * (1 - w0))
    return int(np.nanargmax(var))


def _flatten(g: np.ndarray) -> np.ndarray:
    """Divide out the slowly varying paper brightness (what a copier's background suppression does)."""
    H, W = g.shape
    small = Image.fromarray(g).resize((max(8, W // 8), max(8, H // 8)), Image.BOX)
    bg = small.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.GaussianBlur(4)).resize((W, H), Image.BILINEAR)
    return np.clip(_f32(g) / np.maximum(np.asarray(bg, np.float32), 40) * 255, 0, 255).astype(np.uint8)


@_op("threshold", 6)
def _threshold(ctx: _Ctx, offset=0.0, flatten=True):
    _gray(ctx)
    g = _flatten(ctx.a) if flatten else ctx.a
    t = _otsu(g) + offset
    ctx.a = np.where(g > t, 255, 0).astype(np.uint8)
    return {"otsu": t}


@_op("adaptive_threshold", 6)
def _adaptive(ctx: _Ctx, block_pt=6.0, c=8.0):
    _gray(ctx)
    r = max(2, round(block_pt * ctx.pt))
    mean = np.asarray(Image.fromarray(ctx.a).filter(ImageFilter.BoxBlur(r)), np.float32)
    ctx.a = np.where(_f32(ctx.a) > mean - c, 255, 0).astype(np.uint8)
    return {"radius_px": r}


# ----------------------------------------------------------------------------------------------- stage 7


@_op("scanner_edge", 7)
def _scanner_edge(ctx: _Ctx, sides=(1, 2), width=(0.004, 0.025), level=(25, 90)):
    rng = ctx.rng
    H, W = ctx.a.shape[:2]
    n = int(sides) if not isinstance(sides, (list, tuple)) else rng.randint(*sides)
    chosen = rng.sample("ltrb", min(4, n))
    wf = rng.uniform(*width) if isinstance(width, (list, tuple)) else float(width)
    lvl = rng.uniform(*level) if isinstance(level, (list, tuple)) else float(level)
    alpha = np.zeros((H, W), np.float32)
    xs = np.arange(W, dtype=np.float32)[None, :]
    ys = np.arange(H, dtype=np.float32)[:, None]
    for s in chosen:
        bw = wf * (W if s in "lr" else H)
        dist = {"l": xs, "r": W - 1 - xs, "t": ys, "b": H - 1 - ys}[s]
        alpha = np.maximum(alpha, np.clip((bw - dist) / max(1.0, 0.4 * bw), 0, 1) * np.ones((H, W), np.float32))
    f = _f32(ctx.a)
    ctx.a = _u8(f * (1 - _bc(alpha, f)) + lvl * _bc(alpha, f))
    ctx.occlude(0, 0, 0.9 * (alpha > 0.5).astype(np.float32), "scanner_edge")
    return {"sides": chosen, "width_frac": wf, "level": lvl}


def _jpeg(a: np.ndarray, quality: int) -> np.ndarray:
    buf = io.BytesIO()
    Image.fromarray(a).save(buf, "JPEG", quality=int(quality))
    return np.array(Image.open(io.BytesIO(buf.getvalue())).copy())


@_op("jpeg", 7)
def _jpeg_op(ctx: _Ctx, quality=80):
    ctx.a = _jpeg(ctx.a, quality)


@_op("recompress", 7)
def _recompress(ctx: _Ctx, n=(2, 4), quality=(50, 75), rescale=1.0):
    H, W = ctx.a.shape[:2]
    n = int(n) if not isinstance(n, (list, tuple)) else ctx.rng.randint(*n)
    q = quality if not isinstance(quality, (list, tuple)) else ctx.rng.randint(*quality)
    s = rescale if not isinstance(rescale, (list, tuple)) else ctx.rng.uniform(*rescale)
    for _ in range(n):
        if s < 1:
            im = Image.fromarray(ctx.a).resize((max(8, round(W * s)), max(8, round(H * s))), Image.BICUBIC)
            ctx.a = np.asarray(im.resize((W, H), Image.BICUBIC))
        ctx.a = _jpeg(ctx.a, q)
    return {"n": n, "quality": q, "rescale": s}


# ----------------------------------------------------------------------------------------------- tracking


def _clip_poly(poly: list[tuple], w: float, h: float) -> list[tuple]:
    def clip(pts, inside, cut):
        out = []
        for i, p in enumerate(pts):
            q = pts[i - 1]
            if inside(p):
                if not inside(q):
                    out.append(cut(q, p))
                out.append(p)
            elif inside(q):
                out.append(cut(q, p))
        return out

    def cx(x):
        return lambda a, b: (x, a[1] + (b[1] - a[1]) * (x - a[0]) / (b[0] - a[0]))

    def cy(y):
        return lambda a, b: (a[0] + (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]), y)
    for inside, cut in ((lambda p: p[0] >= 0, cx(0)), (lambda p: p[0] <= w, cx(w)),
                        (lambda p: p[1] >= 0, cy(0)), (lambda p: p[1] <= h, cy(h))):
        if not poly:
            break
        poly = clip(poly, inside, cut)
    return poly


def _area(poly) -> float:
    if len(poly) < 3:
        return 0.0
    p = np.array(poly, np.float64)
    return abs(float(np.dot(p[:, 0], np.roll(p[:, 1], -1)) - np.dot(p[:, 1], np.roll(p[:, 0], -1)))) / 2


def _track(ctx: _Ctx) -> tuple[list, list, list]:
    M = ctx.M
    Minv = np.linalg.inv(M)
    w, h = ctx.size
    rects, quads, vis = [], [], []
    for f in ctx.fields:
        x0, y0, x1, y1 = f.rect
        quad = []
        for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            v = M @ np.array([x, y, 1.0])
            quad.append((float(v[0] / v[2]), float(v[1] / v[2])))
        quads.append([(round(a, 3), round(b, 3)) for a, b in quad])
        xs, ys = [p[0] for p in quad], [p[1] for p in quad]
        bx0, by0, bx1, by1 = max(0.0, min(xs)), max(0.0, min(ys)), min(float(w), max(xs)), min(float(h), max(ys))
        total = _area(quad)
        clipped = _area(_clip_poly(quad, w, h))
        if bx1 <= bx0 or by1 <= by0 or total <= 0 or clipped <= 1e-9:
            rects.append(None)
            vis.append({"visible": 0.0, "cause": "crop"})
            continue
        rects.append((round(bx0, 2), round(by0, 2), round(bx1, 2), round(by1, 2)))
        frac_in = min(1.0, clipped / total)
        X0, Y0, X1, Y1 = int(math.floor(bx0)), int(math.floor(by0)), int(math.ceil(bx1)), int(math.ceil(by1))
        gx, gy = np.meshgrid(np.arange(X0, X1) + 0.5, np.arange(Y0, Y1) + 0.5)
        den = Minv[2, 0] * gx + Minv[2, 1] * gy + Minv[2, 2]
        u = (Minv[0, 0] * gx + Minv[0, 1] * gy + Minv[0, 2]) / den
        v = (Minv[1, 0] * gx + Minv[1, 1] * gy + Minv[1, 2]) / den
        inside = (u >= x0) & (u <= x1) & (v >= y0) & (v <= y1)
        occ, cid = ctx.occ[Y0:Y1, X0:X1], ctx.cause[Y0:Y1, X0:X1]
        n = int(inside.sum())
        if n == 0:
            cx_, cy_ = min(w - 1, max(0, int((bx0 + bx1) / 2))), min(h - 1, max(0, int((by0 + by1) / 2)))
            o, c = np.array([ctx.occ[cy_, cx_]]), np.array([ctx.cause[cy_, cx_]])
            n = 1
        else:
            o, c = occ[inside], cid[inside]
        lost = {"crop": 1 - frac_in}
        per = np.bincount(c, weights=o, minlength=len(ctx.causes)) / n * frac_in
        for k in range(1, len(ctx.causes)):
            lost[ctx.causes[k]] = float(per[k])
        visible = float(np.clip(frac_in * (1 - float(o.mean())), 0, 1))
        cause, worst = max(lost.items(), key=lambda kv: kv[1])
        vis.append({"visible": round(visible, 4), "cause": cause if worst >= 0.005 else "none"})
    return rects, quads, vis


# ----------------------------------------------------------------------------------------------- driver


def augment_page(image: Image.Image, dpi: float, fields: list[Field], profile: dict | str, seed: int) -> Result:
    prof = _resolve(profile)
    rng = random.Random(seed)
    nrng = np.random.default_rng(seed)
    chosen, fired = [], set()
    for spec in prof.get("ops", []):
        name = spec["op"]
        if name not in OPS:
            raise ValueError(f"unknown op {name!r}; have {sorted(OPS)}")
        roll = rng.random()
        group = spec.get("group")
        if roll >= spec.get("p", 1.0) or (group and group in fired):
            continue
        if group:
            fired.add(group)
        params = {k: _sample(rng, v) for k, v in spec.items() if k not in ("op", "p", "group")}
        chosen.append((OPS[name][0], len(chosen), name, params))
    chosen.sort()
    bg = prof.get("background", "white")
    if bg == "mixed":
        bg = rng.choice(["white", "dark"])
    ctx = _Ctx(np.array(image.convert("RGB")), float(dpi), list(fields), rng, nrng)
    if bg == "dark":
        g = rng.uniform(30, 75)
        ctx.fill = (int(g), int(g * 0.96), int(g * 0.92))
    applied = []
    warped = False
    for stage, _, name, params in chosen:
        if stage >= 3 and not warped:
            _warp(ctx)
            warped = True
        if stage >= 6 and prof.get("color", "gray") == "gray":
            _gray(ctx)
        extra = OPS[name][1](ctx, **params)
        if extra is _SKIP:
            continue
        applied.append(_py({"op": name, **params, **(extra or {})}))
    if not warped:
        _warp(ctx)
    if prof.get("color", "gray") == "gray":
        _gray(ctx)
    out = Image.fromarray(ctx.a)
    if prof.get("color", "gray") == "rgb" and out.mode != "RGB":
        out = out.convert("RGB")
    rects, quads, vis = _track(ctx)
    return Result(out, rects, quads, vis, applied, ctx.dpi, [[float(v) for v in row] for row in ctx.M])


# ----------------------------------------------------------------------------------------------- demo


def _demo(out: str, template: str = "T1-sis-year", seed: int = 3) -> None:
    import pymupdf
    from PIL import ImageDraw as _D

    from .records import make_student
    from .templates import render

    doc = render(template, make_student(seed, 2026), 1)
    pdf = pymupdf.open(stream=doc.finish())
    profiles = load_profiles()
    tiles = []
    for name in profiles:
        dpi = pick_dpi(name, seed)
        pm = pdf[0].get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
        base = Image.frombytes("L", (pm.width, pm.height), pm.samples)
        k = dpi / 72
        fields = [Field(tuple(v * k for v in b.rect), "identity" if str(b.locator[1]).startswith("student.") else "value")
                  for b in doc.gt.boxes if b.page == 1]
        res = augment_page(base, dpi, fields, name, seed=7)
        im = res.image.convert("RGB")
        d = _D.Draw(im)
        for r in res.rects:
            if r:
                d.rectangle(r, outline=(255, 0, 0), width=1)
        im = im.resize((560, round(560 * im.height / im.width))) if im.width > 560 else im
        im.thumbnail((560, 720), Image.LANCZOS)
        canvas = Image.new("RGB", (560, 750), (255, 255, 255))
        canvas.paste(im, (0, 28))
        _D.Draw(canvas).text((4, 6), f"{name} @{dpi:.0f}dpi: " + ",".join(o["op"] for o in res.ops)[:90], fill=(0, 0, 0))
        tiles.append(canvas)
    sheet = Image.new("RGB", (560 * 3, 750 * 2), (230, 230, 230))
    for i, t in enumerate(tiles[:6]):
        sheet.paste(t, ((i % 3) * 560, (i // 3) * 750))
    sheet.save(out)
    print(out)


if __name__ == "__main__":
    import sys

    _demo(sys.argv[1] if len(sys.argv) > 1 else "augment_contact_sheet.png")
