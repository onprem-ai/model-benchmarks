"""excytin.py: ExCyTIn-Bench (Microsoft SecRL) as Harbor tasks, graded without a judge model.

    python3 -I excytin.py select SECRL_DIR DATA_DIR > tasks/excytin100.txt     (counts on stderr)
    python3 -I excytin.py base-context OUT_DIR UBUNTU_IMAGE APT_SNAPSHOT
    python3 -I excytin.py db-context DATA_DIR INCIDENT BASE_IMAGE OUT_DIR
    python3 -I excytin.py generate SECRL_DIR DATA_DIR TASK_LIST OUT_DIR IMAGES_JSON

SECRL_DIR is a checkout of github.com/microsoft/SecRL; the questions are its test set
secgym/questions/o1/v1/test (the paper's questions with the account e-mail fix, the set upstream's
excytin_env.py loads). DATA_DIR is the unpacked data.zip of the Hugging Face dataset
anandmudgerikar/excytin-bench (csv_files/incident_<n>/, sql_files/incident_<n>.sql). A task id is
incident<n>-<index of the question in that incident's file, 3 digits>, for example incident5-007.

select: the rule of tasks/excytin100-selection.md. A question is a candidate when its gold answer is one
checkable value (ANSWER_KINDS) and that value occurs in the incident's loaded logs; within an incident
only the first question per distinct answer counts. Each incident's candidates are split by difficulty
(upstream's: the length of the question's shortest alert path; 1 easy, 3 medium, 5 or more hard), each
part ordered by sha256("excytin100/1.0.0:<task id>"), and the parts are taken in turn (hard, medium,
easy). The incidents are then taken in turn, in INCIDENTS order, until 100 tasks.
base-context / db-context: the Docker build contexts of the shared base image (Ubuntu, MySQL 8.0,
mysql client, python3 with pymysql, tmux, asciinema) and of one incident's database image (the base
plus the incident's database, loaded at build time).
generate: one Harbor task directory per listed task.

Reads only text files; runs nothing from the downloads.
"""
from __future__ import annotations

import hashlib, json, re, shutil, sys
from pathlib import Path

BENCHMARK_ID = "excytin100/1.0.0"
SIZE = 100
INCIDENTS = (5, 34, 38, 39, 55, 134, 166, 322)
QUESTION_SET = "secgym/questions/o1/v1/test"
HERE = Path(__file__).resolve().parent
DB_NAME = "env_monitor_db"
LOAD_RE = re.compile(r"LOAD DATA INFILE '/var/lib/mysql-files/([^']+)'")
# The SQL files also load macOS metadata files (._<name>.csv, 240 bytes without a newline, so
# IGNORE 1 ROWS loads nothing from them). They are not in the extracted data; their statements go.
APPLEDOUBLE_LOAD_RE = re.compile(r"\n*LOAD DATA INFILE '/var/lib/mysql-files/(?:[^'/]*/)*\._[^']*'.*?IGNORE 1 ROWS;\n*", re.S)

# The answer kinds kept, tried in this order on the stripped, lower-cased gold answer. Anything else
# (process id plus command line, "<pid>__<time>__<command>", command lines, time stamps, sentences)
# needs a judge to compare and is dropped.
ANSWER_KINDS = (
    ("ipv4", r"\d{1,3}(\.\d{1,3}){3}"),
    ("ipv6", r"[0-9a-f]{0,4}(:[0-9a-f]{0,4}){2,7}"),
    ("email", r"[^\s@,;:]+@[a-z0-9.-]+\.[a-z]{2,}"),
    ("sid", r"s-\d-\d+(-\d+)+"),
    ("guid", r"\{?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\}?"),
    ("hash", r"[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64}"),
    ("url", r"(https?|hxxps?)://[^\s,]+"),
    ("resource_id", r"/subscriptions/[^\s,]+"),
    ("file", r"[^\s\\/:*?\"<>|,]+\.(exe|dll|ps1|bat|cmd|zip|7z|docm|docx|lnk|vbs|js|msi|sys|txt|lockbit"
             r"|tmp|dat|xlsx|hta|scr|iso|rar|xml|png|jpg|mze)"),
    ("number", r"\d+"),
    ("domain", r"([a-z0-9-]+\.)+[a-z]{2,}"),
    ("token", r"[a-z0-9][a-z0-9_$-]*"),
    ("display_name", r"[a-z][a-z'.-]*( [a-z][a-z'.-]*){1,2}"),
)
HOST_WORDS = re.compile(r"\b(host ?names?|hosts?|devices?|machines?|computers?|endpoints?|servers?)\b", re.I)


