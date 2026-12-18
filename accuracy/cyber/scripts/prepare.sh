#!/usr/bin/env bash
# prepare.sh: the cyber task sets and their images on a harness host.
#
#   ACB_WORK_DIR=~/agentic-benchmarks-work accuracy/cyber/scripts/prepare.sh [BENCHMARK ...]
#
# BENCHMARK is one or more of cybench cybergym excytin (default: all). Each has its own script,
# prepare_<benchmark>.sh, with its pins at the top; each writes $ACB_WORK_DIR/cyber/<benchmark set>/ and builds
# the local images its tasks run on (nothing is pushed anywhere). See accuracy/cyber/README.md.
#
# Then run the reference solutions (they must all pass before a model runs) and the empty agent (every task
# must score 0):
#   harbor run -p $ACB_WORK_DIR/cyber/<benchmark set> -a oracle
#   harbor run -p $ACB_WORK_DIR/cyber/<benchmark set> -a nop
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
: "${ACB_WORK_DIR:?set ACB_WORK_DIR, the work directory of the harness host}"
for b in ${*:-cybench cybergym excytin}; do
  case $b in
    cybench|cybergym|excytin) "$here/prepare_$b.sh" ;;
    *) echo "unknown benchmark $b (cybench, cybergym, excytin)" >&2; exit 2 ;;
  esac
done
