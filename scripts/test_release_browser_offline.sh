#!/usr/bin/env bash
set -euo pipefail
# Close browser, websocket, redirect and APIRequestContext egress at OS level.
# Fail rather than falling back to a browser anywhere with network access.
# Resolve Node before entering the clean environment used by the test runner.
node_bin="$(command -v node)"
[[ "$(uname -s)" == Linux ]]
exec sudo --non-interactive unshare --net --setgid "$(id -g)" --setuid "$(id -u)" -- \
  env -i HOME="$HOME" PATH="$(dirname "$node_bin"):/usr/bin:/bin" BASE_URL=https://release.invalid \
  "$node_bin" node_modules/@playwright/test/cli.js test \
  e2e/cockpit.layout.spec.ts e2e/portfolio-readonly.spec.ts \
  --project=desktop-chromium --project=mobile-chromium --workers=1 --reporter=line
