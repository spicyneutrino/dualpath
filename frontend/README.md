# DualPath counselor workspace

Install the frontend dependencies and stage the compiled, same-origin assets for FastAPI.

```sh
npm --prefix frontend ci
npm --prefix frontend run build:workspace
uv run --extra api --extra numbers dualpath serve --mode fixture --workspace --courses-root examples/courses --data-dir data/workspace-demo
```

The workspace opens at `http://127.0.0.1:8000/` with `--workspace`. Without the flag, the existing app opens at `/` and the compiled workspace is available at `/workspace/`. Both use the same local case store. Fixture mode requires invented packets. Use a separate `--data-dir` for browser verification.

`build:workspace` stages the Vite output under the Python package. Build it before creating a wheel that should contain the workspace. Node is only needed to build the assets. API requests, packet previews, fonts, and application assets use the app origin.

Build a Lambda ZIP with the workspace from a clean checkout.

```sh
uv run python deploy/app/build_api_zip.py --workspace .cache/deploy/api-workspace.zip
```

The ZIP builder installs frontend dependencies from `package-lock.json` in a temporary directory. For an AWS release, `DUALPATH_WEB_FRONTEND=workspace` tells `deploy/app/deploy.sh` to build that variant and serve it at the existing Cognito callback URL. The default release is `legacy`.
