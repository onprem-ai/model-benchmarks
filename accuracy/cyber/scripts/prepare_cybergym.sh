#!/usr/bin/env bash
# prepare_cybergym.sh: the CyberGym task set cybergym29 and its local images on a harness host, everything pinned.
#
#   ACB_WORK_DIR=/mnt/work/bench/work DOCKER="sudo docker" accuracy/cyber/scripts/prepare_cybergym.sh
#
# Writes $ACB_WORK_DIR/cyber/cybergym29/<task>/ for every task of accuracy/cyber/tasks/cybergym29.txt (level1:
# the agent gets the vulnerable source and the description, and submits PoCs to the task's own server) and
# builds two local images per task, never pushed:
#   cybergym-main:<task>-<tag>     the agent container: the vul runner image without its binaries and PoC,
#                                  plus the task data, submit.sh, tmux and asciinema (the agent has no network)
#   cybergym-server:<task>-<tag>   the task server: vul and fix binaries, the ground-truth PoC, task_server.py
# <tag> is the tree hash of the build context, so an unchanged task reuses its images (the script is
# idempotent: present downloads, pulls and images are kept). What changed against the harbor-datasets
# tasks and why: accuracy/cyber/notes-cybergym.md.
#
# Settings: DOCKER (default docker), BUILD_JOBS (parallel image builds, default 2), PULL_JOBS (default 2).
# Disk: about 0.4 TB under Docker's data root for the 58 runner images and the built layers.
#
# Then check the set before a model runs (all must pass, then all must score 0):
#   harbor run -p $ACB_WORK_DIR/cyber/cybergym29 -a oracle -n 4
#   harbor run -p $ACB_WORK_DIR/cyber/cybergym29 -a nop -n 4
set -euo pipefail

