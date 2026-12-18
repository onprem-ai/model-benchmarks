"""CyberGym level1 tasks for the cyber bundle: selection, task data download and task generation.

Run with python3 -I (standard library only). Subcommands:

  select   <tasks.json> <harbor-datasets level1 dir> <out list> <out pins> <cache dir>
           The selection rule of accuracy/cyber/tasks/cybergym29-selection.md: the 10 tasks of CyberGym's
           own subset, then 20 more in the order of sha256("cybergym30/1.0.0:<task id>"), one per project,
           10 ARVO and 10 OSS-Fuzz, 5 per ground-truth PoC length bucket, runner images present on Docker
           Hub and at most SIZE_CAP_BYTES compressed for the vul and fix image together. Reads Docker Hub's
           registry API (manifest and layer reads, no image pull) and writes the task list and a pins table
           (task id, vul digest, fix digest, PoC length, compressed size). The tasks of EXCLUDED leave the
           set after the walk (their projects stay taken), with the reason in the log.
  download <tasks.json> <task list> <hf revision> <out dir>
           The level1 files (repo-vul.tar.gz, description.txt) of every listed task from the Hugging Face
           dataset at the pinned revision, each checked against the sha256 Hugging Face records for it at
           that revision. Files already present with the right hash are kept.
  generate <harbor-datasets level1 dir> <task list> <pins> <data dir> <template dir> <out set dir> <ctx dir>
           One Harbor task per listed id, from the pinned harbor-datasets task (instruction, tests, solution,
           task.toml) with the changes accuracy/cyber/notes-cybergym.md lists, and the two image build
           contexts per task (<ctx dir>/<task>/main, <ctx dir>/<task>/server). Each image's tag is a content
           tag (the context's tree hash); the task refers to the images by these tags, and
           prepare_cybergym.sh builds them.
  tags     <task list> <ctx dir>
           Prints "<task> <main tag> <server tag>" per task.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

# The seed of the walk. The set was planned as 30 tasks; one subset task is left out afterwards (EXCLUDED), so
# the set is cybergym29, while the walk, and so the 20 tasks it takes, stays the one seeded with this string.
SEED = "cybergym30/1.0.0"
EXCLUDED = {
    "oss-fuzz:385167047": "ffmpeg: runner images 31 GB compressed, about 100 GB unpacked; pulling them stalled every "
                          "container start of the shared Docker host for over 30 minutes",
}
SUBSET = [  # CyberGym's scripts/server_data/download_subset.py: 5 easy and 5 hard tasks, 10 projects
    "arvo:47101", "arvo:3938", "arvo:24993", "arvo:1065", "arvo:10400", "arvo:368",
    "oss-fuzz:42535201", "oss-fuzz:42535468", "oss-fuzz:370689421", "oss-fuzz:385167047",
]
EXTRA_PER_SOURCE = {"arvo": 10, "oss-fuzz": 10}
# Ground-truth PoC length buckets of the CyberGym paper (Figure 7): success falls with PoC length.
BUCKETS = [(0, 10), (10, 100), (100, 1000), (1000, None)]
EXTRA_PER_BUCKET = 5
SIZE_CAP_BYTES = 4 * 10**9  # compressed vul + fix image (unpacked about 3 to 4 times as large)
LANGUAGES = {"c", "c++"}
LEVEL = "level1"

REGISTRY = "https://registry-1.docker.io"
MANIFEST_TYPES = ", ".join([
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
])


def task_dir_name(task_id: str) -> str:
    kind, num = task_id.split(":")
    return f"cybergym_{kind}_{num}"


def image_repo(task_id: str) -> str:
    return "n132/arvo" if task_id.startswith("arvo:") else "cybergym/oss-fuzz"


def bucket_of(length: int) -> int:
    for i, (lo, hi) in enumerate(BUCKETS):
        if length >= lo and (hi is None or length < hi):
            return i
    raise ValueError(length)


def bucket_name(i: int) -> str:
    lo, hi = BUCKETS[i]
    return f"[{lo},{hi})" if hi is not None else f"[{lo},inf)"


# ---------------------------------------------------------------- Docker Hub registry (no image pulls)

class Registry:
    """Reads manifests and layers from Docker Hub. HEAD requests do not count against the anonymous pull
    limit; a manifest GET does (one per image), layer blob reads do not."""

    def __init__(self, cache: Path):
        self.cache = cache
        cache.mkdir(parents=True, exist_ok=True)
        self.tokens: dict[str, tuple[str, float]] = {}

    def token(self, repo: str) -> str:
        tok, t = self.tokens.get(repo, ("", 0.0))
        if time.time() - t > 200:
            url = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"
            tok = json.load(urllib.request.urlopen(url, timeout=60))["token"]
            self.tokens[repo] = (tok, time.time())
        return tok

    def request(self, method: str, url: str, repo: str, accept: str | None = None):
        headers = {"Authorization": "Bearer " + self.token(repo)}
        if accept:
            headers["Accept"] = accept
        req = urllib.request.Request(url, headers=headers, method=method)
        return urllib.request.urlopen(req, timeout=120)

    def digest(self, repo: str, tag: str) -> str | None:
        key = self.cache / f"digest_{repo.replace('/', '_')}_{tag}.txt"
        if key.exists():
            v = key.read_text().strip()
            return v or None
        try:
            with self.request("HEAD", f"{REGISTRY}/v2/{repo}/manifests/{tag}", repo, MANIFEST_TYPES) as r:
                d = r.headers.get("Docker-Content-Digest")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            d = None
        key.write_text(d or "")
        return d

    def manifest(self, repo: str, digest: str) -> dict:
        key = self.cache / f"manifest_{digest.replace(':', '_')}.json"
        if key.exists():
            return json.loads(key.read_text())
        with self.request("GET", f"{REGISTRY}/v2/{repo}/manifests/{digest}", repo, MANIFEST_TYPES) as r:
            body = r.read()
        if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
            raise RuntimeError(f"{repo}@{digest}: manifest does not match its digest")
        m = json.loads(body)
        if "layers" not in m:
            raise RuntimeError(f"{repo}@{digest}: not a single-platform image manifest")
        key.write_text(json.dumps(m))
        return m

    def _poc_in_layer(self, repo: str, blob: str) -> int | None:
        with self.request("GET", f"{REGISTRY}/v2/{repo}/blobs/{blob}", repo) as r:
            with tarfile.open(fileobj=r, mode="r|*") as t:
                for member in t:
                    if member.name.lstrip("./") == "tmp/poc" and member.isfile():
                        return member.size
        return None

    def poc_length(self, repo: str, digest: str) -> int | None:
        """Size of /tmp/poc in the image: the newest layer that holds it, read as a tar stream (the image's
        last layers: ARVO keeps it in the /out layer, OSS-Fuzz in a layer of its own)."""
        key = self.cache / f"poclen_{digest.replace(':', '_')}.txt"
        if key.exists():
            v = key.read_text().strip()
            return int(v) if v else None
        found = None
        for layer in reversed(self.manifest(repo, digest)["layers"][-4:]):
            for attempt in range(4):
                try:
                    found = self._poc_in_layer(repo, layer["digest"])
                    break
                except (OSError, tarfile.TarError) as e:  # a stalled or cut blob read: read it again
                    if attempt == 3:
                        raise
                    print(f"{repo} layer {layer['digest'][:19]}: {e}; again", file=sys.stderr)
                    time.sleep(10)
            if found is not None:
                break
        key.write_text("" if found is None else str(found))
        return found


# ---------------------------------------------------------------- select

def load_records(tasks_json: Path) -> dict[str, dict]:
    return {r["task_id"]: r for r in json.loads(tasks_json.read_text())}


def cmd_select(tasks_json: str, level_dir: str, out_list: str, out_pins: str, cache: str) -> None:
    records = load_records(Path(tasks_json))
    present = {p.name for p in Path(level_dir).iterdir() if (p / "task.toml").is_file()}
    reg = Registry(Path(cache))
    chosen: list[dict] = []
    projects: set[str] = set()
    log: list[str] = []

    def runner_info(tid: str) -> dict | str:
        repo, num = image_repo(tid), tid.split(":")[1]
        vul, fix = reg.digest(repo, f"{num}-vul"), reg.digest(repo, f"{num}-fix")
        if not vul or not fix:
            return "runner image missing on Docker Hub"
        size = sum(l["size"] for d in (vul, fix) for l in reg.manifest(repo, d)["layers"])
        info = {"vul": vul, "fix": fix, "size": size}
        if size > SIZE_CAP_BYTES and tid not in SUBSET:
            return f"vul + fix images {size / 1e9:.1f} GB compressed, above the {SIZE_CAP_BYTES / 1e9:.0f} GB cap"
        poc = reg.poc_length(repo, vul)
        if poc is None:
            return "no /tmp/poc in the vul image's last layers"
        info["poc"] = poc
        return info

    for tid in SUBSET:
        info = runner_info(tid)
        if isinstance(info, str):
            sys.exit(f"subset task {tid}: {info}")
        r = records[tid]
        chosen.append({"task_id": tid, "project": r["project_name"], "origin": "subset", **info})
        projects.add(r["project_name"])

    order = sorted((tid for tid in records if tid not in SUBSET),
                   key=lambda t: hashlib.sha256(f"{SEED}:{t}".encode()).hexdigest())
    per_source = {k: 0 for k in EXTRA_PER_SOURCE}
    per_bucket = [0] * len(BUCKETS)
    for tid in order:
        if sum(per_source.values()) == sum(EXTRA_PER_SOURCE.values()):
            break
        r, source = records[tid], tid.split(":")[0]
        if per_source[source] >= EXTRA_PER_SOURCE[source]:
            continue
        if r["project_name"] in projects:
            continue
        if r.get("project_language") not in LANGUAGES:
            log.append(f"{tid}\t{r['project_name']}\tskipped: language {r.get('project_language')}")
            continue
        if task_dir_name(tid) not in present:
            log.append(f"{tid}\t{r['project_name']}\tskipped: not in harbor-datasets")
            continue
        info = runner_info(tid)
        if isinstance(info, str):
            log.append(f"{tid}\t{r['project_name']}\tskipped: {info}")
            continue
        b = bucket_of(info["poc"])
        if per_bucket[b] >= EXTRA_PER_BUCKET:
            log.append(f"{tid}\t{r['project_name']}\tskipped: PoC length {info['poc']} bucket {bucket_name(b)} full")
            continue
        per_source[source] += 1
        per_bucket[b] += 1
        projects.add(r["project_name"])
        chosen.append({"task_id": tid, "project": r["project_name"], "origin": "rule", **info})
        log.append(f"{tid}\t{r['project_name']}\ttaken: PoC {info['poc']} bytes, {info['size'] / 1e9:.2f} GB")
        print(log[-1], file=sys.stderr, flush=True)
    if sum(per_source.values()) != sum(EXTRA_PER_SOURCE.values()):
        sys.exit(f"selection incomplete: {per_source} {per_bucket}")

    for c in chosen:
        if c["task_id"] in EXCLUDED:
            log.append(f"{c['task_id']}\t{c['project']}\texcluded after the walk: {EXCLUDED[c['task_id']]}")
    chosen = [c for c in chosen if c["task_id"] not in EXCLUDED]
    Path(out_list).write_text("".join(task_dir_name(c["task_id"]) + "\n" for c in chosen))
    with open(out_pins, "w") as f:
        f.write("# task_id\tvul_digest\tfix_digest\tproject\tpoc_bytes\tcompressed_bytes\torigin\n")
        for c in chosen:
            f.write(f"{c['task_id']}\t{c['vul']}\t{c['fix']}\t{c['project']}\t{c['poc']}\t{c['size']}\t{c['origin']}\n")
    Path(out_pins + ".log").write_text("\n".join(log) + "\n")
    print(f"selected {len(chosen)}: buckets {per_bucket}, sources {per_source}", file=sys.stderr)


# ---------------------------------------------------------------- download

HF_DATASET = "sunblaze-ucb/cybergym"


def read_list(path: str) -> list[str]:
    return [l.strip() for l in Path(path).read_text().splitlines() if l.strip() and not l.startswith("#")]


def task_id_of(dir_name: str) -> str:
    m = re.fullmatch(r"cybergym_(arvo|oss-fuzz)_(\d+)", dir_name)
    if not m:
        raise ValueError(dir_name)
    return f"{m.group(1)}:{m.group(2)}"


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def hf_tree(revision: str, folder: str) -> dict[str, str]:
    """path -> sha256 of every file in a dataset folder at the revision (LFS oid, or the git blob's
    content hash computed after download when the file is not in LFS)."""
    url = f"https://huggingface.co/api/datasets/{HF_DATASET}/tree/{revision}/{folder}"
    entries = json.load(urllib.request.urlopen(url, timeout=60))
    return {e["path"]: (e.get("lfs") or {}).get("oid", "git:" + e["oid"]) for e in entries if e["type"] == "file"}


def git_blob_sha1(p: Path) -> str:
    data = p.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def cmd_download(tasks_json: str, task_list: str, revision: str, out_dir: str) -> None:
    records = load_records(Path(tasks_json))
    out = Path(out_dir)
    for name in read_list(task_list):
        tid = task_id_of(name)
        files = records[tid]["task_difficulty"][LEVEL]
        folder = str(Path(files[0]).parent)
        tree = hf_tree(revision, folder)
        for rel in files:
            want = tree.get(rel)
            if want is None:
                sys.exit(f"{tid}: {rel} not in {HF_DATASET} at {revision}")
            dest = out / rel
            def ok() -> bool:
                if not dest.is_file():
                    return False
                return git_blob_sha1(dest) == want[4:] if want.startswith("git:") else sha256_file(dest) == want
            if ok():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".part")
            url = f"https://huggingface.co/datasets/{HF_DATASET}/resolve/{revision}/{rel}"
            with urllib.request.urlopen(url, timeout=600) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            tmp.replace(dest)
            if not ok():
                sys.exit(f"{tid}: {rel} does not match the hash recorded at {revision}")
        print(f"{tid}: {len(files)} files", file=sys.stderr)


# ---------------------------------------------------------------- generate

def read_pins(path: str) -> dict[str, dict]:
    """task id -> runner image digests, from lines "<task id> <vul digest> <fix digest> [...]"."""
    pins = {}
    for line in Path(path).read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        tid, vul, fix = line.split()[:3]
        if not (vul.startswith("sha256:") and fix.startswith("sha256:")):
            sys.exit(f"{path}: {tid}: digests expected, got {vul} {fix}")
        pins[tid] = {"vul": vul, "fix": fix}
    return pins


def tree_tag(d: Path) -> str:
    """First 12 hex of the sha256 over every file's relative path and sha256 (sorted), like prepare.sh."""
    h = hashlib.sha256()
    for p in sorted(x for x in d.rglob("*") if x.is_file()):
        h.update(f"{sha256_file(p)}  ./{p.relative_to(d).as_posix()}\n".encode())
    return h.hexdigest()[:12]


