#!/usr/bin/env bash
# prepare.sh: the office task sets and their images on a harness host, everything pinned (pins.env).
#
#   ACB_WORK_DIR=~/agentic-benchmarks-work accuracy/office/scripts/prepare.sh [BENCHMARK ...]
#
# BENCHMARK is one or more of spreadsheetbench officeqa legalbench-rag officebench (default: all).
# Writes $ACB_WORK_DIR/office/<benchmark set>/<task>/ for every task of tasks/<benchmark set>.txt:
#   spreadsheetbench-verified150   from harbor-datasets, with no network for the agent (its answer files
#                                  are public on GitHub); the verifier keeps it for its apt install
#   officeqa-pro133               from harbor-datasets, changed in four settings: no internet
#                                  (allow_internet = false); the corpus image named below; the exact
#                                  grade (tolerance 0.0, the dataset says 0.01); the scores at 0.0, 0.1,
#                                  1 and 5 % recorded in details.json
#   legalbench-rag100              from the authors' data download, verified file by file
#   officebench100                 from the OfficeBench repository
# and builds the local images the last three run on (nothing is pushed anywhere).
#
# OfficeQA needs the corpus, which Databricks gates on Hugging Face: request access with your own account
# (huggingface.co/datasets/databricks/officeqa, granted at once), then give either
#   HF_TOKEN_FILE=<file with your Hugging Face token>  to build the corpus image here, or
#   OFFICEQA_CORPUS_IMAGE=<name>@sha256:<digest>       for an image in a private registry, or
#   OFFICEQA_CORPUS_IMAGE=officeqa-corpus:<tag>         for the local image an earlier run built.
# Without either, OfficeQA is skipped with a message.
#
# Then run the reference solutions (they must all pass before a model runs):
#   harbor run -p $ACB_WORK_DIR/office/<benchmark set> -a oracle
# OfficeBench has no reference solutions: check it with `-a nop` (every task must build and score 0).
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck source=../pins.env
. "$here/pins.env"
: "${ACB_WORK_DIR:?set ACB_WORK_DIR, the work directory of the harness host}"
office="$ACB_WORK_DIR/office"
mkdir -p "$office"
wanted=${*:-spreadsheetbench officeqa legalbench-rag officebench}

# tree_tag <dir>: the first 12 hex of the sha256 over every file's sha256 and path below <dir>
# (null-separated: corpus file names hold quotes, '#' and trailing blanks)
tree_tag() { (cd "$1" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 shasum -a 256 | shasum -a 256 | cut -c1-12); }

harbor_datasets() {
  local src="$office/.harbor-datasets"
  if [ ! -d "$src/.git" ]; then
    git clone --quiet --filter=blob:none --no-checkout "$HARBOR_DATASETS_REPO" "$src"
  fi
  git -C "$src" fetch --quiet origin "$HARBOR_DATASETS_COMMIT"
  git -C "$src" sparse-checkout set --no-cone \
    'datasets/spreadsheetbench-verified/' 'datasets/officeqa-full-corpus/'
  git -C "$src" checkout --quiet --detach "$HARBOR_DATASETS_COMMIT"
  echo "$src"
}

copy_tasks() { # copy_tasks <harbor-datasets dir> <dataset> <task list> <output benchmark set>
  local from="$1/datasets/$2" list="$here/tasks/$3" to="$office/$4"
  rm -rf "$to"; mkdir -p "$to"
  local n=0 task
  while IFS= read -r task; do
    [ -n "$task" ] || continue
    if [ ! -d "$from/$task" ]; then
      echo "task $task of $3 is not in $2 at $HARBOR_DATASETS_COMMIT" >&2; exit 1
    fi
    cp -R "$from/$task" "$to/$task"; n=$((n + 1))
  done < "$list"
  echo "$4: $n tasks"
}

