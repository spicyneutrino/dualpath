"""Load documents as page images. Only pages listed in a cloud-approval manifest may be sent to AWS."""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

import pymupdf
from PIL import Image

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff"}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Page:
    number: int  # 1-based
    png: bytes

    @cached_property
    def sha256(self) -> str:
        return sha256(self.png)

    def image(self) -> Image.Image:
        return Image.open(io.BytesIO(self.png))

    def jpeg(self, max_side: int = 2000, quality: int = 85, rotate: int = 0) -> bytes:
        """Downscaled JPEG for model input. `rotate` is counter-clockwise degrees."""
        im = self.image().convert("L")
        if rotate:
            im = im.rotate(rotate, expand=True)
        im.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality)
        return buf.getvalue()


@dataclass(frozen=True)
class Document:
    id: str
    path: Path
    pages: tuple[Page, ...]
    cloud_approved: frozenset[str]  # page sha256s cleared by the privacy gate
    cloud_services: frozenset[str] = frozenset()  # AWS services the gate approved, e.g. {"bedrock"}
    page_services: dict[str, frozenset[str]] | None = None  # optional per-page-sha256 approved services

    @cached_property
    def sha256(self) -> str:
        return sha256(self.path.read_bytes()) if self.path.is_file() else sha256(
            b"".join(p.png for p in self.pages)
        )

    def page(self, number: int) -> Page:
        return self.pages[number - 1]

    def assert_cloud_ok(self, *pages: Page, service: str) -> None:
        if service not in self.cloud_services:
            raise PermissionError(f"{self.id} is not approved for {service}; approved: {sorted(self.cloud_services)}")
        for p in pages or self.pages:
            if p.sha256 not in self.cloud_approved:
                raise PermissionError(
                    f"{self.id} page {p.number} is not in the cloud-approval manifest; "
                    "run the privacy gate before sending it to AWS"
                )
            if self.page_services is not None and service not in self.page_services.get(p.sha256, frozenset()):
                raise PermissionError(
                    f"{self.id} page {p.number} is not approved for {service}; "
                    f"approved for this page: {sorted(self.page_services.get(p.sha256, frozenset()))}"
                )


def render_pdf(path: Path, dpi: int = 300) -> list[bytes]:
    with pymupdf.open(path) as pdf:
        return [pg.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY).tobytes("png") for pg in pdf]


def _read_approvals(manifests: Sequence[Path]) -> tuple[frozenset[str], frozenset[str], dict[str, frozenset[str]] | None]:
    per_page: dict[str, set[str]] = {}
    all_services: set[str] = set()
    for manifest in manifests:
        if not manifest.is_file():
            continue
        gate = json.loads(manifest.read_text())
        svcs = set(gate.get("services", []))
        all_services |= svcs
        for digest in gate.get("page_sha256", []):
            per_page.setdefault(digest, set()).update(svcs)
    if not per_page and not all_services:
        return frozenset(), frozenset(), None
    frozen = {digest: frozenset(svcs) for digest, svcs in per_page.items()}
    return frozenset(frozen), frozenset(all_services), frozen


def load(path: str | Path, doc_id: str | None = None, dpi: int = 300,
         approval_manifests: Sequence[str | Path] | None = None) -> Document:
    """A PDF, a single image, or a directory of page images (sorted by name)."""
    path = Path(path)
    if path.is_dir():
        blobs = [p.read_bytes() for p in sorted(path.iterdir()) if p.suffix.lower() in IMAGE_SUFFIXES]
    elif path.suffix.lower() == ".pdf":
        blobs = render_pdf(path, dpi)
    else:
        blobs = [path.read_bytes()]
    manifests = [(path if path.is_dir() else path.parent) / "cloud-approved.json"]
    if approval_manifests:
        manifests.extend(Path(m) for m in approval_manifests)
    approved, services, per_page = _read_approvals(manifests)
    return Document(
        id=doc_id or path.stem,
        path=path,
        pages=tuple(Page(i + 1, b) for i, b in enumerate(blobs)),
        cloud_approved=approved,
        cloud_services=services,
        page_services=per_page if len(manifests) > 1 else None,
    )


def mask(png: bytes, rects: list[list[int]]) -> bytes:
    """Burn opaque black rectangles into a page image (x0, y0, x1, y1 in pixels)."""
    im = Image.open(io.BytesIO(png)).convert("L")
    for x0, y0, x1, y1 in rects:
        im.paste(0, (x0, y0, x1, y1))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def write_cloud_copy(src: Path, out_dir: Path, masks: dict[str, list[list[int]]], note: str,
                     services: list[str], dpi: int = 300) -> Path:
    """Render `src`, burn in masks keyed by 1-based page number, write page PNGs plus the approval manifest."""
    out_dir.mkdir(parents=True, exist_ok=True)
    shas = []
    for i, png in enumerate(render_pdf(src, dpi), start=1):
        png = mask(png, masks.get(str(i), []))
        (out_dir / f"page-{i:02d}.png").write_bytes(png)
        shas.append(sha256(png))
    manifest = out_dir / "cloud-approved.json"
    manifest.write_text(json.dumps({"source_sha256": sha256(src.read_bytes()), "dpi": dpi,
                                    "masks": masks, "note": note, "services": services, "page_sha256": shas}, indent=2))
    return manifest
