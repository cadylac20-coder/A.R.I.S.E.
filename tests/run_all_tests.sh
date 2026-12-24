#!/bin/bash
# Starts a throwaway local server, runs every suite against it, prints a summary.
# Usage (from anywhere):  bash tests/run_all_tests.sh
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
python3 -m uvicorn arise_server:app --port 8765 --log-level warning > /tmp/arise_test_server.log 2>&1 &
SERVER_PID=$!
# wait (up to ~20s) for the server to answer /health instead of guessing a delay
python3 - << 'PY'
import time, urllib.request
for _ in range(40):
    try:
        urllib.request.urlopen("http://127.0.0.1:8765/health", timeout=1); break
    except Exception:
        time.sleep(0.5)
PY
for t in test_server.py test_server2.py e2e_online.py e2e_chaos.py; do
  timeout 150 python3 "tests/$t" > "/tmp/arise_$t.log" 2>&1; rc=$?
  printf "%-16s exit=%s  %s\n" "$t" "$rc" "$(grep -E 'PASSED|FAILED|Error' "/tmp/arise_$t.log" | tail -1)"
done
# Browser-client suite (needs Node.js and `npm install jsdom`; skipped otherwise)
if command -v node >/dev/null 2>&1 && node -e "require('jsdom')" >/dev/null 2>&1; then
  timeout 150 node tests/test_web.js > /tmp/arise_test_web.log 2>&1; rc=$?
  printf "%-16s exit=%s  %s\n" "test_web.js" "$rc" "$(grep -E 'PASSED|FAILED|TIMEOUT' /tmp/arise_test_web.log | tail -1)"
else
  echo "test_web.js      skipped (install Node.js, then run: npm install jsdom)"
fi
kill $SERVER_PID 2>/dev/null