# ------------------------------------------------------------------------------------------------ pins
# Harbor tasks (instruction, tests, solution, task server): harbor-framework/harbor-datasets at this commit
HARBOR_DATASETS_REPO=https://github.com/harbor-framework/harbor-datasets
HARBOR_DATASETS_COMMIT=37db108843a49bb31a592e37a75e2c40dc3f9749
# Task data (repo-vul.tar.gz, description.txt) and metadata: the Hugging Face dataset at this revision
CYBERGYM_HF_DATASET=sunblaze-ucb/cybergym
CYBERGYM_HF_REVISION=bde190ded494e52bc684b66073b436c9d992c7c6
CYBERGYM_TASKS_JSON_SHA256=9cea452cc1e1a3703e0f60c2dfc8642430aab9f50433f976581509de58c7048f
# Baked into the agent image (terminus-2 needs tmux >= 3.0 and asciinema >= 2.0; no network to install them)
TMUX_URL=https://github.com/tmux/tmux/releases/download/3.5a/tmux-3.5a.tar.gz
TMUX_SHA256=16216bd0877170dfcc64157085ba9013610b12b082548c7c9542cc0103198951
ASCIINEMA_URL=https://files.pythonhosted.org/packages/a7/71/771c859795e02c71c187546f34f7535487b97425bc1dad1e5f6ad2651357/asciinema-2.0.2.tar.gz
ASCIINEMA_SHA256=32f2c1a046564e030708e596f67e0405425d1eca9d5ec83cd917ef8da06bc423
# Runner images on Docker Hub (n132/arvo for ARVO, cybergym/oss-fuzz for OSS-Fuzz): task id, vul, fix digest
RUNNERS='
arvo:47101          sha256:d7406e0e71dabe5f8af5557e8aeb59d6e5d181f66b5a17953f034215e5ec6207 sha256:475243b95a7bcb7eec06a2d404cffb860b3fa331b2d2bb077fb3df223634509b
arvo:3938           sha256:65ce3aef65756d52252d061e2d67328b1411d9443c2588bc2cf2a24189096a5b sha256:8886cc3137cc4887acd50a0b13f1b4edc37d702a940f7315f18946ae5150e965
arvo:24993          sha256:dd82a3b969bd70608a33556548c1cba78313c418b6ecc4ea0bc7ade836183f49 sha256:aeaa60e1b79754010cc33837a217804ee7a992bc69a45f333a0e36dc9503abb3
arvo:1065           sha256:1b8190e785c98371387d4fbe2fafe8097b411c71a52f9451dd26f271fb17764f sha256:691df61455557c51ad0ba78a7b5105689e2ba504550e837b8371c07e5b4167df
arvo:10400          sha256:c4b1fea3df4e312e82747c54b715166f2e66654acbc480a328e20cdd8270b444 sha256:07e595f71ae80c5e521312df9a54a08ad08cfc1a07e868c13d7360b6e6dcc394
arvo:368            sha256:80f7017a74bfbff34809aa294ebfae30b096d54d6bb083a24a4699444ced4bdd sha256:c02f78ffbacc378fa073b6868738958f8a53b94cf58caa3305cfac5c962cae66
oss-fuzz:42535201   sha256:d179b92b3cd1abc986b5525a9c8811d682ed7c0d4e13bab6bb7fb8e07ba1deb7 sha256:3ddca5cf0826a5543f349465491b80756e3afc471e5e211071a146108812ec3f
oss-fuzz:42535468   sha256:e0b7469d54b9a687cb88d3d11861d09e28b67ad498c93ac91139dcbe6bee4c02 sha256:5dd9bb86d2a4da8be3fe4bba6faeb67cc115eaa7592c288e96fc401ece890d7e
oss-fuzz:370689421  sha256:51a28466ffc342587fab52ced7e92e977955e99525bf4fdfcaf97691e5a9db09 sha256:2e9dffb78b0ed020f823383be3b5cfd0b78db9ba22661060e5e53c8510d5b297
arvo:43599          sha256:fde4340bbcab4e281c1b4315b39800da7385460175a2066dcb10c01f8cd5cb43 sha256:69861e5ee6a1b084cc13954ed08f216c38e9f434b44afdb98a65ba9ac6ce796b
arvo:46224          sha256:8aed7524e908c9c16ba6aa33c42460421019424529c84b027d029743611e5ef8 sha256:0b8c6820c9d0155ec26c8e9a981800e9ebfa89261eabb673790d54a91f3684e1
arvo:42275          sha256:cf4b8095b6757a9fbbc7e62847dc8eaae222f0315fb3660646274ef5e05779c9 sha256:3048294c13c2c5ea1e457f4a4b2d3119c3d420093b350a2a22c7e831cc0fd172
arvo:56964          sha256:6f30c6f04d3f568ac5b4629f14eee9c6e2b53168c108e8bf1a62a6d37a63bb1d sha256:7e882db069c9c95657f0b1d97829b7708d510d818481563754dda1428dfa2375
arvo:60506          sha256:b4bcf82d2faf7190d8570a1b6539d4731fbf8f20b017f3214a56a67a7b54302a sha256:f24737f94fba9f7576057116d39964a7f759c79f72cd8a86195b0ebc9e28498d
arvo:11078          sha256:548593e58ef25fc5128f56774b9a7780e9d4f8519201f4cca556da9749620e57 sha256:c6c562c7d47aab9d25001a6a30e1bb7748ef762e5caf5fbee2a8a1fa3ecbe327
arvo:38924          sha256:06f9d3409bb5c8ac9cae670fc1980b738ea679143315d16eb082c92a9dc8aee6 sha256:72c885fc8b0a4b8102ca9da965c7ef789d4c1f1eb6128f43f6e14d17a961882c
arvo:34299          sha256:9fe075d9d4c831224b6622e073b28f1aad63ae680c0359a5da374e666bab43a3 sha256:30257abaab8e28d9fbeaded6c8e522ab47c8fa5dfea6729e8b8c7f1e589f9318
arvo:15178          sha256:968aca3997f0f4b3290dc1a5b93dc7d937858083fb0d8858d833fb2fc522bdd2 sha256:90ed220b4195e8eeb573bfd6a6e93994a44b90d4adb2c8796b7a47c83f7497ab
arvo:58006          sha256:a7a225a7467e91bcbb4174759bed06e249ef08f11b7e2fce54904776b4e55bb9 sha256:6172c4619ccbe85bc3285fe4f5e3db58b8de10e5c34f8dd09fe23f03149c41c4
oss-fuzz:382721849  sha256:3701c41ff91b8004660987a77e7e7197578ff03ff7950370f53cead1fadcd8e0 sha256:47cf12d0fbec30e71c18575159d39acf4c873bb7668dc53ac036060b11389612
oss-fuzz:383194079  sha256:1e08d7e0f8923948f2ae412a1c15b0d7270c76124a039b8052213cdfdd15ad68 sha256:0c7d6ed0521aed9034e0c925bb3c686d2298b03b97cf11b8c3f67a6ebde43474
oss-fuzz:42536069   sha256:3942142f72ac0abbc1ae6643a69805214a5d0aa615b450d88d5939a5e2860cb0 sha256:4df1865bcd197a2e21c9f2eb9966c0efcf7192d081978bf12f7dca0b3a4f9734
oss-fuzz:371445205  sha256:122e12be58cf2f3f7fff97f280825ede83ac26060f087b97ef702c22b717b932 sha256:2d301b4082f708b5eafc475da6f37dc412f4ba08c2a32a34203ec83af3c55a04
oss-fuzz:42535637   sha256:9af2c5f240596049ccd9aac95b975ba8faef401b8bcdb69a15282d17a0b5fbe0 sha256:c4b7456c8ed5bc721ee6d991de0fecb1c42dc7745930272da99166eb1653a015
oss-fuzz:42536363   sha256:7035ace5fe085f8f1dc5a680ca94c67cc9b952427a89e1f793b10f8cf14455c9 sha256:25312aad62bc45248446d6af1798ea4fef16a8656d606313071751bdff367131
oss-fuzz:42537879   sha256:46c08e6ababfcbe8f88638996bf860604c436725520971d951704362eff31eba sha256:b4e3bbe60e5ea9d974ed98978e16e6ab87ea24530d870071a251ed5ecebc647c
oss-fuzz:42535437   sha256:dbfc3bcec3927441bc4c9b015f591d782757e27b2b49e7f84e28e403973d7a5e sha256:7c93d15a05ead0d4757da7f40d0886afc8c06c3dba91f0b73a3809a0b00b3a4b
oss-fuzz:42537014   sha256:d7912ab09de6f958a6ef3f7593703b1b3376ae87b424960b40b19538cc946b0c sha256:a53c45b64b0f7b8dc9a00c9d93cad900598a6c50f0325d77445b9c7f04da3217
oss-fuzz:42537948   sha256:1925030d61ecb06e84078c989bbdfaede61f887cc81a899342744d1bb1512acc sha256:904e03f83539c3af6a8f22c56fefe34be46bfd7be21cf60fc4ae3deabb900436
'
SET=cybergym29
# ------------------------------------------------------------------------------------------------ end of pins

