#!/bin/sh
log=ci/last-gate-result.txt
if [ -f "$log" ]; then
  cat "$log"
  rm -f "$log"
  exit 1
fi
echo "deploy gate: FAILED (same result as before; the reason is printed once per pipeline run)"
exit 1