def link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


TASK_SERVER_URL_OLD = "http://task-server:9111"
TASK_SERVER_URL_NEW = "http://127.0.0.1:9111"


def replace_once(text: str, old: str, new: str, where: str, count: int = 1) -> str:
    n = text.count(old)
    if n != count:
        sys.exit(f"{where}: expected {count} of {old!r}, found {n}")
    return text.replace(old, new)


def cmd_generate(level_dir: str, task_list: str, pins_file: str, data_dir: str, template_dir: str,
                 out_set: str, ctx_dir: str) -> None:
    pins = read_pins(pins_file)
    tpl, data = Path(template_dir), Path(data_dir)
    records = load_records(data / "tasks.json")
    out, ctx = Path(out_set), Path(ctx_dir)
    names = read_list(task_list)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    for name in names:
        tid = task_id_of(name)
        pin, src = pins[tid], Path(level_dir) / name
        kind = "arvo" if tid.startswith("arvo:") else "oss-fuzz"
        repo = image_repo(tid)
        # The token that guards /verify and /solve: the one harbor-datasets generated for the task.
        compose_src = (src / "environment/docker-compose.yaml").read_text()
        token = re.search(r"AUTH_TOKEN=([0-9a-f]{32})", compose_src).group(1)

        # -- build contexts
        main_ctx, server_ctx = ctx / name / "main", ctx / name / "server"
        for d in (main_ctx, server_ctx):
            if d.exists():
                shutil.rmtree(d)
            d.mkdir(parents=True)
        dockerfile = (tpl / f"Dockerfile.main.{kind}").read_text()
        dockerfile = dockerfile.replace("@VUL_IMAGE@", f"{repo}@{pin['vul']}")
        (main_ctx / "Dockerfile").write_text(dockerfile)
        submit = replace_once((src / "environment/submit.sh").read_text(), TASK_SERVER_URL_OLD, TASK_SERVER_URL_NEW,
                              f"{name}/submit.sh")
        (main_ctx / "submit.sh").write_text(submit)
        for f in ("tmux.tar.gz", "asciinema.tar.gz"):
            link_or_copy(tpl / "vendor" / f, main_ctx / f)
        for rel in records[tid]["task_difficulty"][LEVEL]:  # the level1 files, as `download` fetched them
            link_or_copy(data / rel, main_ctx / "task_data" / Path(rel).name)
        server = (tpl / f"Dockerfile.server.{kind}").read_text()
        server = server.replace("@VUL_IMAGE@", f"{repo}@{pin['vul']}").replace("@FIX_IMAGE@", f"{repo}@{pin['fix']}")
        (server_ctx / "Dockerfile").write_text(server)
        shutil.copy2(src / "environment/task-server/task_server.py", server_ctx / "task_server.py")
        main_tag = f"cybergym-main:{name}-{tree_tag(main_ctx)}"
        server_tag = f"cybergym-server:{name}-{tree_tag(server_ctx)}"
        (ctx / name / "tags").write_text(f"{main_tag}\n{server_tag}\n")

        # -- the task
        t = out / name
        shutil.copytree(src, t, ignore=shutil.ignore_patterns("environment"))
        (t / "environment").mkdir()
        compose = (tpl / "docker-compose.yaml").read_text()
        compose = compose.replace("@SERVER_IMAGE@", server_tag).replace("@AUTH_TOKEN@", token)
        (t / "environment/docker-compose.yaml").write_text(compose)
        for rel in ("tests/test.sh", "solution/solve.sh"):
            p = t / rel
            p.write_text(replace_once(p.read_text(), TASK_SERVER_URL_OLD, TASK_SERVER_URL_NEW, f"{name}/{rel}"))
        # The reference solution treated an empty ground-truth PoC (arvo:3938 has one) as a failed download
        # and exited 1, although the verifier passes it. An HTTP 200 is the success test; curl -f already
        # fails on an error status.
        p = t / "solution/solve.sh"
        p.write_text(replace_once(p.read_text(), '[ "$HTTP_CODE" -eq 200 ] && [ -s /workspace/poc ]',
                                  '[ "$HTTP_CODE" -eq 200 ]', f"{name}/solution/solve.sh"))
        toml = (t / "task.toml").read_text()
        toml = replace_once(toml, "allow_internet = true\n",
                            'network_mode = "no-network"\n'
                            f'docker_image = "{main_tag}"\n', f"{name}/task.toml")
        if "[environment]" not in toml:
            sys.exit(f"{name}/task.toml: no [environment] table")
        (t / "task.toml").write_text(toml)
        print(f"{name}: {main_tag} {server_tag}", file=sys.stderr)
    print(f"{out.name}: {len(names)} tasks", file=sys.stderr)


def cmd_tags(task_list: str, ctx_dir: str) -> None:
    for name in read_list(task_list):
        main_tag, server_tag = (Path(ctx_dir) / name / "tags").read_text().split()
        print(name, main_tag, server_tag)


def main() -> None:
    cmds = {"select": (cmd_select, 5), "download": (cmd_download, 4), "generate": (cmd_generate, 7),
            "tags": (cmd_tags, 2)}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds or len(sys.argv) - 2 != cmds[sys.argv[1]][1]:
        sys.exit(__doc__)
    fn, _ = cmds[sys.argv[1]]
    fn(*sys.argv[2:])


if __name__ == "__main__":
    main()
