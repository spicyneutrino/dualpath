import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest


WEB = Path(__file__).resolve().parents[1] / "src" / "dualpath" / "web"
CONTRACT = {
    "/auth/config",
    "/settings",
    "/uploads/presign",
    "/cases/from-s3",
    "/packets/unmatched",
    "/cohorts",
    "/cohorts/{id}/students",
    "/cohorts/{id}/imports/preview",
    "/cohorts/{id}/imports/{previewId}/confirm",
    "/cases",
    "/cases/{id}",
    "/cases/{id}/courses",
    "/cases/{id}/attach",
    "/cases/{id}/attach-s3",
    "/cases/{id}/candidates",
    "/cases/{id}/assign",
    "/cases/{id}/process",
    "/cases/{id}/source",
    "/cases/{id}/pages/{n}.png",
    "/cases/{id}/corrections",
    "/cases/{id}/issues/{index}/resolve",
    "/cases/{id}/match",
    "/cases/{id}/link-identity",
    "/cases/{id}/participating",
    "/cases/{id}/context",
    "/cases/{id}/participations",
    "/cases/{id}/approve",
    "/cases/{id}/rules/reevaluate",
    "/cases/{id}/reopen",
    "/cases/{id}/audit",
    "/cases/{id}/summary.pdf",
    "/cases/{id}/packet.pdf",
}


class AssetParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.assets = set()
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        assert not any(name.startswith("on") or name in {"style", "srcdoc"} for name in attributes)
        assert tag not in {"base", "style"}
        if tag == "script":
            assert attributes.get("src")
            self.in_script = True
        for name in {"href", "src", "action", "formaction", "poster"} & attributes.keys():
            url = urlsplit(attributes[name])
            assert not url.scheme and not url.netloc
            if url.path:
                self.assets.add(url.path.lstrip("/"))
        assert "srcset" not in attributes

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            assert not data.strip()


@pytest.mark.parametrize("name", ["index.html", "app.js", "style.css"])
def test_review_assets_have_no_external_urls_or_html_injection(name):
    content = (WEB / name).read_text()
    assert not re.search(r"https?://|innerHTML", content, re.IGNORECASE)
    if name == "style.css":
        assert not re.search(r"@import|url\(", content, re.IGNORECASE)


def test_review_shell_loads_only_local_assets_and_has_no_inline_code():
    parser = AssetParser()
    parser.feed((WEB / "index.html").read_text())
    assert parser.assets == {"app.js", "style.css", "favicon.ico", "vendor/oidc-client-ts.min.js"}


def test_review_api_paths_match_the_contract():
    script = (WEB / "app.js").read_text()
    paths = set(re.findall(r"""['"`](/[^'"`\s]*)['"`]""", script))
    paths = {re.sub(r"\$\{encodeURIComponent\((\w+)\)\}", r"{\1}", path) for path in paths}
    paths = {re.sub(r"\$\{(\w+)\}", r"{\1}", path) for path in paths}
    assert paths == CONTRACT - {"/cases/{id}/source"}


def test_course_eligibility_panel_has_disclosures_and_a_local_failure_state():
    script = (WEB / "app.js").read_text()
    assert 'loadCourses(courseContent, id, selectedTerm)' in script
    assert 'new URLSearchParams({ term })' in script
    assert 'setAttribute("aria-expanded", String(!details.hidden))' in script
    assert 'setAttribute("aria-controls", details.id)' in script
    assert 'Course eligibility is unavailable.' in script
