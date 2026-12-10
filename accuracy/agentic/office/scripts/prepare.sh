#!/usr/bin/env bash
# prepare.sh: the office task sets on a harness host, from the pinned harbor-datasets commit.
#
#   ACB_WORK_DIR=~/agentic-benchmarks-work OFFICEQA_CORPUS_IMAGE=<image>@sha256:<digest> \
#     accuracy/agentic/office/scripts/prepare.sh
#
# Writes $ACB_WORK_DIR/office/<benchmark>/<task>/ for every task of tasks/*.txt, nothing else:
#   spreadsheetbench-verified150   SpreadsheetBench Verified, the 150 of tasks/spreadsheetbench-verified150.txt
#   officeqa-pro133                OfficeQA Pro, the 133 of tasks/officeqa-pro133.txt, changed in two
#                                  settings: no internet (allow_internet = false) and the corpus image
#                                  pinned by digest (the dataset names a floating :latest tag)
# Then run the reference solutions (they must all pass before a model runs):
#   harbor run -p $ACB_WORK_DIR/office/<benchmark> -a oracle
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck source=../pins.env
. "$here/pins.env"
: "${ACB_WORK_DIR:?set ACB_WORK_DIR, the work directory of the harness host}"
: "${OFFICEQA_CORPUS_IMAGE:?set OFFICEQA_CORPUS_IMAGE to the OfficeQA corpus image, pinned as name@sha256:digest}"
case "$OFFICEQA_CORPUS_IMAGE" in
  *@sha256:*) ;;
  *) echo "OFFICEQA_CORPUS_IMAGE must be pinned by digest (name@sha256:...), got: $OFFICEQA_CORPUS_IMAGE" >&2; exit 1 ;;
esac

src="$ACB_WORK_DIR/office/.harbor-datasets"
if [ ! -d "$src/.git" ]; then
  git clone --quiet --filter=blob:none --no-checkout "$HARBOR_DATASETS_REPO" "$src"
fi
git -C "$src" fetch --quiet origin "$HARBOR_DATASETS_COMMIT"
git -C "$src" sparse-checkout set --no-cone \
  'datasets/spreadsheetbench-verified/' 'datasets/officeqa-full-corpus/'
git -C "$src" checkout --quiet --detach "$HARBOR_DATASETS_COMMIT"

copy_tasks() { # copy_tasks <dataset dir in harbor-datasets> <task list> <output benchmark dir>
  local from="$src/datasets/$1" list="$here/tasks/$2" to="$ACB_WORK_DIR/office/$3"
  rm -rf "$to"; mkdir -p "$to"
  local n=0 task
  while IFS= read -r task; do
    [ -n "$task" ] || continue
    if [ ! -d "$from/$task" ]; then
      echo "task $task of $2 is not in $1 at $HARBOR_DATASETS_COMMIT" >&2; exit 1
    fi
    cp -R "$from/$task" "$to/$task"; n=$((n + 1))
  done < "$list"
  echo "$3: $n tasks"
}

copy_tasks spreadsheetbench-verified spreadsheetbench-verified150.txt spreadsheetbench-verified150
copy_tasks officeqa-full-corpus officeqa-pro133.txt officeqa-pro133

# OfficeQA: no internet, the corpus image by digest. Every task must carry both lines exactly once.
for toml in "$ACB_WORK_DIR"/office/officeqa-pro133/*/task.toml; do
  for key in allow_internet docker_image; do
    if [ "$(grep -c "^$key = " "$toml")" != 1 ]; then
      echo "$toml: expected one '$key = ' line" >&2; exit 1
    fi
  done
  sed -i.orig -e 's|^allow_internet = .*|allow_internet = false|' \
              -e "s|^docker_image = .*|docker_image = \"$OFFICEQA_CORPUS_IMAGE\"|" "$toml"
  rm -f "$toml.orig"
done
echo "officeqa-pro133: allow_internet = false, docker_image = $OFFICEQA_CORPUS_IMAGE"