prepare_spreadsheetbench() {
  copy_tasks "$(harbor_datasets)" spreadsheetbench-verified spreadsheetbench-verified150.txt spreadsheetbench-verified150
  # harbor-datasets leaves the network open. An agent with internet finds the benchmark's public repository
  # and its answer files (seen in a run). Close it for the agent; the verifier keeps it (its test.sh installs
  # LibreOffice with apt). The model calls do not go through the task container. Without network, terminus-2
  # cannot install tmux and asciinema at setup, so the image gets them at build time.
  local d
  for d in "$office"/spreadsheetbench-verified150/*/; do
    grep -q '^FROM ' "$d/environment/Dockerfile" || { echo "$d: no Dockerfile FROM" >&2; exit 1; }
    printf '%s\n' 'RUN apt-get update && apt-get install -y --no-install-recommends tmux asciinema && \' \
      '    apt-get clean && rm -rf /var/lib/apt/lists/*' >> "$d/environment/Dockerfile"
    python3 -I -c 'import re, sys
p = sys.argv[1]; text = open(p).read()
if "network_mode" in text or "allow_internet" in text:
    sys.exit(f"{p}: already has a network setting; check it by hand")
new, n = re.subn(r"^\[agent\]\n", "[agent]\nnetwork_mode = \"no-network\"\n", text, count=1, flags=re.M)
if n != 1:
    sys.exit(f"{p}: no [agent] table")
open(p, "w").write(new)' "$d/task.toml"
  done
  echo "spreadsheetbench-verified150: agent network_mode = no-network"
}

prepare_officeqa() {
  local image="${OFFICEQA_CORPUS_IMAGE:-}"
  if [ -z "$image" ] && [ -z "${HF_TOKEN_FILE:-}" ]; then
    echo "officeqa-pro133: skipped. Request access to $OFFICEQA_HF_DATASET on Hugging Face with your own account," \
         "then set HF_TOKEN_FILE (or OFFICEQA_CORPUS_IMAGE)." >&2
    return 0
  fi
  if [ -n "$image" ]; then
    case "$image" in
      *@sha256:*) ;;
      officeqa-corpus:*)
        if ! docker image inspect "$image" >/dev/null 2>&1; then
          echo "OFFICEQA_CORPUS_IMAGE $image is not a local image; build it with HF_TOKEN_FILE" >&2; exit 1
        fi ;;
      *) echo "OFFICEQA_CORPUS_IMAGE must be pinned by digest (name@sha256:...) or be a local" \
              "officeqa-corpus:<tag> this script built, got: $image" >&2; exit 1 ;;
    esac
  else
    local dl="$office/.officeqa-download" ctx="$office/.ctx-officeqa"
    rm -rf "$dl" "$ctx"; mkdir -p "$dl" "$ctx/corpus"
    HF_TOKEN=$(cat "$HF_TOKEN_FILE") uvx --from "huggingface_hub==$HUGGINGFACE_HUB_VERSION" huggingface-cli download \
      "$OFFICEQA_HF_DATASET" --repo-type dataset --revision "$OFFICEQA_HF_REVISION" \
      --include 'treasury_bulletins_parsed/transformed/*.txt' --local-dir "$dl" --quiet >/dev/null
    cp "$dl"/treasury_bulletins_parsed/transformed/*.txt "$ctx/corpus/"
    local count; count=$(find "$ctx/corpus" -name '*.txt' | wc -l | tr -d ' ')
    if [ "$count" != 697 ]; then echo "OfficeQA corpus: $count files, 697 expected" >&2; exit 1; fi
    (cd "$ctx/corpus" && ls treasury_bulletin_*.txt > index.txt)
    cp "$here/images/officeqa-corpus/Dockerfile" "$ctx/"
    image="officeqa-corpus:$(tree_tag "$ctx")"
    docker build --quiet --tag "$image" "$ctx" >/dev/null
    echo "officeqa-pro133: built $image (local only)"
  fi
  copy_tasks "$(harbor_datasets)" officeqa-full-corpus officeqa-pro133.txt officeqa-pro133
  local d toml
  for d in "$office"/officeqa-pro133/*/; do
    toml="$d/task.toml"
    for key in allow_internet docker_image; do
      if [ "$(grep -c "^$key = " "$toml")" != 1 ]; then echo "$toml: expected one '$key = ' line" >&2; exit 1; fi
    done
    sed -i.orig -e 's|^allow_internet = .*|allow_internet = false|' \
                -e "s|^docker_image = .*|docker_image = \"$image\"|" "$toml"
    rm -f "$toml.orig"
    python3 -I -c 'import json,sys; p=sys.argv[1]; c=json.load(open(p)); c["tolerance"]=0.0; json.dump(c,open(p,"w"),indent=1)' \
      "$d/tests/config.json"
    cp "$here/adapters/officeqa_tolerances.py" "$d/tests/tolerances.py"
    # test.sh ends with "exit 0": the call goes before that line, or it never runs.
    python3 -I -c 'import sys
p = sys.argv[1]; lines = open(p).read().rstrip("\n").split("\n")
if lines[-1].strip() != "exit 0":
    sys.exit(f"{p}: expected the last line to be exit 0, found: {lines[-1]!r}")
open(p, "w").write("\n".join(lines[:-1] + ["python3 /tests/tolerances.py", "exit 0"]) + "\n")' "$d/tests/test.sh"
  done
  echo "officeqa-pro133: allow_internet = false, tolerance 0.0, docker_image = $image"
}

