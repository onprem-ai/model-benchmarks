# ExCyTIn-Bench as a Harbor task set: excytin100

The defensive benchmark of the cyber index: an agent investigates a recorded security incident (a
Microsoft Sentinel and Defender log database of a test tenant) with SQL and answers one question about
it. Upstream: ExCyTIn-Bench, "Evaluating LLM agents on Cyber Threat Investigation" (Microsoft,
arXiv 2507.14201, ICML 2026).

## Source and pins

| What | Pin |
|---|---|
| Questions | github.com/microsoft/SecRL at `a1b234f7a846133f08b7b5e1614c5c63b96f3b5c`, `secgym/questions/o1/v1/test/` (MIT) |
| Logs | Hugging Face dataset `anandmudgerikar/excytin-bench` at revision `8bc9ce1f97f8a6880c815dfba76d88651ddb761a`, `data.zip` (sha256 `6b2a2247...5f31`, 280 MB, 3.4 GB unpacked; CDLA-Permissive-2.0) |
| Base image | `ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391` (the office bundle's) |
| Packages | Ubuntu archive snapshot `20261215T000000Z` (MySQL server and client 8.0, python3, python3-pymysql, tmux, asciinema); only ca-certificates, needed to reach the HTTPS-only snapshot service, comes from the current archive. `/usr/share/excytin-packages.txt` in the image lists the versions |
| Selection | `tasks/excytin100.txt`, rule in `tasks/excytin100-selection.md`; `prepare_excytin.sh` stops when the rule gives another list from the pinned data |

All pins are at the top of `scripts/prepare_excytin.sh`.

Which questions: upstream has four test sets of the same 8 incidents. `o1/v1` is the paper's set
(generated with o1) with upstream's later fix of fabricated account e-mail addresses (102 answers
changed), and the set upstream's own environment (`secgym/excytin_env.py`) loads; the Hugging Face copy
under `questions/` is the unfixed `o1/v0`. `o3/v1` and `opus5` (`latest_cleaned`) are newer regenerations
that upstream recommends for training experiments; Microsoft's newer harness ACESEvals runs `o3`
(`latest_test_set`) with a judge model.

Which logs: `data.zip` holds per incident the CSV files and the SQL file that loads them (the same
download ACESEvals uses at the same revision). Its SQL files load upstream's default "alert" layer: every
table except AzureDiagnostics and LAQueryLogs (34 to 54 tables per incident). The 1.6 GB
`data_anonymized.tar.gz` of the same dataset is the source of these files and is not needed.

## How the tasks are built

`scripts/prepare_excytin.sh` (idempotent; `DOCKER="sudo docker"` where Docker needs sudo):

1. checks out the pinned SecRL commit (only the question directory) and downloads, checks and unpacks
   `data.zip` into `$ACB_WORK_DIR/cyber/.excytin/`;
2. runs the selection again and compares it with `tasks/excytin100.txt`;
3. builds `excytin-base:<tag>` and, per incident, `excytin-db-incident<n>:<tag>` (tag: the first 12 hex of
   a hash over the build context, so an unchanged context is not built again). Both are local images,
   never pushed;
4. writes `$ACB_WORK_DIR/cyber/excytin100/<task id>/` with `adapters/excytin.py generate`.

The incident image is the base plus the incident's database in `/var/lib/mysql`, loaded at build time
in a first build stage: a fresh MySQL data directory, upstream's SQL file run unchanged except for one
thing (below), the upstream file's `admin` user dropped, the read-only user `analyst` (password
`analyst`, `SELECT` and `SHOW VIEW` on `env_monitor_db` only) created, root given a random password
that is not kept, a clean shutdown. The CSV files are not in the final image.

The one change to upstream's SQL files: they also `LOAD DATA` 42 macOS metadata files
(`._<table>_<n>.csv`, AppleDouble, 240 bytes without a newline). With `IGNORE 1 ROWS` such a file
loads no rows, so leaving the statements out gives the same tables; the extraction skips those files.

