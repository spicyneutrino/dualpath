"""AWS Lambda entrypoints for the DualPath API Gateway HTTP API v2 backend and SQS worker.

Zero extra runtime dependencies: bridges HTTP API v2 events directly into FastAPI's ASGI interface while
attaching `scope["aws.event"]` so `auth.make_principal_dependency("cognito_jwt")` reads only trusted gateway claims.
Never logs document or student text."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

if TYPE_CHECKING:
    from .domain import AuditEvent, StudentCase
    from .service import Service

_TEXT_PREFIXES = ("text/", "application/json", "application/javascript")
_MAX_RECEIVES = 3
# Base64 plus the proxy envelope must fit Lambda's 6 MiB buffered response.
_PACKET_PDF_MAX_BYTES = 4_500_000


def _asgi_scope(event: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    http = event.get("requestContext", {}).get("http", {})
    method = http.get("method", "GET").upper()
    raw_path = event.get("rawPath") or http.get("path") or "/"
    raw_qs = event.get("rawQueryString")
    if raw_qs is None and event.get("queryStringParameters"):
        raw_qs = urlencode(event["queryStringParameters"], doseq=True)
    raw_qs = raw_qs or ""
    headers = [(k.lower().encode("latin-1"), str(v).encode("latin-1"))
               for k, v in (event.get("headers") or {}).items()]
    body_str = event.get("body") or ""
    body = base64.b64decode(body_str) if event.get("isBase64Encoded") else body_str.encode("utf-8")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": raw_path,
        "raw_path": raw_path.encode("latin-1"),
        "query_string": raw_qs.encode("latin-1"),
        "headers": headers,
        "client": (http.get("sourceIp") or "127.0.0.1", 0),
        "server": (event.get("requestContext", {}).get("domainName") or "lambda", 443),
        "aws.event": event,
    }
    return scope, body


async def _invoke_asgi(app: Any, event: dict[str, Any]) -> dict[str, Any]:
    scope, body = _asgi_scope(event)
    sent = False
    status_code = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    finished = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            # The client stays connected until the response is complete. Answering with a disconnect right away
            # makes Starlette's FileResponse cancel its own stream and return an empty body.
            await finished.wait()
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            for k, v in message.get("headers", []):
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                finished.set()

    await app(scope, receive, send)
    raw_body = b"".join(chunks)
    ctype = resp_headers.get("content-type", "")
    is_text = any(ctype.startswith(p) for p in _TEXT_PREFIXES) or "+json" in ctype
    if is_text:
        return {"statusCode": status_code, "headers": resp_headers,
                "body": raw_body.decode("utf-8"), "isBase64Encoded": False}
    return {"statusCode": status_code, "headers": resp_headers,
            "body": base64.b64encode(raw_body).decode("ascii"), "isBase64Encoded": True}


def make_api_handler(app: Any):
    """Wrap a FastAPI ASGI app as an AWS Lambda HTTP API v2 handler."""
    def _handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
        return asyncio.run(_invoke_asgi(app, event))

    return _handler


def _error_label(exc: BaseException) -> str:
    """Exception type plus the AWS error code, never the message: messages can quote document content."""
    seen, label, message = set(), type(exc).__name__, str(exc)
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        code = getattr(exc, "response", {}).get("Error", {}).get("Code") if hasattr(exc, "response") else None
        if code:
            return f"{label} ({code})"
        exc = exc.__cause__ or exc.__context__
    # Pipeline steps re-raise as text; keep only exception class names found in it (identifiers, not content).
    names = list(dict.fromkeys(re.findall(r"\b([A-Z][A-Za-z]*(?:Error|Exception))\b", message)))
    return " / ".join([label, *[n for n in names if n != label]][:4])


def _last_worker_attempt(case: StudentCase) -> AuditEvent | None:
    return next((event for event in reversed(case.audit) if event.detail.get("job_id") and (
        event.kind == "reconcile" or event.kind == "extract"
        and (event.detail.get("outcome") in ("started", "retry") or "error" in event.detail)
    )), None)


def _job_superseded(case: StudentCase, job_id: str, upload_sha: str | None) -> bool:
    queued = next((event for event in reversed(case.audit) if event.kind == "queue_process"), None)
    upload = next((event for event in reversed(case.audit) if event.kind == "upload"), None)
    latest_intent = next((event for event in reversed(case.audit)
                         if event.kind in ("queue_process", "upload", "label_page")), None)
    return (
        case.merged_into is not None
        or case.status == "approved"
        or (queued is not None and queued.detail.get("job_id") not in (None, job_id))
        or (queued is not None and latest_intent is not queued)
        or (upload is not None and upload_sha is not None and upload.detail["sha256"] != upload_sha)
    )


def make_worker_handler(service: Service):
    """Wrap a `Service` as an SQS-triggered Lambda worker with idempotent redelivery & failure recovery."""
    from .domain import AuditEvent
    from .runtime import track_job_spend
    from .store import StaleCaseError

    def _handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
        failures = []
        for record in event.get("Records", []):
            msg_id = record["messageId"]
            started = time.perf_counter()
            error_type = None
            case_id = school_id = None
            attempt = 1
            outcome = "retry"
            claim = None
            claim_version = None
            with track_job_spend() as spend:
                try:
                    attempt = int(record.get("attributes", {}).get("ApproximateReceiveCount", 1))
                    job = json.loads(record["body"])
                    detail = job.get("detail") or {}
                    job_id = detail.get("job_id") or msg_id
                    upload_sha = detail.get("upload_sha256")
                    actor = job.get("actor", "worker")
                    if job.get("action") != "process":
                        raise ValueError("Unsupported worker action")
                    case, version = service.store.get(job["case_id"])
                    case_id, school_id = case.id, case.school_id
                    spend.case_id = case_id
                    last_attempt = _last_worker_attempt(case)
                    active = last_attempt is not None and last_attempt.detail.get("lease_until", 0) > time.time()
                    if _job_superseded(case, job_id, upload_sha):
                        outcome = "superseded"
                        continue
                    if service._job_completed(case, job_id, upload_sha):
                        duplicate = {"job_id": job_id, "outcome": "duplicate"}
                        if not active and not any(e.kind == "extract" and e.detail == duplicate for e in case.audit):
                            case.audit.append(AuditEvent(kind="extract", actor=actor, detail=duplicate))
                            try:
                                service.store.save(case, expected_version=version)
                            except StaleCaseError:
                                pass
                        outcome = "duplicate"
                        continue
                    if active:
                        failures.append({"itemIdentifier": msg_id})
                        outcome = "in_progress"
                        continue
                    remaining = context.get_remaining_time_in_millis() / 1000 if context is not None else 300
                    claim = AuditEvent(kind="extract", actor=actor, detail={
                        "job_id": job_id, "outcome": "started", "lease_until": time.time() + remaining,
                    })
                    case.audit.append(claim)
                    claim_version = service.store.save(case, expected_version=version)
                    service.process_case(case_id, actor, job_id=job_id, expected_upload_sha256=upload_sha,
                                         retry_extraction_errors=True, expected_version=claim_version)
                    outcome = "processed"
                except Exception as exc:
                    error_type = _error_label(exc)
                    final = attempt >= _MAX_RECEIVES
                    outcome = "failed" if final else "retry"
                    try:
                        if claim_version is not None:
                            case, version = service.store.get(case_id)
                            if _job_superseded(case, job_id, upload_sha):
                                outcome = "superseded"
                            elif service._job_completed(case, job_id, upload_sha):
                                outcome = "duplicate"
                            elif _last_worker_attempt(case) == claim:
                                if final:
                                    service.mark_failed(case_id, actor, error_type, job_id=job_id,
                                                        expected_version=version)
                                else:
                                    case.audit.append(AuditEvent(kind="extract", actor=actor, detail={
                                        "job_id": job_id, "outcome": "retry", "error": error_type,
                                    }))
                                    service.store.save(case, expected_version=version)
                    except Exception:
                        outcome = "failure_record_error"
                    if outcome not in ("superseded", "duplicate"):
                        failures.append({"itemIdentifier": msg_id})
                finally:
                    print(json.dumps({
                        "case_id": case_id, "school_id": school_id, "attempt": attempt, "outcome": outcome,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                        "call_count": spend.call_count, "cost_usd": round(spend.cost_usd, 12),
                        "error_type": error_type,
                    }), flush=True)
        return {"batchItemFailures": failures}

    return _handler


def _resolve_package_path(raw: str) -> Path:
    p = Path(raw)
    if p.exists():
        return p
    alt = Path(__file__).resolve().parents[1] / raw
    return alt if alt.exists() else p


def build_aws_service_from_env(env: dict[str, str] | None = None, *,
                               ddb_client: Any = None, s3_client: Any = None) -> Service:
    """Build a cloud-backed `Service` from environment variables. Refuses local dev auth or implicit fixture mode."""
    cfg = os.environ if env is None else env
    auth_mode = cfg.get("DUALPATH_AUTH_MODE", "")
    if auth_mode != "cognito_jwt":
        raise ValueError("Cloud Lambda deployment requires DUALPATH_AUTH_MODE=cognito_jwt")
    mode = cfg.get("DUALPATH_MODE", "real")
    if mode != "real":
        raise ValueError("Cloud Lambda deployment only permits DUALPATH_MODE=real")
    table = cfg.get("DUALPATH_TABLE", "").strip()
    bucket = cfg.get("DUALPATH_BUCKET", "").strip()
    if not table or not bucket:
        raise ValueError("DUALPATH_TABLE and DUALPATH_BUCKET are required")
    from . import rules
    from .aws_store import DynamoDbCaseStore, S3BlobStore
    from .extractors.adapters import get_extractor
    from .schema import RecordSpec
    from .service import Service
    from .workflow import build_pipeline

    extractor_names = [x.strip() for x in cfg.get("DUALPATH_EXTRACTOR", "nova-lite-tiled").split(",") if x.strip()]
    extractors = [get_extractor(name) for name in extractor_names]
    spec = RecordSpec.load(_resolve_package_path(cfg.get("DUALPATH_SPEC", "schemas/synthetic_packet.yaml")))
    rules_path = cfg.get("DUALPATH_RULES", "").strip()
    ruleset = rules.load_ruleset(_resolve_package_path(rules_path)) if rules_path else None
    approvals = [_resolve_package_path(p.strip()) for p in cfg.get("DUALPATH_CLOUD_APPROVALS", "").split(",") if p.strip()]
    pipeline = build_pipeline(extractors, ruleset, [], spec, mode="real")
    return Service(
        DynamoDbCaseStore(table, client=ddb_client),
        S3BlobStore(bucket, client=s3_client),
        pipeline,
        spec,
        mode="real",
        approval_manifests=approvals,
    )


def build_aws_app_from_env(env: dict[str, str] | None = None, *,
                           ddb_client: Any = None, s3_client: Any = None, sqs_client: Any = None):
    from .api import create_app
    from .auth import make_principal_dependency
    from .aws_store import DynamoDbCohortStore, DynamoDbImportPreviewStore, SqsJobQueue
    from .courses import load_course_configs

    cfg = os.environ if env is None else env
    courses_root = cfg.get("DUALPATH_COURSES_ROOT", "").strip()
    root = _resolve_package_path(courses_root) if courses_root else None
    course_configs = load_course_configs(root) if root is not None and root.is_dir() else None
    if courses_root and course_configs is None:
        print(f"course configuration root {courses_root!r} not found; course eligibility disabled", flush=True)
    for pair in cfg.get("DUALPATH_COURSES_SCHOOLS", "").split(","):
        alias, _, target = (part.strip() for part in pair.partition("="))
        if alias and target:
            if course_configs and target in course_configs:
                course_configs[alias] = course_configs[target]
            else:
                print(f"DUALPATH_COURSES_SCHOOLS: no course configuration for {target!r}", flush=True)
    svc = build_aws_service_from_env(cfg, ddb_client=ddb_client, s3_client=s3_client)
    table = cfg["DUALPATH_TABLE"].strip()
    cohort_store = DynamoDbCohortStore(table, client=ddb_client)
    preview_store = DynamoDbImportPreviewStore(table, blob_store=svc.blobs, client=ddb_client)
    qurl = cfg.get("DUALPATH_QUEUE_URL", "").strip()
    queue = SqsJobQueue(qurl, client=sqs_client) if qurl else None
    cognito = None
    if cfg.get("DUALPATH_COGNITO_ISSUER") and cfg.get("DUALPATH_COGNITO_CLIENT_ID"):
        cognito = {
            "authority": cfg["DUALPATH_COGNITO_ISSUER"].strip(),
            "client_id": cfg["DUALPATH_COGNITO_CLIENT_ID"].strip(),
            "domain": cfg.get("DUALPATH_COGNITO_DOMAIN", "").strip(),
            "redirect_uri": cfg.get("DUALPATH_COGNITO_REDIRECT_URI", "").strip(),
            "scope": "openid email profile",
        }
    return create_app(
        svc,
        principal_dependency=make_principal_dependency("cognito_jwt"),
        auth_mode="cognito_jwt",
        cohort_store=cohort_store,
        preview_store=preview_store,
        job_queue=queue,
        cognito_config=cognito,
        course_configs=course_configs,
        workspace_home=cfg.get("DUALPATH_WEB_FRONTEND") == "workspace",
        packet_pdf_max_bytes=_PACKET_PDF_MAX_BYTES,
    )


_CACHED_API = None
_CACHED_WORKER = None


def api_handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    global _CACHED_API
    if _CACHED_API is None:
        _CACHED_API = make_api_handler(build_aws_app_from_env())
    return _CACHED_API(event, context)


def worker_handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    global _CACHED_WORKER
    if _CACHED_WORKER is None:
        _CACHED_WORKER = make_worker_handler(build_aws_service_from_env())
    return _CACHED_WORKER(event, context)
