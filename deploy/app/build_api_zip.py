"""Build the lightweight Python 3.12 API Lambda ZIP artifact (no Tesseract, no matplotlib, no numpy)."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / ".cache" / "deploy" / "api.zip"
COURSE_FILES = {"rules.yaml", "catalog.yaml", "crosswalk.yaml"}
PACKAGES = [
    "fastapi",
    "starlette",
    "pydantic",
    "pydantic-core",
    "pyyaml",
    "python-multipart",
    "openpyxl",
    "numbers-parser",
    "pillow",
    "pymupdf",
    "pytesseract",
]


def _build_workspace(source: Path, workdir: Path, destination: Path) -> None:
    workdir.mkdir()
    for name in ("index.html", "package.json", "package-lock.json", "vite.config.ts",
                 "tsconfig.json", "tsconfig.app.json", "tsconfig.node.json"):
        shutil.copy2(source / name, workdir / name)
    shutil.copytree(source / "src", workdir / "src")
    subprocess.run(["npm", "ci", "--include=dev", "--no-audit", "--no-fund"], check=True, cwd=workdir)
    subprocess.run(
        ["npm", "run", "build", "--", "--outDir", str(destination), "--emptyOutDir",
         "--base", "/vendor/workspace/"],
        check=True, cwd=workdir,
    )
    vendor = destination.parent / "vendor" / "workspace"
    vendor.mkdir()
    (destination / "assets").rename(vendor / "assets")


def build(out: Path = OUT, *, workspace: bool = False) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dualpath-api-zip-") as tmp:
        stage = Path(tmp) / "pkg"
        stage.mkdir()
        # Every version comes from uv.lock (an unpinned install once gave the worker a years-old botocore).
        lock = Path(tmp) / "constraints.txt"
        subprocess.run(
            ["uv", "export", "--frozen", "--no-dev", "--no-hashes", "--extra", "api", "--extra", "numbers",
             "--no-emit-project", "--output-file", str(lock), "--quiet"],
            check=True, cwd=ROOT,
        )
        subprocess.run(
            [
                "uv", "pip", "install",
                "--python-platform", "x86_64-manylinux_2_28",
                "--python-version", "3.12",
                "--target", str(stage),
                "--constraint", str(lock),
                "--quiet",
                *PACKAGES,
            ],
            check=True,
            cwd=ROOT,
        )
        # The release builds its own workspace instead of packaging locally staged assets.
        shutil.copytree(ROOT / "src" / "dualpath", stage / "dualpath",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "synth", "workspace"))
        if workspace:
            _build_workspace(ROOT / "frontend", Path(tmp) / "frontend",
                             stage / "dualpath" / "web" / "workspace")
        shutil.copytree(ROOT / "schemas", stage / "schemas")
        shutil.copytree(ROOT / "examples", stage / "examples")
        # Course configuration only (public program rules, catalog, crosswalk, offerings; no student records).
        # The rest of institutions/ stays local.
        for src in sorted((ROOT / "institutions").glob("*/*.yaml")) + sorted((ROOT / "institutions").glob("*/partners/*/*.yaml")):
            if src.name in COURSE_FILES or src.name.startswith("offerings-"):
                dest = stage / src.relative_to(ROOT)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
        (stage / "benchmarks").mkdir(exist_ok=True)
        shutil.copy2(ROOT / "benchmarks" / "pricing.yaml", stage / "benchmarks" / "pricing.yaml")

        # Strip caches, tests, and unused transitive ML/layout packages pulled in by optional extras.
        unused_top = (
            "onnxruntime", "networkx", "sympy", "mpmath",
            "flatbuffers", "coloredlogs", "humanfriendly", "pygments", "setuptools", "pip",
        )
        for name in unused_top:
            target = stage / name
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
        for pattern in ("__pycache__", "*.dist-info", "tests"):
            for p in stage.rglob(pattern):
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)

        unzipped = 0
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for file in sorted(stage.rglob("*")):
                if file.is_file():
                    unzipped += file.stat().st_size
                    zf.write(file, file.relative_to(stage))

        zipped_mb = out.stat().st_size / (1024 * 1024)
        unzipped_mb = unzipped / (1024 * 1024)
        print(f"Built {out}: {zipped_mb:.1f} MB zipped, {unzipped_mb:.1f} MB unzipped")
        if unzipped_mb >= 250:
            raise RuntimeError(f"Unzipped API Lambda size {unzipped_mb:.1f} MB exceeds 250 MB limit")
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path, nargs="?", default=OUT)
    parser.add_argument("--workspace", action="store_true", help="Build and include the counselor workspace.")
    args = parser.parse_args()
    build(args.out, workspace=args.workspace)
