from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Barrier, Lock

import pytest

from dualpath.aws_store import DynamoDbCaseStore
from dualpath.domain import StudentCase
from dualpath.store import SqliteCaseStore, StaleCaseError
from test_aws_store import FakeDdb


class ConcurrentFakeDdb(FakeDdb):
    def __init__(self):
        super().__init__()
        self.transaction_lock = Lock()

    def transact_write_items(self, *, TransactItems):
        with self.transaction_lock:
            return super().transact_write_items(TransactItems=TransactItems)


@pytest.fixture(params=["sqlite", "dynamodb"])
def stores(request, tmp_path):
    if request.param == "dynamodb":
        client = ConcurrentFakeDdb()
        yield DynamoDbCaseStore("cases", client=client), DynamoDbCaseStore("cases", client=client)
    else:
        with ExitStack() as stack:
            first = SqliteCaseStore(tmp_path / "cases.sqlite")
            stack.callback(first.close)
            second = SqliteCaseStore(tmp_path / "cases.sqlite")
            stack.callback(second.close)
            yield first, second


@pytest.mark.parametrize("stale_id", ["roster", "packet"])
def test_assignment_rolls_back_if_either_case_has_changed(stores, stale_id):
    store, other_store = stores
    target = StudentCase(id="roster", status="roster_only")
    packet = StudentCase(id="packet", status="processed")
    target_version = store.save(target, expected_version=None)
    packet_version = store.save(packet, expected_version=None)

    changed, version = other_store.get(stale_id)
    changed.dual_credit_participating = True
    other_store.save(changed, expected_version=version)
    before = {case_id: store.get(case_id) for case_id in (target.id, packet.id)}

    target.status = "processed"
    packet.merged_into = target.id
    with pytest.raises(StaleCaseError, match=stale_id):
        store.assign_packet(target, packet, target_version=target_version, packet_version=packet_version)

    assert {case_id: store.get(case_id) for case_id in before} == before


def test_two_assignments_can_only_move_the_packet_once(stores):
    first, second = stores
    school = "invented-school"
    packet = StudentCase(id="packet", status="processed", school_id=school)
    first.save(packet, expected_version=None)
    targets = [StudentCase(id=case_id, status="roster_only", school_id=school) for case_id in ("one", "two")]
    for target in targets:
        first.save(target, expected_version=None)

    ready = Barrier(2, timeout=5)

    def assign(store, target_id):
        target, target_version = store.get(target_id)
        source, packet_version = store.get(packet.id)
        target.status = source.status
        source.merged_into = target.id
        ready.wait()
        try:
            store.assign_packet(target, source, target_version=target_version, packet_version=packet_version)
        except StaleCaseError:
            return None
        return target.id

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(assign, store, target.id) for store, target in zip((first, second), targets)]
        results = [job.result() for job in jobs]

    winner, = [case_id for case_id in results if case_id is not None]
    saved_packet, packet_version = first.get(packet.id)
    assert (saved_packet.merged_into, packet_version) == (winner, 2)
    for target in targets:
        saved, version = first.get(target.id)
        assert (saved.status, version) == (("processed", 2) if target.id == winner else ("roster_only", 1))
    rows, _ = first.query_school_summaries(school, status="processed")
    assert [row["case_id"] for row in rows] == [winner]