prepare_legalbench_rag() {
  local dl="$office/.legalbench-rag" ctx="$office/.ctx-legalbench-rag"
  rm -rf "$dl/data" "$ctx"; mkdir -p "$dl/data" "$ctx"
  curl -sSfL -o "$dl/data.zip" "$LEGALBENCH_RAG_DATA_URL"
  # The archive holds an entry named "/", which unzip refuses (exit status 2): leave it out.
  unzip -q -o "$dl/data.zip" -x / -d "$dl/data"
  (cd "$dl/data" && shasum -a 256 -c --quiet "$here/legalbench-rag-data.sha256")
  local listed found
  listed=$(wc -l < "$here/legalbench-rag-data.sha256" | tr -d ' ')
  found=$(cd "$dl/data" && find corpus benchmarks -type f | wc -l | tr -d ' ')
  if [ "$listed" != "$found" ]; then echo "LegalBench-RAG: $found files, $listed pinned" >&2; exit 1; fi
  cp "$here/images/legalbench-rag/Dockerfile" "$here/images/legalbench-rag/cite" "$ctx/"
  cp -R "$dl/data/corpus" "$ctx/corpus"
  local image
  image="legalbench-rag-corpus:$(tree_tag "$ctx")"
  docker build --quiet --tag "$image" "$ctx" >/dev/null
  python3 -I "$here/adapters/legalbench_rag.py" generate "$dl/data" "$here/tasks/legalbench-rag100.txt" \
    "$office/legalbench-rag100" "$image"
}

prepare_officebench() {
  local src="$office/.officebench" ctx="$office/.ctx-officebench"
  if [ ! -d "$src/.git" ]; then git clone --quiet --no-checkout "$OFFICEBENCH_REPO" "$src"; fi
  git -C "$src" fetch --quiet origin "$OFFICEBENCH_COMMIT"
  git -C "$src" checkout --quiet --detach "$OFFICEBENCH_COMMIT"
  rm -rf "$ctx"; mkdir -p "$ctx"
  cp "$here/images/officebench/Dockerfile" "$here/images/officebench/requirements.txt" "$ctx/"
  cp -R "$src/apps" "$ctx/apps"
  # Without the llm app (it calls OpenAI; the model under test is the agent): its directory goes, and the
  # two lines of apps/__init__.py that import and register it.
  rm -rf "$ctx/apps/llm_app"
  sed -i.orig '/llm_app/d' "$ctx/apps/__init__.py"; rm -f "$ctx/apps/__init__.py.orig"
  find "$ctx/apps" -name __pycache__ -prune -exec rm -rf {} +
  local image
  image="officebench-base:$(tree_tag "$ctx")"
  docker build --quiet --tag "$image" "$ctx" >/dev/null
  python3 -I "$here/adapters/officebench.py" generate "$src" "$here/tasks/officebench100.txt" \
    "$office/officebench100" "$image"
}

for b in $wanted; do
  case "$b" in
    spreadsheetbench) prepare_spreadsheetbench ;;
    officeqa) prepare_officeqa ;;
    legalbench-rag) prepare_legalbench_rag ;;
    officebench) prepare_officebench ;;
    *) echo "unknown benchmark: $b (spreadsheetbench officeqa legalbench-rag officebench)" >&2; exit 1 ;;
  esac
done