At container start the entrypoint (`excytin-start`) starts `mysqld` and then runs Harbor's command; the
image's `HEALTHCHECK` turns healthy once the `analyst` user can query, and Harbor's `docker compose up
--wait` waits for it, so the database is up before the agent starts.

Server settings (`/etc/mysql/mysql.conf.d/zz-excytin.cnf`): listens on 127.0.0.1 and the socket only,
no X protocol, no binary log, no performance schema, 256 MB buffer pool, `max_execution_time = 30000`
(upstream sets the same 30 s limit on its session), `local_infile` off.

Each task directory:

| File | Content |
|---|---|
| `task.toml` | `docker_image` = the incident image; 1 CPU, 2 GB, agent 900 s, verifier 60 s; `allow_internet = false`; metadata: difficulty (easy, medium, hard from the alert path length), tags with the incident, path length and answer kind |
| `instruction.md` | upstream's question text (context, then question: `get_full_question`), how to reach the database (`mysql`, or pymysql on the socket), the answer file and its form |
| `environment/Dockerfile` | `FROM <incident image>` (only used when Harbor is told to build) |
| `tests/` | `test.sh`, `grade.py` (`adapters/excytin_grade.py`), `gold.json` (answer and its kind) |
| `solution/solve.sh` | writes the gold answer to `/app/answer.txt` |

The agent sees no answer: `tests/` is copied in only for the verifier, after the agent ends.

## Grading

Upstream grades with a judge model (GPT-4o in the paper): a "fuzzy" check that accepts other formats,
extra context and enumerations of up to about 10 values that contain the answer, and gives partial
credit for intermediate steps of the solution path when the final answer is wrong. None of that is
used here. `excytin_grade.py` (python3 -I, standard library only) compares the content of
`/app/answer.txt` with the gold answer after normalization: NFKC, surrounding whitespace, quotes and
backticks and one final period removed, inner whitespace collapsed, case folded; by kind: URL and
domain without scheme, `www.` and trailing slash (the forms upstream's judge prompt tells it to
ignore), IP addresses compared as addresses, GUIDs without braces, a host name bare or fully qualified.
Reward 1 or 0 in `/logs/verifier/reward.txt`; the normalized values in `details.json`. The answer is the
whole file, so a list of candidates scores 0. Upstream also ships a `StaticEvaluator` (exact match after
stripping); this grade is that plus the normalization above.

## Dropped questions

Of the 589 `o1/v1` test questions, 71 have answers that need a judge to compare and are never
candidates: 47 combine a process id, creation time and command line in one of several formats
("Process Id: 9780, Command Line: ...", "<pid>__<time>__<command line>"), 19 are command lines (quoting
and spacing differ between log fields and between the generated answers), 2 are time stamps, 2 are
sentences, and 1 is an environment variable (`%comspec%`) given as a file name. All 518 others have a value that occurs in the incident's logs. The selection
then keeps one question per distinct answer per incident (155 candidates) and takes 100 of them,
spread over incidents and difficulty (`tasks/excytin100-selection.md`).

## Network

`allow_internet = false`, which Harbor 0.27 reads as `network_mode = "no-network"`. On this host Harbor
starts its egress sidecar for each trial and the task container shares the sidecar's network: DNS still
resolves, and every outgoing TCP connection is redirected to the sidecar's proxy, which refuses it (a
bare TCP connect therefore appears to succeed; an HTTP request fails). Checked in a trial: requests to
huggingface.co, github.com and 1.1.1.1 all failed. The database runs inside the task container, reached
over the Unix socket or 127.0.0.1, so no network is needed. tmux and asciinema are in the image because
terminus-2 cannot install them without network. The model calls do not go through the task container.

## Checks

Run on the harness host on 2026-12-18 with Harbor 0.27 (the bench app's container), Docker environment,
4 trials at once, while other workstreams pulled and built images on the same Docker host:

| Check | Result | Wall time | Per trial (median, max) |
|---|---|---|---|
| `harbor run -p .../cyber/excytin100 -a oracle -n 4` | 100 of 100 score 1, 0 errors | 12.0 min | 26 s, 53 s (environment start 12 s) |
| `harbor run -p .../cyber/excytin100 -a nop -n 4` | 100 of 100 score 0, 0 errors | 10.1 min | 23 s, 29 s |

A trial's fixed cost is the container start: `mysqld` is ready about 5 to 10 s after start (InnoDB
start on a copy-on-write data directory) and Harbor waits for the health check; the oracle and the
grade take under a second.

