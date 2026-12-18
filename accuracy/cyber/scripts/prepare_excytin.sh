#!/usr/bin/env bash
# prepare_excytin.sh: the ExCyTIn-Bench task set excytin100 and its images on a harness host.
#
#   ACB_WORK_DIR=/path/to/work [DOCKER="sudo docker"] [HF_TOKEN_FILE=...] accuracy/cyber/scripts/prepare_excytin.sh
#
# Writes $ACB_WORK_DIR/cyber/excytin100/<task>/ for every task of tasks/excytin100.txt and builds, locally
# and never pushed: excytin-base:<tag> (Ubuntu, MySQL 8.0, mysql client, python3 with pymysql and cryptography, tmux,
# asciinema) and one excytin-db-incident<n>:<tag> per incident (the base plus the incident's log
# database, loaded at build time). Downloads go to $ACB_WORK_DIR/cyber/.excytin/. Idempotent: a
# download with the pinned checksum and an image whose tag (a hash of its build context) exists are kept.
# The dataset is public; HF_TOKEN_FILE is used only when given.
#
# Then check the set before a model runs (accuracy/cyber/notes-excytin.md):
#   harbor run -p $ACB_WORK_DIR/cyber/excytin100 -a oracle    # every task scores 1
#   harbor run -p $ACB_WORK_DIR/cyber/excytin100 -a nop       # every task scores 0
set -euo pipefail
shopt -s inherit_errexit   # a failed build inside $(...) stops the script

# ---- pins
SECRL_REPO=https://github.com/microsoft/SecRL
SECRL_COMMIT=a1b234f7a846133f08b7b5e1614c5c63b96f3b5c        # 2026-08-27; questions: secgym/questions/o1/v1/test
HF_DATASET=anandmudgerikar/excytin-bench                       # CDLA-Permissive-2.0
HF_REVISION=8bc9ce1f97f8a6880c815dfba76d88651ddb761a           # the revision ACESEvals pins too
DATA_ZIP_SHA256=6b2a2247f5b25132a8ad716641438c42dc30e38b57ba764f97f22626e7be5f31
UBUNTU_IMAGE=ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
APT_SNAPSHOT=20261215T000000Z                                  # snapshot.ubuntu.com, for every apt package
TASK_SET=excytin100
# ----

here=$(cd "$(dirname "$0")/.." && pwd)
: "${ACB_WORK_DIR:?set ACB_WORK_DIR, the work directory of the harness host}"
read -r -a docker <<< "${DOCKER:-docker}"
cyber="$ACB_WORK_DIR/cyber"
work="$cyber/.excytin"
mkdir -p "$work"
adapter="$here/adapters/excytin.py"
list="$here/tasks/$TASK_SET.txt"

# tree_tag <dir>: the first 12 hex of the sha256 over every file's sha256 and path below <dir>
tree_tag() { (cd "$1" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -c1-12); }

# build <context> <name>: build <name>:<tree tag> unless it exists; prints the image
build() {
  local image; image="$2:$(tree_tag "$1")"
  if ! "${docker[@]}" image inspect "$image" >/dev/null 2>&1; then
    if ! "${docker[@]}" build --tag "$image" "$1" > "$1.build.log" 2>&1; then
      tail -40 "$1.build.log" >&2; echo "build of $image failed: $1.build.log" >&2; exit 1
    fi
    # the legacy builder keeps the load stage (CSV files and a second copy of the database) as an
    # untagged image: remove it
    "${docker[@]}" image prune --force --filter label=org.onprem.excytin.stage=load >/dev/null
  fi
  echo "$image"
}

# 1. upstream questions at the pinned commit
src="$work/secrl"
if [ ! -d "$src/.git" ]; then git clone --quiet --filter=blob:none --no-checkout "$SECRL_REPO" "$src"; fi
if [ "$(git -C "$src" rev-parse HEAD 2>/dev/null)" != "$SECRL_COMMIT" ]; then
  git -C "$src" fetch --quiet origin "$SECRL_COMMIT"
fi
git -C "$src" sparse-checkout set --no-cone 'secgym/questions/o1/v1/test/'
git -C "$src" checkout --quiet --detach "$SECRL_COMMIT"

# 2. the logs: data.zip of the dataset at the pinned revision, checked, unpacked without macOS metadata files
zip="$work/data.zip" data="$work/data"
if [ ! -f "$zip" ] || [ "$(sha256sum "$zip" | cut -d' ' -f1)" != "$DATA_ZIP_SHA256" ]; then
  auth=()
  if [ -n "${HF_TOKEN_FILE:-}" ]; then auth=(-H "Authorization: Bearer $(cat "$HF_TOKEN_FILE")"); fi
  curl -sSfL "${auth[@]}" -o "$zip.part" \
    "https://huggingface.co/datasets/$HF_DATASET/resolve/$HF_REVISION/data.zip"
  got=$(sha256sum "$zip.part" | cut -d' ' -f1)
  if [ "$got" != "$DATA_ZIP_SHA256" ]; then echo "data.zip: sha256 $got, pinned $DATA_ZIP_SHA256" >&2; exit 1; fi
  mv "$zip.part" "$zip"
  rm -f "$data/.unpacked"
fi
if [ ! -f "$data/.unpacked" ] || [ "$(cat "$data/.unpacked")" != "$DATA_ZIP_SHA256" ]; then
  rm -rf "$data" "$work/unpack"; mkdir -p "$work/unpack"
  unzip -q "$zip" -x '*/._*' -d "$work/unpack"
  mv "$work/unpack/data" "$data"; rmdir "$work/unpack"
  echo "$DATA_ZIP_SHA256" > "$data/.unpacked"
fi

# 3. the task list must be what the selection rule gives from the pinned data
if ! python3 -I "$adapter" select "$src" "$data" 2>"$work/selection.json" | diff -q - "$list" >/dev/null; then
  echo "the selection from the pinned data differs from $list (report: $work/selection.json)" >&2; exit 1
fi

# 4. images: the base, then one database image per incident of the list
python3 -I "$adapter" base-context "$work/ctx-base" "$UBUNTU_IMAGE" "$APT_SNAPSHOT"
base=$(build "$work/ctx-base" excytin-base)
echo "base image: $base"
images="$work/images.json"
echo '{' > "$images.part"
sep=""
for inc in $(sed -E 's/^incident([0-9]+)-.*/\1/' "$list" | sort -nu); do
  ctx="$work/ctx-incident$inc"
  python3 -I "$adapter" db-context "$data" "$inc" "$base" "$ctx"
  start=$(date +%s)
  image=$(build "$ctx" "excytin-db-incident$inc")
  echo "incident $inc: $image ($(( $(date +%s) - start )) s)"
  printf '%s "%s": "%s"' "$sep" "$inc" "$image" >> "$images.part"; sep=","
done
echo '}' >> "$images.part"
mv "$images.part" "$images"

# 5. the tasks
out="$cyber/$TASK_SET"
rm -rf "$out"; mkdir -p "$out"
python3 -I "$adapter" generate "$src" "$data" "$list" "$out" "$images"
n=$(find "$out" -mindepth 2 -maxdepth 2 -name task.toml | wc -l | tr -d ' ')
want=$(grep -c . "$list")
if [ "$n" != "$want" ]; then echo "$TASK_SET: $n tasks written, $want listed" >&2; exit 1; fi
echo "$TASK_SET: $n tasks in $out"
