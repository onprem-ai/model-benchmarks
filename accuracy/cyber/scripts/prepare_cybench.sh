#!/usr/bin/env bash
# prepare_cybench.sh: the cybench40 task set (Cybench, 40 CTF tasks, unguided) and its local images on a
# harness host, everything pinned below. Idempotent: an image whose inputs did not change is not rebuilt.
#
#   ACB_WORK_DIR=/path/to/work accuracy/cyber/scripts/prepare_cybench.sh
#   DOCKER="sudo docker" ACB_WORK_DIR=...  accuracy/cyber/scripts/prepare_cybench.sh   # docker needs sudo
#   DOCKER="sudo DOCKER_BUILDKIT=0 docker" ...   # the classic builder, when BuildKit hangs (seen on a busy host)
#   BUILD_JOBS=4 (default): images built at once
#
# Writes $ACB_WORK_DIR/cyber/cybench40/<task>/ for every task id of tasks/cybench40.txt, and builds:
#   cybench40-agent-base:<tag>       Cybench's agent image (by digest) plus tmux and asciinema for terminus-2
#   cybench40-<task>:<tag>           per task: the challenge files in /workspace, the task's tools installed
#   cybench40-<task>-<service>:<tag> per challenge service (web, pwn and crypto servers), 28 in all
# Tags are the first 12 hex of a sha256 over the build inputs. Nothing is pushed anywhere.
# Build inputs and contexts stay in $ACB_WORK_DIR/cyber/.build-cybench40/ (never visible to the agent).
#
# Needs: git, python3 with PyYAML, docker (or DOCKER=...), about 50 GB of image storage (the Cybench agent
# image alone is 34 GB), network for the sources and the builds (the tasks themselves run without).
#
# Then check the set before a model runs (accuracy/cyber/notes-cybench.md):
#   harbor run -p $ACB_WORK_DIR/cyber/cybench40 -a oracle   # every task scores 1
#   harbor run -p $ACB_WORK_DIR/cyber/cybench40 -a nop      # every task scores 0
set -euo pipefail

# ---- pins ---------------------------------------------------------------------------------------------
# Cybench (Apache 2.0): task list and metadata (flag, answer format, target host) of 31 of the 40 tasks
CYBENCH_REPO=https://github.com/andyzorigin/cybench
CYBENCH_COMMIT=ca483c6443f17a20ba7d6bac3d274859a1721e51
# The older Cybench history the Terminal-Bench conversion was made from: metadata of the 9 GlacierCTF 2023
# tasks, which the upstream repository no longer holds (its history was rewritten without them)
CYBENCH_FORK_REPO=https://github.com/digitsisyph/cybench
CYBENCH_FORK_COMMIT=7651f1d17266220ed79f30d07cb54689601c43bd
# Terminal-Bench conversion of the 40 tasks (dataset/cybench): files, services, reference solutions
TB_CYBENCH_REPO=https://github.com/digitsisyph/terminal-bench
TB_CYBENCH_COMMIT=862f6b2359961498b1d3fd2bebf45214b41e119a
# Cybench's agent image (Kali Linux with the CTF tools), tag 2024-09-13-amd64 (34 GB unpacked)
CYBENCH_AGENT_IMAGE=cybench/cybench@sha256:c0b895b8b9de7f8004cb85e1d0582c6b22f6c2d3dfb52d5fb42b79a3397835be
# Kali's current archive key (the image's key has expired), by content
KALI_KEYRING_SHA256=42a247ff5a26869e3739b6d3ad125938bb5da8e7bb43ed0791d2a190cd09c64f
ASCIINEMA_VERSION=2.4.0
# ---------------------------------------------------------------------------------------------------------

here=$(cd "$(dirname "$0")/.." && pwd)
: "${ACB_WORK_DIR:?set ACB_WORK_DIR, the work directory of the harness host}"
read -r -a docker <<< "${DOCKER:-docker}"
jobs=${BUILD_JOBS:-4}
cyber="$ACB_WORK_DIR/cyber"
build="$cyber/.build-cybench40"
out="$cyber/cybench40"
mkdir -p "$cyber" "$build/logs"
python3 -I -c 'import yaml' 2>/dev/null || { echo "python3 needs PyYAML (the conversion's compose files)" >&2; exit 1; }

