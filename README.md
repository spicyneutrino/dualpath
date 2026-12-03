# DualPath

DualPath is a proof of concept for the Mississippi AI Innovation Hub. It helps counselors review dual-credit application packets containing applications, high-school transcripts, and placement-test reports.

The counselor workspace brings roster matching, source-page review, corrections, eligibility checks, and PDF export into one workflow. The project also includes a synthetic packet generator and tools for benchmarking document extraction.

## Run locally

Install Python 3.12, [uv](https://docs.astral.sh/uv/), and Node.js with npm. For local OCR, install Tesseract on your PATH.

```sh
uv sync --locked --extra api --extra numbers
npm --prefix frontend ci
npm --prefix frontend run build:workspace
uv run --locked --extra api --extra numbers dualpath serve --mode real --workspace
```

Open <http://127.0.0.1:8000>. The local server uses development authentication and binds to loopback. Use fictional files to try the workflow. The [examples](examples/) show the benchmark configuration, a fictional extracted record, and sample eligibility rules. See the [synthetic data guide](src/dualpath/synth/README.md) to generate sample packets locally.

## Verify

```sh
uv run --locked --extra api --extra numbers pytest -q
npm --prefix frontend run lint
```

The browser suite also requires a locally generated synthetic dataset, Tesseract, and Playwright Chromium. See [the browser test setup](tests/test_browser.py) for prerequisites.

## Source layout

- `frontend/` contains the React counselor workspace.
- `src/dualpath/` contains the FastAPI service, extraction pipelines, and benchmark tools.
- `schemas/` contains the packet field definitions.
- `deploy/app/` contains reference AWS deployment code. The local workflow runs with SQLite and local OCR and requires no AWS account.

The sample rules are fictional. Refer to your institution's policies for eligibility decisions.
