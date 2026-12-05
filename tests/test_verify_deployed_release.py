import types

import pytest
import requests

from scripts import check_error_signatures, verify_deployed_release as release, verify_health_audit

SHA = "a" * 40
ID = (SHA, "test-deployment")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("EXPECTED_SHA", SHA)
    monkeypatch.delenv("BASE_URL", raising=False)
    monkeypatch.delenv("CRON_SECRET", raising=False)

    def unexpected(*args, **kwargs):
        pytest.fail("unmocked I/O")

    monkeypatch.setattr(release.requests, "get", unexpected)
    monkeypatch.setattr(release.subprocess, "run", unexpected)
    monkeypatch.setattr(release.requests, "request", unexpected)


@pytest.mark.parametrize("payload", [
    {"ok": True, "git_sha": "b" * 40, "deploy_id": ID[1]},
    {"ok": True, "git_sha": SHA[:7], "deploy_id": ID[1]},
    {"ok": True, "git_sha": SHA, "deploy_id": "unset"},
    {"ok": True, "git_sha": SHA, "deploy_id": ""},
    {"ok": False, "git_sha": SHA, "deploy_id": ID[1]},
    [],
])
def test_identity_rejects_invalid_payload(monkeypatch, payload):
    monkeypatch.setattr(release.requests, "get", lambda *args, **kw:
        types.SimpleNamespace(status_code=200, json=lambda: payload))
    with pytest.raises(RuntimeError):
        release._identity(release.PRODUCTION_ORIGIN, SHA)


@pytest.mark.parametrize("mode", ["wrong", "offline", "identity-churn"])
def test_never_ready_calls_no_checks(monkeypatch, mode):
    clock = [0]
    monkeypatch.setattr(release.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(release.time, "sleep", lambda n: clock.__setitem__(0, clock[0] + n))

    def version(*args):
        if mode == "wrong":
            raise RuntimeError("wrong SHA")
        if mode == "offline":
            raise requests.Timeout()
        return SHA, str(clock[0])

    monkeypatch.setattr(release, "_identity", version)
    assert release.main() == 1
    assert clock[0] == 900


def test_streak_resets_after_bad_identity(monkeypatch):
    clock = [0]
    sequence = iter([ID, ID, None, ID, ID, (SHA, "replacement"),
                     (SHA, "replacement"), (SHA, "replacement")])
    monkeypatch.setattr(release.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(release.time, "sleep", lambda n: clock.__setitem__(0, clock[0] + n))

    def version(*args):
        record = next(sequence)
        if record is None:
            raise requests.Timeout()
        return record

    monkeypatch.setattr(release, "_identity", version)
    assert release._wait(release.PRODUCTION_ORIGIN, SHA) == (SHA, "replacement")
    assert clock[0] == 35


def run_checks(monkeypatch, fail_check=None, fail_identity=None):
    steps = []

    def identity(*args):
        steps.append("identity")
        if steps.count("identity") == fail_identity:
            return SHA, "replacement"
        return ID

    def run(command, *, check, env):
        steps.append(command[-1])
        return types.SimpleNamespace(returncode=int(command[-1] == fail_check))

    monkeypatch.setattr(release, "_wait", lambda *_: ID)
    monkeypatch.setattr(release, "_identity", identity)
    monkeypatch.setattr(release.subprocess, "run", run)
    return release.main(), steps


def test_every_gate_runs_once_and_is_bracketed(monkeypatch):
    status, steps = run_checks(monkeypatch)
    assert status == 0
    assert steps == [part for check in release.CHECKS for part in ("identity", check[-1], "identity")]


@pytest.mark.parametrize("fail_identity,n_checks", [(4, 2), (5, 2), (8, 4)])
def test_replacement_deploy_same_sha_holds(monkeypatch, fail_identity, n_checks):
    status, steps = run_checks(monkeypatch, fail_identity=fail_identity)
    assert status == 1
    assert len([s for s in steps if s != "identity"]) == n_checks


def test_protected_gate_failure_is_not_retried(monkeypatch):
    status, steps = run_checks(monkeypatch, fail_check="scripts/verify_health_audit.py")
    assert status == 1
    assert steps.count("scripts/verify_health_audit.py") == 1
    assert "scripts/check_error_signatures.py" not in steps


def test_manual_untrusted_base_cannot_receive_secret(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("BASE_URL", "https://example.test")
    monkeypatch.setenv("CRON_SECRET", "synthetic-only")
    assert release.main() == 1


def test_manual_without_secret_remains_diagnostic(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("BASE_URL", "https://example.test")
    status, steps = run_checks(monkeypatch)
    assert status == 0
    assert steps == [check[-1] for check in release.CHECKS]
    assert "no credentialed checks or exact push commit attestation" in capsys.readouterr().out


@pytest.mark.parametrize("script", [verify_health_audit, check_error_signatures])
def test_protected_requests_never_follow_redirects(monkeypatch, script):
    calls = []

    def request(**kwargs):
        calls.append(kwargs)
        return types.SimpleNamespace(status_code=307)

    monkeypatch.setattr(requests, "request", request)
    with pytest.raises(RuntimeError, match="Unexpected redirect"):
        script._fetch_json(release.PRODUCTION_ORIGIN + "/api/health/audit",
                           method="POST", headers={"X-Cron-Secret": "synthetic-only"})
    assert len(calls) == 1 and calls[0]["allow_redirects"] is False


@pytest.mark.parametrize("base", [release.PRODUCTION_ORIGIN, "https://example.test"])
def test_manual_with_secret_refused_even_with_valid_sha_and_main(monkeypatch, capsys, base):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("BASE_URL", base)
    monkeypatch.setenv("CRON_SECRET", "synthetic-only")
    assert release.main() == 1
    assert "manual release proof is not enabled" in capsys.readouterr().out


def test_wrong_ref_push_refused_even_with_valid_sha(monkeypatch):
    monkeypatch.setenv("GITHUB_REF", "refs/heads/other")
    monkeypatch.setenv("CRON_SECRET", "synthetic-only")
    assert release.main() == 1


def test_main_push_only_passes_credential_to_protected_checks(monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "synthetic-only")
    monkeypatch.setattr(release, "_wait", lambda *_: ID)
    monkeypatch.setattr(release, "_identity", lambda *_: ID)
    secrets = []

    def run(command, *, check, env):
        secrets.append(env.get("CRON_SECRET"))
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(release.subprocess, "run", run)
    assert release.main() == 0
    assert secrets == [None, None, "synthetic-only", "synthetic-only"]


@pytest.mark.parametrize("script", [verify_health_audit, check_error_signatures])
@pytest.mark.parametrize("response_type", ["http", "error", "finding"])
def test_protected_failure_does_not_print_response_content(monkeypatch, capsys, script, response_type):
    marker = "synthetic-private-content"
    monkeypatch.setenv("CRON_SECRET", "synthetic-only")

    def fetch(url, **_kw):
        if url.endswith("/api/diagnostics"):
            return {}
        if response_type == "http":
            raise requests.HTTPError(response=types.SimpleNamespace(status_code=403, text=marker))
        if response_type == "error":
            return {"ok": False, "error": marker}
        return {"ok": True, "audit": {"status": marker, "unresolved_count": marker,
            "findings": [{"status": "FAIL", "impact": "critical", "location": marker, "evidence": marker}]}}

    monkeypatch.setattr(script, "_fetch_json", fetch)
    assert script.main() == 1
    output = capsys.readouterr().out
    assert "FAIL:" in output
    assert marker not in output