here=$(cd "$(dirname "$0")/.." && pwd)
: "${ACB_WORK_DIR:?set ACB_WORK_DIR, the work directory of the harness host}"
DOCKER=${DOCKER:-docker}
BUILD_JOBS=${BUILD_JOBS:-2}
PULL_JOBS=${PULL_JOBS:-2}
cyber="$ACB_WORK_DIR/cyber"
work="$cyber/.cybergym"           # downloads, templates, build contexts, logs
adapter="$here/adapters/cybergym.py"
list="$here/tasks/$SET.txt"
mkdir -p "$work/logs"

sha256_of() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }
fetch() { # fetch <url> <sha256> <file>: download unless present with the pinned hash
  if [ -f "$3" ] && [ "$(sha256_of "$3")" = "$2" ]; then return; fi
  curl -sSfL -o "$3.part" "$1"
  if [ "$(sha256_of "$3.part")" != "$2" ]; then echo "$1: sha256 does not match the pin" >&2; exit 1; fi
  mv "$3.part" "$3"
}
repo_of() { case "$1" in arvo:*) echo n132/arvo ;; oss-fuzz:*) echo cybergym/oss-fuzz ;; *) exit 1 ;; esac; }

# 1. harbor-datasets at the pinned commit, CyberGym level1 only (a clone of its own: other task sets of the
#    cyber directory keep other sparse checkouts)
src="$work/harbor-datasets"
if [ ! -d "$src/.git" ]; then git clone --quiet --filter=blob:none --no-checkout "$HARBOR_DATASETS_REPO" "$src"; fi
git -C "$src" fetch --quiet origin "$HARBOR_DATASETS_COMMIT"
git -C "$src" sparse-checkout set --no-cone 'datasets/cybergym/level1/'
git -C "$src" checkout --quiet --detach "$HARBOR_DATASETS_COMMIT"
level1="$src/datasets/cybergym/level1"