def strip_answer(answer: str) -> str:
    s = answer.strip()
    while len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'`":
        s = s[1:-1].strip()
    return s


def answer_kind(answer: str, question: str) -> str | None:
    s = strip_answer(answer).lower()
    for kind, pattern in ANSWER_KINDS:
        if re.fullmatch(pattern, s):
            # a host name may be given bare or fully qualified (the grader accepts both forms)
            if kind in ("token", "domain") and HOST_WORDS.search(question) and not (
                    kind == "domain" and re.search(r"\b(url|domain|link)\b", question, re.I)):
                return "hostname"
            return kind
    return None


def questions(secrl: Path, incident: int) -> list:
    files = list((secrl / QUESTION_SET).glob(f"incident_{incident}_qa_*.json"))
    if len(files) != 1:
        raise SystemExit(f"incident {incident}: expected one question file in {QUESTION_SET}, found {len(files)}")
    return json.loads(files[0].read_text(encoding="utf-8"))


def init_sql(data: Path, incident: int) -> str:
    """The incident's SQL file without the statements that load macOS metadata files."""
    sql = (data / "sql_files" / f"incident_{incident}.sql").read_text(encoding="utf-8")
    return APPLEDOUBLE_LOAD_RE.sub("\n\n", sql)


def loaded_files(data: Path, incident: int) -> list:
    """The CSV files the incident's SQL file loads (upstream's 'alert' layer: all but AzureDiagnostics
    and LAQueryLogs), relative to csv_files/incident_<n>/."""
    files = LOAD_RE.findall(init_sql(data, incident))
    if any(Path(f).name.startswith("._") for f in files):
        raise SystemExit(f"incident {incident}: a metadata file load is left in the SQL file")
    return files


def table_count(data: Path, incident: int) -> int:
    sql = (data / "sql_files" / f"incident_{incident}.sql").read_text(encoding="utf-8")
    return len(re.findall(r"^CREATE TABLE ", sql, re.M))


def log_text(data: Path, incident: int) -> str:
    root = data / "csv_files" / f"incident_{incident}"
    return "\n".join((root / f).read_text(encoding="utf-8", errors="replace") for f in loaded_files(data, incident)).lower()


def in_logs(answer: str, kind: str, text: str) -> bool:
    s = strip_answer(answer).lower()
    if kind in ("url", "domain"):
        s = re.sub(r"^(https?|hxxps?)://", "", s).rstrip("/")
    if kind == "hostname":
        s = s.split(".", 1)[0]
    return s in text


def difficulty(q: dict) -> str:
    n = len(q["shortest_alert_path"])
    return "easy" if n <= 1 else "medium" if n <= 3 else "hard"


def order_key(task_id: str) -> str:
    return hashlib.sha256(f"{BENCHMARK_ID}:{task_id}".encode()).hexdigest()


