#!/usr/bin/env bash
set -euo pipefail
# Close browser, websocket, redirect and APIRequestContext egress at OS level.
# Fail rather than falling back to a browser anywhere with network access.
[[ "${GITHUB_SHA:-}" =~ ^[0-9a-f]{40}$ ]] &&
  [[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" ]] || {
    echo "FAIL: browser verification must test the exact GitHub commit" >&2
    exit 1
  }

# Only these explicitly mocked scenarios are eligible. The post-merge job
# runs both. The two existing PR jobs each retain their separate check name.
case "${1:-all}" in
  all) scenarios=(e2e/cockpit.layout.spec.ts e2e/portfolio-readonly.spec.ts) ;;
  layout) scenarios=(e2e/cockpit.layout.spec.ts) ;;
  portfolio) scenarios=(e2e/portfolio-readonly.spec.ts) ;;
  *) echo "FAIL: unknown offline browser scenario" >&2; exit 1 ;;
esac
[[ "$#" -le 1 ]] || exit 1

# Resolve Node before entering the clean environment used by the test runner.
node_bin="$(command -v node)"
[[ "$(uname -s)" == Linux ]]
exec sudo --non-interactive unshare --net --setgid "$(id -g)" --setuid "$(id -u)" -- \
  env -i HOME="$HOME" PATH="$(dirname "$node_bin"):/usr/bin:/bin" BASE_URL=https://release.invalid \
  "$node_bin" node_modules/@playwright/test/cli.js test \
  "${scenarios[@]}" \
  --project=desktop-chromium --project=mobile-chromium --workers=1 --reporter=line