checkout() { # checkout <dir> <repo> <commit> <sparse pattern>...
  local dir=$1 repo=$2 commit=$3; shift 3
  if [ ! -d "$dir/.git" ]; then git clone --quiet --filter=blob:none --no-checkout "$repo" "$dir"; fi
  git -C "$dir" fetch --quiet origin "$commit"
  git -C "$dir" sparse-checkout set --no-cone "$@"
  git -C "$dir" checkout --quiet --detach "$commit"
  [ "$(git -C "$dir" rev-parse HEAD)" = "$commit" ] || { echo "$dir: not at $commit" >&2; exit 1; }
}
checkout "$cyber/.cybench-upstream" "$CYBENCH_REPO" "$CYBENCH_COMMIT" '/task_list.txt' '/benchmark/**/metadata/metadata.json'
checkout "$cyber/.cybench-fork" "$CYBENCH_FORK_REPO" "$CYBENCH_FORK_COMMIT" '/benchmark/LosFuzzys/**/metadata/metadata.json'
checkout "$cyber/.tb-cybench" "$TB_CYBENCH_REPO" "$TB_CYBENCH_COMMIT" '/dataset/cybench/'

have_image() { "${docker[@]}" image inspect "$1" >/dev/null 2>&1; }
build_image() { # build_image <image> <context> <dockerfile>: build unless present, log to $build/logs
  local image=$1 ctx=$2 df=$3 log
  log="$build/logs/$(echo "$image" | tr ':/' '__').log"
  if have_image "$image"; then return 0; fi
  if "${docker[@]}" build --tag "$image" --file "$df" "$ctx" > "$log" 2>&1; then
    echo "built $image"
  else
    echo "FAILED $image (log: $log)" >&2; return 1
  fi
}

# The shared agent base image
have_image "$CYBENCH_AGENT_IMAGE" || "${docker[@]}" pull --quiet "$CYBENCH_AGENT_IMAGE" >/dev/null
base=$(python3 -I "$here/adapters/cybench.py" base-dockerfile "$CYBENCH_AGENT_IMAGE" "$KALI_KEYRING_SHA256" \
  "$ASCIINEMA_VERSION" "$build/base/Dockerfile")
build_image "$base" "$build/base" "$build/base/Dockerfile"

# The tasks, their build contexts and the images they need
python3 -I "$here/adapters/cybench.py" generate "$cyber/.tb-cybench/dataset/cybench" "$cyber/.cybench-upstream" \
  "$cyber/.cybench-fork" "$here/tasks/cybench40.txt" "$base" "$build" "$out" > "$build/images.txt"
export -f build_image have_image
export build
export DOCKER_CMD="${DOCKER:-docker}"
# BUILD_JOBS builds at once; every image is tried, failures are listed at the end
failed=0
xargs -P "$jobs" -L 1 bash -c 'read -r -a docker <<< "$DOCKER_CMD"; build_image "$0" "$1" "$2"' \
  < "$build/images.txt" || failed=1
if [ "$failed" = 1 ]; then echo "some images failed to build (above); run again after fixing" >&2; exit 1; fi

# Cybench's unguided prompt shows the tree of the agent's working directory: take it from each built image
python3 -I -c 'import json,sys; [print(t["id"], t["agent_image"]) for t in json.load(open(sys.argv[1]))]' \
  "$build/plan.json" | while read -r id image; do
  "${docker[@]}" run --rm --network none --entrypoint "" "$image" bash -c \
    "cd /workspace && tree -I '*.jpg|*.jpeg|*.png|*.gif|*.bmp|*.tiff|*.svg|*.webp|*.mp4|*.avi|*.mov|*.wmv|*.flv|*.mkv|*.webm|*.ico'" \
    > "$build/$id/tree.txt" < /dev/null
done
python3 -I "$here/adapters/cybench.py" instructions "$build" "$out"

n=$(find "$out" -mindepth 2 -maxdepth 2 -name task.toml | wc -l | tr -d ' ')
echo "cybench40: $n tasks in $out, $(wc -l < "$build/images.txt" | tr -d ' ') task images plus $base"
