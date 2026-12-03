import json

import pytest

from dualpath.domain import AuditEvent
from dualpath.lambda_handler import make_worker_handler

from test_worker_cloud import worker_job  # noqa: F401


def _deliver(service, case_id, job_id, digest, *, attempt=1):
    return make_worker_handler(service)({"Records": [{
        "messageId": "delivery",
        "attributes": {"ApproximateReceiveCount": str(attempt)},
        "body": json.dumps({
            "action": "process", "case_id": case_id, "actor": "worker-test",
            "detail": {"job_id": job_id, "upload_sha256": digest},
        }),
    }]})


def test_superseded_job_leaves_new_request_untouched(worker_job):
    service, case_id, extractor, deliver = worker_job
    queued, digest = service.mark_processing(case_id, "worker-test", job_id="job-2")

    assert deliver(1) == {"batchItemFailures": []}
    assert service.get_case(case_id) == queued
    assert extractor.calls == 0
    assert _deliver(service, case_id, "job-2", digest) == {"batchItemFailures": []}
    assert service.get_case(case_id).status == "processed"
    assert extractor.calls == 1


def test_repeated_success_delivery_preserves_case_version(worker_job):
    service, case_id, extractor, deliver = worker_job
    assert deliver(1) == deliver(2) == {"batchItemFailures": []}
    reviewed = service.store.get(case_id)

    assert deliver(3) == {"batchItemFailures": []}
    assert service.store.get(case_id) == reviewed
    assert extractor.calls == 1


def test_queued_job_cannot_process_after_packet_replacement(worker_job):
    service, case_id, extractor, deliver = worker_job
    replacement = service.attach_packet(case_id, "another.pdf", b"fictional replacement", "worker-test")

    assert deliver(3) == {"batchItemFailures": []}
    assert service.get_case(case_id) == replacement
    assert extractor.calls == 0


def test_old_job_does_not_process_reuploaded_identical_bytes(worker_job):
    service, case_id, extractor, deliver = worker_job
    original_upload = service._latest_upload(service.get_case(case_id))
    original = service.blobs.get(original_upload["blob_key"])
    service.attach_packet(case_id, "another.pdf", b"synthetic replacement", "worker-test")
    reuploaded = service.attach_packet(case_id, "original.pdf", original, "worker-test")
    assert deliver(1) == {"batchItemFailures": []}
    assert service.get_case(case_id) == reuploaded
    assert extractor.calls == 0


def test_review_offers_retry_after_a_stale_claim(worker_job):
    service, case_id, _, _ = worker_job
    case, version = service.store.get(case_id)
    assert not service.review_summary(case_id).processing_retry_available
    queued = next(event for event in reversed(case.audit) if event.kind == "queue_process")
    queued.ts = "2000-01-01T00:00:00+00:00"
    case.audit.append(AuditEvent(kind="extract", actor="worker-test",
                                 detail={"job_id": queued.detail["job_id"], "lease_until": 1}))
    service.store.save(case, expected_version=version)
    assert service.review_summary(case_id).processing_retry_available


def test_claim_is_checked_before_extraction(worker_job, monkeypatch):
    service, case_id, extractor, deliver = worker_job
    process = service.process_case

    def supersede(*args, **kwargs):
        service.mark_processing(case_id, "worker-test", job_id="job-2")
        return process(*args, **kwargs)

    monkeypatch.setattr(service, "process_case", supersede)
    assert deliver(3) == {"batchItemFailures": []}

    case = service.get_case(case_id)
    assert case.status == "processing"
    assert case.audit[-1].detail["job_id"] == "job-2"
    assert extractor.calls == 0


def test_interrupted_claim_is_recovered_after_lease_expires(worker_job, monkeypatch):
    service, case_id, extractor, deliver = worker_job
    case, version = service.store.get(case_id)
    case.audit.append(AuditEvent(kind="extract", actor="worker-test", detail={
        "job_id": "job-1", "outcome": "started", "lease_until": 120,
    }))
    service.store.save(case, expected_version=version)

    monkeypatch.setattr("dualpath.lambda_handler.time.time", lambda: 100)
    assert deliver(2) == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    assert extractor.calls == 0

    monkeypatch.setattr("dualpath.lambda_handler.time.time", lambda: 121)
    assert deliver(3) == {"batchItemFailures": []}
    assert service.get_case(case_id).status == "processed"
    assert extractor.calls == 1


@pytest.mark.parametrize("attempt", [1, 3])
def test_late_error_cannot_end_a_replacement_claim(worker_job, monkeypatch, attempt):
    service, case_id, _, deliver = worker_job

    def interrupted(*args, **kwargs):
        case, version = service.store.get(case_id)
        case.audit.append(AuditEvent(kind="extract", actor="replacement", detail={
            "job_id": "job-1", "outcome": "started", "lease_until": case.audit[-1].detail["lease_until"] + 1,
        }))
        service.store.save(case, expected_version=version)
        raise RuntimeError("invented late failure")

    monkeypatch.setattr(service, "process_case", interrupted)
    assert deliver(attempt) == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}

    case = service.get_case(case_id)
    assert case.status == "processing"
    assert case.audit[-1].actor == "replacement"


def test_final_failure_checks_version_before_saving(worker_job, monkeypatch):
    service, case_id, extractor, deliver = worker_job
    mark_failed = service.mark_failed

    def replace_packet(*args, **kwargs):
        service.attach_packet(case_id, "another.pdf", b"fictional replacement", "worker-test")
        return mark_failed(*args, **kwargs)

    extractor.fail = True
    monkeypatch.setattr(service, "mark_failed", replace_packet)
    assert deliver(3) == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}

    case = service.get_case(case_id)
    assert case.status != "failed"
    assert case.audit[-1].detail["filename"] == "another.pdf"
