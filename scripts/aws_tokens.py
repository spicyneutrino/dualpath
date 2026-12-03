"""Sign test counselors in through Cognito Managed Login in a headless browser and save their ID tokens for API checks.

The app keeps tokens in memory only; this helper reads the bearer token from the app's own API request headers.
Tokens are written to 0600 files under .cache/deploy/tokens/ (untracked) and are never printed. They expire in 1 hour.
Usage: uv run python scripts/aws_tokens.py --url https://<api-id>.execute-api.us-east-1.amazonaws.com/
"""
import argparse
import json
import os
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def token_for(browser, url: str, email: str, password: str) -> str:
    page = browser.new_page()
    seen: list[str] = []
    page.on("request", lambda r: (h := r.headers.get("authorization", "")).startswith("Bearer ") and seen.append(h[7:]))
    page.goto(url)
    page.get_by_role("button", name=re.compile(r"^Sign in (with Cognito|to DualPath)$")).click()
    page.wait_for_url("**amazoncognito.com/**", timeout=30000)
    page.wait_for_load_state("networkidle")
    page.get_by_label("Email address").fill(email)
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in", exact=True).click()
    page.wait_for_url(url + "**", timeout=30000)
    page.wait_for_load_state("networkidle")
    page.close()
    if not seen:
        raise RuntimeError(f"no bearer token observed for {email}")
    return seen[-1]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--creds", default=str(ROOT / ".cache/deploy/test-users.json"))
    ap.add_argument("--out", default=str(ROOT / ".cache/deploy/tokens"))
    a = ap.parse_args()
    url = a.url.rstrip("/") + "/"
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for email, info in json.loads(Path(a.creds).read_text()).items():
            path = out / f"{email.split('@')[0]}.json"
            path.write_text(json.dumps({"id_token": token_for(browser, url, email, info["password"]),
                                        "school_id": info["school_id"]}))
            path.chmod(0o600)
            print(f"saved token for {email} ({info['school_id']}) -> {path}")
        browser.close()


if __name__ == "__main__":
    main()