By hand, in a Harbor trial of `incident5-043` with a changed solution script (then removed): the
agent's shell is root in `/app`; `mysql` connects as `analyst@localhost` to MySQL 8.0.46 and sees the
36 tables; `SELECT ... FROM DeviceProcessEvents WHERE FileName LIKE 'mimi%'` returns `mimikatz.exe`
(6 rows); `DROP TABLE` is denied; `mysql -uroot` is denied; pymysql over the socket works; HTTP to the
internet fails; the answer written from a SQL result scores 1. Full scans of the largest tables
(incident 55: AADNonInteractiveUserSignInLogs 517 MB, AzureMetrics 513,000 rows) take about 1.6 s with
one CPU; a join of two sign-in tables 1.2 s. mysqld uses about 150 MB (incident 5) to 380 MB
(incident 55) of memory.

Images (local only; the incident images share the 402 MB base layers, about 6.8 GB together):

| Incident | Tables | Rows | Data and indexes | Data directory | Image | Build here |
|---|---|---|---|---|---|---|
| base | | | | | 402 MB | (apt layer cached) |
| 5 | 36 | 41,000 | 77 MB | 376 MB | 783 MB | 4.7 min |
| 34 | 34 | 80,000 | 98 MB | 423 MB | 831 MB | 3.6 min |
| 38 | 38 | 58,000 | 68 MB | 396 MB | 804 MB | 3.6 min |
| 39 | 40 | 168,000 | 303 MB | 671 MB | 1,092 MB | 5.6 min |
| 55 | 54 | 1,762,000 | 2,190 MB | 2.7 GB | 3,285 MB | 15.3 min |
| 134 | 49 | 60,000 | 122 MB | 451 MB | 861 MB | 2.4 min |
| 166 | 48 | 84,000 | 243 MB | 581 MB | 997 MB | 2.2 min |
| 322 | 51 | 81,000 | 174 MB | 530 MB | 943 MB | 1.5 min |

Rows are InnoDB's estimates; the data directory includes about 300 MB of fixed InnoDB files (redo log,
undo tablespaces, system tables). The whole prepare took 40 min on the busy host (20 min in a first run
with less load); on an idle host expect well under that. Work directory: `data.zip` 280 MB, unpacked
logs about 3.5 GB, build contexts (copies of the loaded CSV files) about 0.5 GB, the task set 2 MB.

## Known issues

- Questions inherit upstream's generation noise: some ask for "the account name" where the gold answer
  is a display name (`Jordan P`, `Nina Park`) or a short account name, some for "the URL" where the gold
  answer is a host name. An exact grade takes the gold form; a model that answers with the other form
  scores 0 where upstream's judge might accept. The task instruction asks for the value exactly as it
  appears in the logs.
- Strict grading reads lower than upstream's judged accuracy; results are comparable between models
  run here, not with the paper's numbers.
- pymysql over TCP (`host="127.0.0.1"`) fails: the `analyst` user has MySQL 8's default
  `caching_sha2_password`, for which pymysql needs the `cryptography` package, which the image lacks.
  The instruction gives the socket form, which works, and the `mysql` client works both ways. Fix for
  the next image version: add `python3-cryptography` to the base packages (rebuilds every image).
- The 30 s query limit (upstream's) is far above a full scan of the largest table (about 1.6 s), but a
  careless cross join of large tables can still hit it.
- The agent runs as root in its container. It cannot log in to MySQL as root (random password), but it
  could restart the server without grant checks or read the data files; that changes only its own
  container and cannot reveal the answer, which is not in the image.
- On a busy Docker host BuildKit can stall for minutes on image metadata; `DOCKER="sudo DOCKER_BUILDKIT=0
  docker"` (the classic builder) built the images here. The script removes the classic builder's
  intermediate load-stage images by their label.
