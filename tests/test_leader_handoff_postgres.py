"""Use two real processes and a private test lock to check release on exit."""
from contextlib import closing
import multiprocessing
import time
from uuid import uuid4

import psycopg2
import pytest

# Reuse the exact loopback ghost_ci_test guard and override the default DDL
# bootstrap. This test needs only a disposable DB session, never app tables.
from tests.test_shadow_evidence_ledger_postgres import _integration_database_session  # noqa: F401

pytestmark = pytest.mark.integration


def _quiesce_until_exit(control, key):
    from core import leader_lock

    leader_lock.LEADER_LOCK_KEY = key
    assert leader_lock.try_acquire_leader()
    leader_lock.close_background_admission()
    assert not leader_lock.is_leader()
    control.send("quiescent")
    assert control.poll(15) and control.recv() == "exit"
    # Intentionally leave the dedicated PG session owned by this process.


def test_contender_must_wait_for_quiescent_process_exit(request, monkeypatch):
    dsn = request.getfixturevalue("_integration_database_session")
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("SCHEDULER_LEADER_LOCK", "1")
    key = uuid4().int >> 65
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    owner = context.Process(target=_quiesce_until_exit, args=(child, key))
    owner.start()
    child.close()
    try:
        assert parent.poll(10) and parent.recv() == "quiescent"
        with closing(psycopg2.connect(dsn, connect_timeout=3)) as probe, probe.cursor() as cur:
            probe.autocommit = True
            cur.execute("SELECT pg_try_advisory_lock(%s)", (key,))
            assert cur.fetchone() == (False,)
            parent.send("exit")
            owner.join(10)
            assert owner.exitcode == 0
            # The backend may observe the socket closing just after OS exit.
            deadline = time.monotonic() + 5
            while True:
                cur.execute("SELECT pg_try_advisory_lock(%s)", (key,))
                if cur.fetchone() == (True,):
                    break
                assert time.monotonic() < deadline, "session lock survived process exit"
                time.sleep(0.02)
    finally:
        parent.close()
        if owner.is_alive():
            owner.terminate()
        owner.join(5)
        owner.close()