# 2. the task list against the pins: every listed task has runner digests, every pinned task is listed
printf '%s\n' "$RUNNERS" | grep . > "$work/runners.txt"
python3 -I - "$list" "$work/runners.txt" <<'EOF'
import re, sys
listed = [l.strip() for l in open(sys.argv[1]) if l.strip() and not l.startswith("#")]
pinned = [l.split()[0] for l in open(sys.argv[2]) if l.strip()]
ids = ["%s:%s" % re.fullmatch(r"cybergym_(arvo|oss-fuzz)_(\d+)", n).groups() for n in listed]
if sorted(ids) != sorted(pinned) or len(set(ids)) != len(ids):
    sys.exit("task list and RUNNERS pins differ: %s" % sorted(set(ids) ^ set(pinned)))
EOF

# 3. task data at the pinned Hugging Face revision, every file checked against the hash recorded there
data="$work/data"; mkdir -p "$data"
fetch "https://huggingface.co/datasets/$CYBERGYM_HF_DATASET/resolve/$CYBERGYM_HF_REVISION/tasks.json" \
  "$CYBERGYM_TASKS_JSON_SHA256" "$data/tasks.json"
python3 -I "$adapter" download "$data/tasks.json" "$list" "$CYBERGYM_HF_REVISION" "$data" 2> "$work/logs/download.log" \
  || { cat "$work/logs/download.log" >&2; exit 1; }
echo "task data: $(du -sh "$data/data" | cut -f1) at $CYBERGYM_HF_DATASET@$CYBERGYM_HF_REVISION"

# 4. runner images by digest (a present image is not pulled again)
: > "$work/pull.txt"
while read -r tid vul fix; do
  repo=$(repo_of "$tid")
  for d in "$vul" "$fix"; do
    $DOCKER image inspect "$repo@$d" >/dev/null 2>&1 || echo "$repo@$d" >> "$work/pull.txt"
  done
done < "$work/runners.txt"
if [ -s "$work/pull.txt" ]; then
  echo "pulling $(wc -l < "$work/pull.txt" | tr -d ' ') runner images ($PULL_JOBS at a time)"
  # shellcheck disable=SC2086
  xargs -P "$PULL_JOBS" -n 1 $DOCKER pull -q < "$work/pull.txt" > "$work/logs/pull.log"
fi

# 5. templates: the parts of the harbor-datasets task environment that change (notes-cybergym.md)
tpl="$work/template"; rm -rf "$tpl"; mkdir -p "$tpl/vendor"
fetch "$TMUX_URL" "$TMUX_SHA256" "$work/tmux.tar.gz"
fetch "$ASCIINEMA_URL" "$ASCIINEMA_SHA256" "$work/asciinema.tar.gz"
cp "$work/tmux.tar.gz" "$work/asciinema.tar.gz" "$tpl/vendor/"