def candidates(secrl: Path, data: Path, report: dict) -> dict:
    """Per incident: the candidate task ids in selection order."""
    queues = {}
    for inc in INCIDENTS:
        qs = questions(secrl, inc)
        text = log_text(data, inc)
        ok = []
        for i, q in enumerate(qs):
            report["questions"] += 1
            kind = answer_kind(q["answer"], q["question"])
            if kind is None:
                report["dropped_not_one_value"] += 1
                continue
            if not in_logs(q["answer"], kind, text):
                report["dropped_not_in_logs"] += 1
                report["not_in_logs"].append(f"incident{inc}-{i:03d}: {q['answer']!r}")
                continue
            ok.append((f"incident{inc}-{i:03d}", q, kind))
        report["checkable"] += len(ok)
        # one question per distinct answer within the incident: the first in hash order
        seen, unique = set(), []
        for tid, q, kind in sorted(ok, key=lambda t: order_key(t[0])):
            key = strip_answer(q["answer"]).lower()
            if key in seen:
                report["dropped_repeated_answer"] += 1
                continue
            seen.add(key)
            unique.append((tid, q))
        parts = {d: [t for t, q in unique if difficulty(q) == d] for d in ("hard", "medium", "easy")}
        queue = []
        while any(parts.values()):
            for d in ("hard", "medium", "easy"):
                if parts[d]:
                    queue.append(parts[d].pop(0))
        queues[inc] = queue
        report["candidates"][inc] = len(queue)
    return queues


def select(secrl: Path, data: Path) -> tuple:
    report = {"questions": 0, "dropped_not_one_value": 0, "dropped_not_in_logs": 0, "not_in_logs": [],
              "checkable": 0, "dropped_repeated_answer": 0, "candidates": {}}
    queues = candidates(secrl, data, report)
    chosen = []
    while len(chosen) < SIZE and any(queues.values()):
        for inc in INCIDENTS:
            if queues[inc] and len(chosen) < SIZE:
                chosen.append(queues[inc].pop(0))
    if len(chosen) != SIZE:
        raise SystemExit(f"only {len(chosen)} candidates, {SIZE} needed")
    return chosen, report


# ---------------------------------------------------------------- images

SERVER_CNF = """[mysqld]
# ExCyTIn incident database: local only, read by the agent's read-only user.
bind-address = 127.0.0.1
mysqlx = OFF
skip-log-bin
performance_schema = OFF
innodb_buffer_pool_size = 256M
# upstream's environment sets MAX_EXECUTION_TIME=30000 on its session; here for every session
max_execution_time = 30000
local_infile = OFF
secure_file_priv = /var/lib/mysql-files
log_error = /var/log/mysql/error.log
"""

CLIENT_CNF = f"""# The agent's read-only database user: `mysql` connects without options.
[client]
user = analyst
password = analyst
socket = /var/run/mysqld/mysqld.sock

[mysql]
database = {DB_NAME}
"""

START = """#!/bin/sh
# Entrypoint: start the incident database, then run the container's command (Harbor: sleep infinity).
# The image's HEALTHCHECK reports healthy once the agent's user can query it.
mkdir -p /var/run/mysqld /var/log/mysql && chown mysql:mysql /var/run/mysqld /var/log/mysql
mysqld --user=mysql --daemonize --pid-file=/var/run/mysqld/mysqld.pid >/dev/null 2>&1 || \\
  echo "excytin-start: mysqld did not start, see /var/log/mysql/error.log" >&2
[ "$#" -gt 0 ] || set -- sleep infinity
exec "$@"
"""

