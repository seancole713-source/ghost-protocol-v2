"""Production verification route containment and isolated browser wiring."""
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from scripts import verify_deployed_release, verify_prediction_pipeline

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = verify_deployed_release.PRODUCTION_ORIGIN
SHELL = "/cockpit"
PUBLIC = {
    "/health": (200, {"status": "healthy", "score": 100, "ts": 1}),
    "/api/health": (200, {"status": "healthy", "score": 100, "ts": 1}),
    "/api/diagnostics": (404, {}),
    SHELL: (200, '<title>Ghost Protocol</title><div id="activity-strip"></div>'),
}
EVIDENCE = {
    "/api/_version": (200, {"ok": True, "git_sha": "a" * 40}),
    "/api/shadow-stats": (200, {"ok": True, "resolved": 3}),
    "/api/forecasts/research?limit=1": (
        200, {"ok": True, "trading_eligible": False, "accuracy_proven": False, "forecasts": [], "total_open": 0}
    ),
}


def _mock_transport(monkeypatch, responses):
    paths = []

    def get(url, *, timeout, allow_redirects):
        assert url.startswith(ORIGIN + "/"), url
        assert allow_redirects is False
        assert timeout > 0
        path = url[len(ORIGIN):]
        paths.append(path)
        code, data = responses[path]  # Unexpected direct, secondary or active requests fail.
        return SimpleNamespace(status_code=code, json=lambda: data, text=data)

    monkeypatch.setattr(requests, "get", get)
    return paths


def _public_probe(monkeypatch, base=ORIGIN):
    # Execute Python embedded in the actual release script against the mock transport.
    script = (ROOT / "scripts/go-no-go.sh").read_text().split('\nPY\n')[0]
    python = script.split('import os\n', 1)[1]
    monkeypatch.setattr("sys.argv", ["go-no-go", base])
    exec(compile("import os\n" + python, "scripts/go-no-go.sh", "exec"), {})


def test_passive_gate_has_only_expected_routes(monkeypatch):
    paths = _mock_transport(monkeypatch, PUBLIC)
    _public_probe(monkeypatch)
    assert paths == list(PUBLIC)


@pytest.mark.parametrize("path,data", [
    ("/health", (302, {})),
    ("/health", (200, {"status": "critical", "score": 20, "ts": 1})),
    ("/api/diagnostics", (200, {})),
    (SHELL, (200, "<title>unrelated deployment</title>")),
])
def test_public_holds_on_real_evidence_failure(monkeypatch, path, data):
    calls = _mock_transport(monkeypatch, {**PUBLIC, path: data})
    with pytest.raises(SystemExit):
        _public_probe(monkeypatch)
    assert path in calls
    assert all(p in PUBLIC for p in calls)


@pytest.mark.parametrize("origin", ["https://example.invalid", ORIGIN + ".evil.invalid", ORIGIN + "/path"])
def test_public_and_evidence_reject_noncanonical_origin_before_io(monkeypatch, origin):
    calls = _mock_transport(monkeypatch, {})
    with pytest.raises(SystemExit):
        _public_probe(monkeypatch, origin)
    monkeypatch.setenv("BASE_URL", origin)
    with pytest.raises(RuntimeError, match="canonical"):
        verify_prediction_pipeline.main()
    assert calls == []


def test_prediction_evidence_no_redirect_or_other_endpoints(monkeypatch):
    monkeypatch.setenv("BASE_URL", ORIGIN)
    monkeypatch.setenv("EXPECTED_SHA", "a" * 40)
    calls = _mock_transport(monkeypatch, EVIDENCE)
    assert verify_prediction_pipeline.main() == 0
    assert calls == list(EVIDENCE)
    calls = _mock_transport(monkeypatch, {**EVIDENCE, "/api/shadow-stats": (307, {})})
    with pytest.raises(RuntimeError, match="expected HTTP 200"):
        verify_prediction_pipeline.main()
    assert calls == ["/api/_version", "/api/shadow-stats"]


def test_browser_workflows_can_only_run_selected_mocked_scenarios():
    for relative in (".github/workflows/ci.yml", ".github/workflows/e2e.yml"):
        workflow = (ROOT / relative).read_text()
        assert "bash scripts/test_release_browser_offline.sh" in workflow
        assert "event.inputs.base_url" not in workflow
        assert "npm run test:e2e" not in workflow
    runner = (ROOT / "scripts/test_release_browser_offline.sh").read_text()
    assert "sudo --non-interactive unshare --net" in runner
    assert "env -i" in runner
    assert "BASE_URL=https://release.invalid" in runner
    assert "e2e/cockpit.layout.spec.ts e2e/portfolio-readonly.spec.ts" in runner


