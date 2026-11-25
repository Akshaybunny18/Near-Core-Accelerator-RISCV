#!/bin/bash
# Run a memhex32 program on the Fife+ATX Bluesim model.
# Usage: scripts/run.sh <prog.memhex32> [extra plusargs, e.g. +log]
# Env:  ATX_LAT, etc. are read by the C memory model (see src_Top/C_Mems_Devices.c)
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
hex="$(realpath "$1")"; shift
cd "$FIFE_BUILD"
MEMHEX32="$hex" timeout "${TIMEOUT:-300}" ./exe_Fife_RV32_bsim "$@"