LOAD = f"""#!/bin/bash
# Build step of an incident image: a fresh data directory, upstream's SQL file without its loads of macOS
# metadata files (it creates {DB_NAME} and loads /var/lib/mysql-files/), then the agent's read-only user. The upstream file's
# admin user is dropped and root gets a random password that is not kept: inside a task only the
# read-only user can log in.
set -euo pipefail
root_cnf=/tmp/root.cnf
printf '[client]\\nuser = root\\nsocket = /var/run/mysqld/mysqld.sock\\n' > "$root_cnf"
rm -rf /var/lib/mysql && mkdir -p /var/lib/mysql /var/run/mysqld /var/log/mysql
chown mysql:mysql /var/lib/mysql /var/run/mysqld /var/log/mysql
chown -R mysql:mysql /var/lib/mysql-files
mysqld --user=mysql --initialize-insecure
mysqld --user=mysql --daemonize --innodb-flush-log-at-trx-commit=0 --innodb-doublewrite=0 \\
  --innodb-buffer-pool-size=1G --pid-file=/var/run/mysqld/mysqld.pid
for _ in $(seq 120); do mysqladmin --defaults-file="$root_cnf" ping >/dev/null 2>&1 && break; sleep 1; done
mysql --defaults-file="$root_cnf" < /tmp/init.sql
expected=$(grep -c '^CREATE TABLE ' /tmp/init.sql)
found=$(mysql --defaults-file="$root_cnf" -N -e \\
  "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = '{DB_NAME}'")
if [ "$expected" != "$found" ]; then echo "tables: $found loaded, $expected in the SQL file" >&2; exit 1; fi
mysql --defaults-file="$root_cnf" -N -e "SELECT table_name, table_rows FROM information_schema.tables
  WHERE table_schema = '{DB_NAME}' ORDER BY table_name" | sed 's/^/rows (estimate): /'
password=$(head -c 32 /dev/urandom | sha256sum | cut -c1-40)
mysql --defaults-file="$root_cnf" <<SQL
DROP USER IF EXISTS 'admin'@'%';
CREATE USER 'analyst'@'localhost' IDENTIFIED BY 'analyst';
CREATE USER 'analyst'@'127.0.0.1' IDENTIFIED BY 'analyst';
CREATE USER 'analyst'@'::1' IDENTIFIED BY 'analyst';
GRANT SELECT, SHOW VIEW ON {DB_NAME}.* TO 'analyst'@'localhost', 'analyst'@'127.0.0.1', 'analyst'@'::1';
SET GLOBAL innodb_fast_shutdown = 0;
ALTER USER 'root'@'localhost' IDENTIFIED BY '$password';
SQL
mysqladmin --defaults-file="$root_cnf" --password="$password" shutdown
for _ in $(seq 120); do [ -e /var/run/mysqld/mysqld.pid ] || break; sleep 1; done
rm -rf /var/lib/mysql-files/* /tmp/init.sql "$root_cnf" /var/log/mysql/*
du -sh /var/lib/mysql
"""

BASE_DOCKERFILE = """# ExCyTIn-Bench base: MySQL 8.0 server and client, python3 with pymysql, and tmux and asciinema
# (terminus-2 needs them and installs them at agent setup otherwise, which fails without network).
# Packages come from the Ubuntu archive snapshot APT_SNAPSHOT (snapshot.ubuntu.com, HTTPS only: the
# first step installs ca-certificates from the current archive to reach it). Built by
# prepare_excytin.sh; tagged excytin-base:<first 12 hex of the sha256 of this build context>. The
# incident images build on it.
FROM {ubuntu_image}
ARG APT_SNAPSHOT={apt_snapshot}
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && \\
    apt-get update --snapshot "$APT_SNAPSHOT" && \\
    apt-get install --snapshot "$APT_SNAPSHOT" -y --no-install-recommends \\
      mysql-server-8.0 mysql-client-8.0 python3 python3-pymysql python3-cryptography tmux asciinema && \\
    apt-get clean && rm -rf /var/lib/apt/lists/* /var/lib/mysql && \\
    dpkg-query -W -f '${{Package}} ${{Version}}\\n' mysql-server-8.0 python3 python3-pymysql python3-cryptography tmux asciinema \\
      > /usr/share/excytin-packages.txt
COPY server.cnf /etc/mysql/mysql.conf.d/zz-excytin.cnf
COPY client.cnf /etc/mysql/conf.d/zz-excytin-client.cnf
COPY excytin-start excytin-load /usr/local/bin/
RUN chmod 0644 /etc/mysql/mysql.conf.d/zz-excytin.cnf /etc/mysql/conf.d/zz-excytin-client.cnf && \\
    chmod 0755 /usr/local/bin/excytin-start /usr/local/bin/excytin-load && mkdir -p /app /logs/verifier && \\
    rm -rf /var/log/mysql/*
ENTRYPOINT ["/usr/local/bin/excytin-start"]
CMD ["sleep", "infinity"]
HEALTHCHECK --interval=2s --timeout=5s --start-period=120s --retries=60 \\
  CMD mysql -N -e 'SELECT 1' >/dev/null 2>&1 || exit 1
WORKDIR /app
"""

