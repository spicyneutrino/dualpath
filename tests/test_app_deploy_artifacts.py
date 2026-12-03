"""Offline structural and security-invariant checks for deploy/app/template.yaml."""

from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree

import yaml

TEMPLATE = Path(__file__).resolve().parents[1] / "deploy" / "app" / "template.yaml"


class _CfnLoader(yaml.SafeLoader):
    pass


for _tag in ("!Sub", "!Ref", "!GetAtt", "!Not", "!Equals", "!If"):
    _CfnLoader.add_constructor(_tag, lambda loader, node: loader.construct_scalar(node)
                               if isinstance(node, yaml.ScalarNode) else loader.construct_sequence(node))


def _load() -> dict:
    return yaml.load(TEMPLATE.read_text(), Loader=_CfnLoader)


def test_app_template_enforces_cognito_jwt_and_never_exposes_x_actor():
    doc = _load()
    raw = TEMPLATE.read_text()
    assert "X-Actor" not in raw or "No X-Actor" in raw
    api = doc["Resources"]["HttpApi"]["Properties"]
    assert api["Auth"]["DefaultAuthorizer"] == "CognitoJwt"
    assert "CognitoJwt" in api["Auth"]["Authorizers"]
    assert doc["Resources"]["UserPool"]["Properties"]["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
    assert doc["Resources"]["UserPoolClient"]["Properties"]["GenerateSecret"] is False
    for fn in ("ApiFunction", "WorkerFunction"):
        env = doc["Resources"][fn]["Properties"]["Environment"]["Variables"]
        assert env["DUALPATH_AUTH_MODE"] == "cognito_jwt"


def test_workspace_release_is_opt_in_and_reuses_the_public_vendor_route():
    doc = _load()
    frontend = doc["Parameters"]["WebFrontend"]
    assert frontend["Default"] == "legacy"
    assert set(frontend["AllowedValues"]) == {"legacy", "workspace"}
    api = doc["Resources"]["ApiFunction"]["Properties"]
    assert api["Environment"]["Variables"]["DUALPATH_WEB_FRONTEND"] == "WebFrontend"
    events = [event["Properties"] for event in api["Events"].values()]
    vendor = next(event for event in events if event["Path"] == "/vendor/{proxy+}")
    assert vendor["Method"] == "GET" and vendor["Auth"]["Authorizer"] == "NONE"
    assert all(not event["Path"].startswith("/workspace") for event in events)
    proxy = next(event for event in events if event["Path"] == "/{proxy+}")
    assert proxy["Method"] == "ANY" and "Auth" not in proxy


def test_managed_login_uses_a_custom_form_logo_that_fits_cognito():
    branding = _load()["Resources"]["ManagedLoginBranding"]["Properties"]
    assert branding["UseCognitoProvidedValues"] is False
    assert branding["Settings"]["components"]["form"]["logo"]["enabled"] is True
    logo = next(asset for asset in branding["Assets"] if asset["Category"] == "FORM_LOGO")
    svg = ElementTree.fromstring(logo["Bytes"]["Fn::Base64"])
    assert 1 <= float(svg.attrib["width"]) / float(svg.attrib["height"]) <= 4


def test_app_template_uses_private_s3_and_pay_per_request_dynamodb():
    doc = _load()
    pab = doc["Resources"]["PacketBucket"]["Properties"]["PublicAccessBlockConfiguration"]
    assert pab == {
        "BlockPublicAcls": True, "BlockPublicPolicy": True,
        "IgnorePublicAcls": True, "RestrictPublicBuckets": True,
    }
    sse = doc["Resources"]["PacketBucket"]["Properties"]["BucketEncryption"]["ServerSideEncryptionConfiguration"]
    assert sse[0]["ServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"
    tbl = doc["Resources"]["CasesTable"]["Properties"]
    assert tbl["BillingMode"] == "PAY_PER_REQUEST"
    assert tbl["TimeToLiveSpecification"] == {"AttributeName": "expires_at", "Enabled": True}
    gsi_names = {g["IndexName"] for g in tbl["GlobalSecondaryIndexes"]}
    assert gsi_names == {"gsi_cohort", "gsi_school"}
    assert doc["Resources"]["ProcessQueue"]["Properties"]["SqsManagedSseEnabled"] is True
    assert doc["Resources"]["UserPoolDomain"]["Properties"]["ManagedLoginVersion"] == 2