def test_uncredentialed_manual_dispatch_cannot_select_another_origin(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("BASE_URL", "https://elsewhere.invalid")
    monkeypatch.delenv("CRON_SECRET", raising=False)
    calls = _mock_transport(monkeypatch, {})
    assert verify_deployed_release.main() == 1
    assert calls == []


@pytest.mark.parametrize("mode", [None, "repair", "unknown"])
def test_credentialed_signals_reject_unattested_audit(monkeypatch, mode):
    from scripts import check_error_signatures, verify_health_audit

    audit = {"findings": [{"status": "PASS", "impact": "critical"}]}
    if mode is not None:
        audit["mode"] = mode

    def fetch(url, *, method, headers):
        assert url == ORIGIN + "/api/health/audit?auto_fix=false&persist=false"
        assert method == "POST"
        assert headers == {"X-Cron-Secret": "fake-for-fixture"}
        return {"ok": True, "audit": audit}

    monkeypatch.setenv("BASE_URL", ORIGIN)
    monkeypatch.setenv("CRON_SECRET", "fake-for-fixture")
    monkeypatch.setattr(check_error_signatures, "_fetch_json", fetch)
    monkeypatch.setattr(verify_health_audit, "_fetch_json", fetch)
    assert verify_health_audit.main() == 1
    with pytest.raises(RuntimeError, match="passive read-only"):
        check_error_signatures._audit_failures(ORIGIN, "fake-for-fixture")


def test_pr_and_main_use_same_wrapper_on_exact_merge_and_main_sha():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    for job, event, scenario in (
        ("playwright-smoke", "!= 'pull_request'", ""),
        ("browser-offline-candidate", "== 'pull_request'", " layout"),
        ("browser-readonly-safety", "== 'pull_request'", " portfolio"),
    ):
        after_job = workflow.split(f"  {job}:\n", 1)[1]
        job_text = re.split(r"\n  [\w-]+:", after_job, maxsplit=1)[0]
        assert f"github.event_name {event}" in job_text
        assert "ref: ${{ github.sha }}" in job_text
        assert "runs-on: ubuntu-24.04" in job_text
        assert 'node-version: "20"' in job_text
        assert f"run: bash scripts/test_release_browser_offline.sh{scenario}\n" in job_text + "\n"
        assert "npx playwright test" not in job_text
        assert "continue-on-error" not in job_text


@pytest.fixture
def isolated_runner(tmp_path):
    # Fake the platform, Node, and sudo for wrapper control-flow coverage on macOS.
    # The tested wrapper executes for real and has no permission to launch a networked process.
    for name, content in {
        "uname": "echo Linux",
        "node": "exit 88",
        "sudo": 'printf "%s\n" "$@"; exit "${STUB_NAMESPACE_STATUS:-0}"',
    }.items():
        binary = tmp_path / name
        binary.write_text("#!/bin/sh\n" + content + "\n")
        binary.chmod(0o755)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()

    def run(*args, expected=head, sandbox_status=0):
        env = {"PATH": f"{tmp_path}{os.pathsep}/usr/bin:/bin", "HOME": str(tmp_path),
               "STUB_NAMESPACE_STATUS": str(sandbox_status)}
        if expected is not None:
            env["GITHUB_SHA"] = expected
        return subprocess.run(
            ["/bin/bash", str(ROOT / "scripts/test_release_browser_offline.sh"), *args],
            env=env, cwd=ROOT, capture_output=True, text=True,
        )

    return run


@pytest.mark.parametrize("scenario,layout,portfolio", [
    ("all", True, True), ("layout", True, False), ("portfolio", False, True),
])
def test_wrapper_requires_network_namespace_for_every_browser_mode(isolated_runner, scenario, layout, portfolio):
    run = isolated_runner(scenario)
    assert run.returncode == 0, run.stderr
    args = run.stdout.splitlines()
    assert args[:3] == ["--non-interactive", "unshare", "--net"]
    assert "BASE_URL=https://release.invalid" in args
    assert ("e2e/cockpit.layout.spec.ts" in args) is layout
    assert ("e2e/portfolio-readonly.spec.ts" in args) is portfolio


@pytest.mark.parametrize("sha", [None, "deadbeef", "a" * 40])
def test_wrapper_stops_before_launch_if_checkout_does_not_match_event(isolated_runner, sha):
    run = isolated_runner("all", expected=sha)
    assert run.returncode == 1 and not run.stdout
    assert "exact GitHub commit" in run.stderr


def test_wrapper_sandbox_failure_does_not_fall_back_to_unsandboxed_node(isolated_runner):
    # If the namespace launch fails, the raw Node command (stub exit 88) is never attempted.
    run = isolated_runner("layout", sandbox_status=37)
    assert run.returncode == 37
    assert isolated_runner("e2e/api-surface.spec.ts").returncode == 1