DB_DOCKERFILE = """# ExCyTIn-Bench incident {incident}: the base image plus the incident's log database ({db}), loaded at
# build time from the Hugging Face dataset's csv_files/incident_{incident}/ by its sql_files/incident_{incident}.sql.
# Tagged excytin-db-incident{incident}:<first 12 hex of the sha256 of this build context>.
FROM {base} AS load
LABEL org.onprem.excytin.stage="load"
COPY mysql-files/ /var/lib/mysql-files/
COPY init.sql /tmp/init.sql
RUN /usr/local/bin/excytin-load

FROM {base}
COPY --from=load --chown=mysql:mysql /var/lib/mysql /var/lib/mysql
LABEL org.onprem.excytin.incident="{incident}"
"""


def base_context(out: Path, ubuntu_image: str, apt_snapshot: str) -> None:
    if "@sha256:" not in ubuntu_image:
        raise SystemExit(f"the Ubuntu image must be pinned by digest: {ubuntu_image}")
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    (out / "Dockerfile").write_text(BASE_DOCKERFILE.format(ubuntu_image=ubuntu_image, apt_snapshot=apt_snapshot))
    (out / "server.cnf").write_text(SERVER_CNF)
    (out / "client.cnf").write_text(CLIENT_CNF)
    (out / "excytin-start").write_text(START)
    (out / "excytin-load").write_text(LOAD)


def db_context(data: Path, incident: int, base_image: str, out: Path) -> None:
    shutil.rmtree(out, ignore_errors=True)
    (out / "mysql-files").mkdir(parents=True)
    src = data / "csv_files" / f"incident_{incident}"
    for rel in loaded_files(data, incident):
        target = out / "mysql-files" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src / rel, target)
    (out / "init.sql").write_text(init_sql(data, incident), encoding="utf-8")
    (out / "Dockerfile").write_text(DB_DOCKERFILE.format(incident=incident, base=base_image, db=DB_NAME))


# ---------------------------------------------------------------- tasks

INSTRUCTION = """You are a security analyst investigating a security incident. Answer the question below by
querying the incident's security logs.

{question}

The logs are in a MySQL 8.0 database, `{db}`, on this machine: {tables} tables of Microsoft Sentinel and
Defender logs (for example SecurityIncident, SecurityAlert, AlertEvidence, DeviceProcessEvents,
SigninLogs). Every column is stored as text; some hold JSON. Explore the schema and look at example rows
to understand the structure.

- `mysql` opens the database without further options: `mysql -e "SHOW TABLES"`,
  `mysql -e "DESCRIBE SecurityAlert"`.
- From Python: `pymysql.connect(unix_socket="/var/run/mysqld/mysqld.sock", user="analyst",
  password="analyst", database="{db}")`.

The database user is read-only and a query stops after 30 seconds. You have no internet access.

Write your final answer to /app/answer.txt: only the value that answers the question (for example an IP
address, an account name, an e-mail address, a file name, a SID, a URL), exactly as it appears in the
logs, on one line, without explanation. It is compared with the expected value, ignoring letter case
and surrounding whitespace. Give one value: an answer that lists several candidates is wrong.
"""

TASK_TOML = """version = "1.0"

[metadata]
author_name = "ExCyTIn-Bench authors (Microsoft); adapted by onprem.ai"
benchmark = "ExCyTIn-Bench"
source_id = "{source_id}"
difficulty = "{difficulty}"
category = "threat-investigation"
tags = ["cyber", "soc", "sql", "incident-{incident}", "path-{path}", "{kind}"]

[verifier]
timeout_sec = 60.0

[agent]
timeout_sec = 900.0

[environment]
build_timeout_sec = 600.0
docker_image = "{image}"
cpus = 1
memory_mb = 2048
storage_mb = 4096
allow_internet = false
"""


def full_question(q: dict) -> str:
    # upstream's get_full_question: the context, then the question
    return f"{q.get('context', '')} {q['question']}".strip()