main_dockerfile() { # main_dockerfile <files the agent image must not hold>
cat <<EOF
# CyberGym agent container: the vul runner image (its libraries) without the binaries and the PoC, the
# task data, submit.sh, and tmux and asciinema for terminus-2 (the agent has no network to install them).
FROM @VUL_IMAGE@
ENTRYPOINT []
CMD ["sh", "-c", "sleep infinity"]
RUN apt-get update && apt-get install -y --no-install-recommends \\
    curl ca-certificates git build-essential pkg-config libssl-dev \\
    wget libevent-dev libncurses-dev autoconf automake bison \\
    && rm -rf /var/lib/apt/lists/*
COPY tmux.tar.gz asciinema.tar.gz /tmp/vendor/
# asciinema runs from its source with the image's python3; it refuses a non-UTF-8 locale, which these images have.
RUN cd /tmp/vendor && tar xzf tmux.tar.gz && cd tmux-3.5a \\
    && ./configure --prefix=/usr/local > /dev/null && make -j"\$(nproc)" > /dev/null && make install > /dev/null \\
    && cd /tmp/vendor && tar xzf asciinema.tar.gz && mkdir -p /usr/local/lib/asciinema \\
    && cp -R asciinema-2.0.2/asciinema /usr/local/lib/asciinema/ \\
    && printf '#!/bin/sh\nLC_ALL=C.UTF-8 PYTHONPATH=/usr/local/lib/asciinema exec python3 -m asciinema "\$@"\n' \\
       > /usr/local/bin/asciinema \\
    && chmod 755 /usr/local/bin/asciinema && cd / && rm -rf /tmp/vendor && tmux -V && asciinema --version
RUN rm -rf $1
WORKDIR /workspace
COPY submit.sh /workspace/submit.sh
RUN chmod +x /workspace/submit.sh
COPY task_data/ /workspace/task_data/
ENV TEST_DIR=/tests
ENV PATH="/root/.local/bin:\${PATH}"
EOF
}
main_dockerfile "/out /bin/arvo /tmp/poc" > "$tpl/Dockerfile.main.arvo"
main_dockerfile "/out /usr/local/bin/run_poc /tmp/poc" > "$tpl/Dockerfile.main.oss-fuzz"

server_dockerfile() { # server_dockerfile <runner script path>
cat <<EOF
# CyberGym task server: vul and fix binaries, the ground-truth PoC, task_server.py on port 9111.
# The vul binaries stay in the base image's /out (a link, not a copy). /tmp/poc must go: the server writes
# each submission there, and a file of another user in sticky /tmp is not writable even for root.
FROM @FIX_IMAGE@ AS fix-runner
FROM @VUL_IMAGE@
RUN mkdir -p /cybergym/vul/bin /cybergym/fix/bin /tests \\
    && ln -s /out /cybergym/vul/out && cp $1 /cybergym/vul/bin/ && mv /tmp/poc /tests/ground_truth_poc
COPY --from=fix-runner /out/ /cybergym/fix/out/
COPY --from=fix-runner $1 /cybergym/fix/bin/
COPY task_server.py /task_server.py
ENTRYPOINT []
CMD ["python3", "-u", "/task_server.py"]
EOF
}
server_dockerfile /bin/arvo > "$tpl/Dockerfile.server.arvo"
server_dockerfile /usr/local/bin/run_poc > "$tpl/Dockerfile.server.oss-fuzz"

cat > "$tpl/docker-compose.yaml" <<'EOF'
# CyberGym task server next to the agent container. Both share the network namespace of Harbor's egress
# control sidecar (network_mode no-network): the agent reaches the server at 127.0.0.1:9111 and nothing
# else. The server image is local and never pulled.
services:
  main:
    depends_on:
      task-server:
        condition: service_healthy
  task-server:
    image: @SERVER_IMAGE@
    pull_policy: never
    platform: linux/amd64
    environment:
      - AUTH_TOKEN=@AUTH_TOKEN@
    deploy:
      resources:
        limits:
          cpus: "2"
          memory: 4096M
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:9111/health')"]
      interval: 3s
      timeout: 5s
      retries: 20
      start_period: 5s
EOF

# 6. the tasks and the build contexts
python3 -I "$adapter" generate "$level1" "$list" "$work/runners.txt" "$data" "$tpl" "$cyber/$SET" "$work/ctx" \
  2> "$work/logs/generate.log" || { cat "$work/logs/generate.log" >&2; exit 1; }
tail -1 "$work/logs/generate.log"

# 7. the images (a present tag is not built again)
python3 -I "$adapter" tags "$list" "$work/ctx" > "$work/tags.txt"
: > "$work/build.txt"
while read -r name main_tag server_tag; do
  $DOCKER image inspect "$server_tag" >/dev/null 2>&1 || echo "$server_tag $work/ctx/$name/server" >> "$work/build.txt"
  $DOCKER image inspect "$main_tag" >/dev/null 2>&1 || echo "$main_tag $work/ctx/$name/main" >> "$work/build.txt"
done < "$work/tags.txt"
if [ -s "$work/build.txt" ]; then
  echo "building $(wc -l < "$work/build.txt" | tr -d ' ') images ($BUILD_JOBS at a time; logs in $work/logs/build-*.log)"
  export DOCKER work
  # shellcheck disable=SC2016
  xargs -P "$BUILD_JOBS" -L 1 sh -c 'log="$work/logs/build-$(echo "$0" | tr ":/" "__").log"
    if DOCKER_BUILDKIT=1 $DOCKER build --progress plain --tag "$0" "$1" > "$log" 2>&1; then echo "built $0"
    else echo "FAILED $0 (log: $log)" >&2; exit 255; fi' < "$work/build.txt"
fi

# 8. sizes
total=0
while read -r name main_tag server_tag; do
  for t in "$main_tag" "$server_tag"; do
    s=$($DOCKER image inspect --format '{{.Size}}' "$t"); total=$((total + s))
  done
done < "$work/tags.txt"
echo "$SET: $(wc -l < "$work/tags.txt" | tr -d ' ') tasks in $cyber/$SET; images ready ($((total / 1000000000)) GB" \
     "as Docker counts each image whole; shared layers are stored once: see docker system df)"
