#!/bin/bash
# Build the Fife+ATX Bluesim executable.
# Usage (from WSL/Linux):  scripts/build.sh [compile|link|all]   (default: all)
set -e
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
cd "$FIFE_BUILD"
what="${1:-all}"
if [ "$what" = "compile" ] || [ "$what" = "all" ]; then
  echo "== bsc compile (log: $FIFE_BUILD/compile.log)"
  /usr/bin/time -f "compile: %es" make b_compile > compile.log 2>&1 || { grep -n -B2 -A12 "Error" compile.log | head -80; exit 1; }
  grep -c "Warning" compile.log | sed 's/^/warnings: /' || true
fi
if [ "$what" = "link" ] || [ "$what" = "all" ]; then
  echo "== bsc link (log: $FIFE_BUILD/link.log)"
  /usr/bin/time -f "link: %es" make b_link > link.log 2>&1 || { tail -40 link.log; exit 1; }
fi
ls -la exe_Fife_RV32_bsim*