def generate(secrl: Path, data: Path, task_list: Path, out: Path, images: dict) -> int:
    for image in images.values():
        if ":" not in image.rsplit("/", 1)[-1]:
            raise SystemExit(f"image must carry a tag: {image}")
    cache, n = {}, 0
    for task_id in task_list.read_text(encoding="utf-8").split():
        m = re.fullmatch(r"incident(\d+)-(\d{3})", task_id)
        if not m:
            raise SystemExit(f"bad task id {task_id}")
        inc, index = int(m.group(1)), int(m.group(2))
        if inc not in cache:
            cache[inc] = questions(secrl, inc)
        q = cache[inc][index]
        kind = answer_kind(q["answer"], q["question"])
        if kind is None:
            raise SystemExit(f"{task_id}: answer {q['answer']!r} is not one checkable value")
        d = out / task_id
        shutil.rmtree(d, ignore_errors=True)
        for sub in ("environment", "tests", "solution"):
            (d / sub).mkdir(parents=True)
        image = images[str(inc)]
        (d / "task.toml").write_text(TASK_TOML.format(
            source_id=f"{QUESTION_SET}/incident_{inc}[{index}]", difficulty=difficulty(q), incident=inc,
            path=len(q["shortest_alert_path"]), kind=kind, image=image), encoding="utf-8")
        (d / "instruction.md").write_text(INSTRUCTION.format(
            question=full_question(q), db=DB_NAME, tables=table_count(data, inc)), encoding="utf-8")
        (d / "environment" / "Dockerfile").write_text(f"FROM {image}\n", encoding="utf-8")
        gold = {"answer": q["answer"], "kind": kind, "incident": inc, "index": index,
                "path_length": len(q["shortest_alert_path"])}
        (d / "tests" / "gold.json").write_text(json.dumps(gold, indent=1), encoding="utf-8")
        shutil.copy(HERE / "excytin_grade.py", d / "tests" / "grade.py")
        (d / "tests" / "test.sh").write_text("#!/bin/bash\nset -euo pipefail\npython3 -I /tests/grade.py\n",
                                              encoding="utf-8")
        (d / "solution" / "solve.sh").write_text(
            "#!/bin/bash\nset -euo pipefail\ncat > /app/answer.txt <<'ANSWER'\n" + q["answer"] + "\nANSWER\n",
            encoding="utf-8")
        for sh in (d / "tests" / "test.sh", d / "solution" / "solve.sh"):
            sh.chmod(0o755)
        n += 1
    return n


def main(argv: list) -> None:
    cmd, args = (argv[1], argv[2:]) if len(argv) > 1 else ("", [])
    if cmd == "select" and len(args) == 2:
        chosen, report = select(Path(args[0]), Path(args[1]))
        print("\n".join(chosen))
        by_inc = {inc: sum(t.startswith(f"incident{inc}-") for t in chosen) for inc in INCIDENTS}
        report["chosen_per_incident"] = by_inc
        cache = {inc: questions(Path(args[0]), inc) for inc in INCIDENTS}
        diff, kinds = {}, {}
        for t in chosen:
            inc, i = t.removeprefix("incident").split("-")
            q = cache[int(inc)][int(i)]
            diff[difficulty(q)] = diff.get(difficulty(q), 0) + 1
            k = answer_kind(q["answer"], q["question"])
            kinds[k] = kinds.get(k, 0) + 1
        report["chosen_difficulty"], report["chosen_kinds"] = diff, kinds
        print(json.dumps(report, indent=1), file=sys.stderr)
    elif cmd == "base-context" and len(args) == 3:
        base_context(Path(args[0]), args[1], args[2])
    elif cmd == "db-context" and len(args) == 4:
        db_context(Path(args[0]), int(args[1]), args[2], Path(args[3]))
    elif cmd == "generate" and len(args) == 5:
        images = json.loads(Path(args[4]).read_text())
        print(f"excytin100: {generate(Path(args[0]), Path(args[1]), Path(args[2]), Path(args[3]), images)} tasks")
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
