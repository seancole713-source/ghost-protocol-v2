"""Run post-deploy checks once after observing a stable Railway identity."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time

import requests

PRODUCTION_ORIGIN = "https://ghost-protocol-v2-production.up.railway.app"
CHECKS = (
    ("bash", "scripts/go-no-go.sh"),
    (sys.executable, "scripts/verify_prediction_pipeline.py"),
    (sys.executable, "scripts/verify_health_audit.py"),
    (sys.executable, "scripts/check_error_signatures.py"),
)


def _identity(base: str, expected: str, timeout: float = 10) -> tuple[str, str]:
    response = requests.get(
        base + "/api/_version", timeout=timeout, allow_redirects=False,
        headers={"Cache-Control": "no-cache"},
    )
    if response.status_code != 200:
        raise RuntimeError("Deployment identity unavailable")
    version = response.json()
    if not isinstance(version, dict) or version.get("ok") is not True:
        raise RuntimeError("Deployment identity unavailable")
    deploy_id = version.get("deploy_id")
    if (version.get("git_sha") != expected or not isinstance(deploy_id, str)
            or not deploy_id.strip() or deploy_id.strip().lower() == "unset"):
        raise RuntimeError("Exact commit and Railway deployment identity not verified")
    return expected, deploy_id


def _wait(base: str, expected: str, timeout: float = 900) -> tuple[str, str]:
    deadline = time.monotonic() + timeout
    previous = None
    streak = 0
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            current = _identity(base, expected, min(10, remaining))
        except (RuntimeError, requests.RequestException, ValueError):
            current = None
        if time.monotonic() >= deadline:
            break
        streak = (streak + 1 if current == previous else 1) if current else 0
        if streak == 3 and current is not None:
            return current
        previous = current
        time.sleep(max(0, min(5, deadline - time.monotonic())))
    raise RuntimeError("Exact deployment did not stabilize before the deadline")


def main() -> int:
    base = os.getenv("BASE_URL", PRODUCTION_ORIGIN).rstrip("/")
    expected = os.getenv("EXPECTED_SHA", "")
    event = os.getenv("GITHUB_EVENT_NAME")
    push = event == "push"
    if push and os.getenv("GITHUB_REF") != "refs/heads/main":
        print("FAIL: protected release verification is limited to a main push", flush=True)
        return 1
    if not push and (event != "workflow_dispatch" or os.getenv("CRON_SECRET", "").strip()):
        print("FAIL: manual release proof is not enabled; use uncredentialed diagnostics only", flush=True)
        return 1
    if push and not re.fullmatch(r"[0-9a-f]{40}", expected):
        print("FAIL: a full expected commit is required on a push", flush=True)
        return 1
    if push and base != PRODUCTION_ORIGIN:
        print("FAIL: release identity or protected checks require the production HTTPS origin", flush=True)
        return 1

    try:
        settled = _wait(base, expected) if push else None
        if settled:
            print("Observed the same expected commit and deployment three times", flush=True)
        for index, check in enumerate(CHECKS):
            if settled and _identity(base, expected) != settled:
                raise RuntimeError("Deployment changed before verification")
            child_env = os.environ.copy()
            if index < 2 or not push:
                child_env.pop("CRON_SECRET", None)
            if not push:
                child_env.pop("EXPECTED_SHA", None)
            result = subprocess.run(check, check=False, env=child_env)
            if result.returncode:
                print(f"FAIL: {check[-1]} did not pass", flush=True)
                return 1
            if settled and _identity(base, expected) != settled:
                raise RuntimeError("Deployment changed during verification")
    except (RuntimeError, OSError, requests.RequestException, ValueError) as exc:
        # HTTP exception details and response payloads are not needed here.
        detail = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        print(f"FAIL: post-deploy gate did not verify: {detail}", flush=True)
        return 1

    if settled:
        print("PASS: observed the same deployment at every before/after sample (not per-request attestation)", flush=True)
    else:
        print("Manual diagnostics: no credentialed checks or exact push commit attestation", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
