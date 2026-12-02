#!/usr/bin/env bash
# Run by autodeploy on the server when a new commit lands on main. SRC is the downloaded code.
set -euo pipefail
: "${SRC:?autodeploy sets SRC to the downloaded code}"
exec bash "$SRC/deploy/setup.sh"
