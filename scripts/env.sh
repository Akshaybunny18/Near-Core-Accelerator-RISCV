# Source this inside WSL/Linux before building.
export PATH="$HOME/tools/bsc-2026.07.1-ubuntu-24.04/bin:$PATH"
export PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export FIFE_BUILD="$PROJ/fife_atx/Build/Fife"
