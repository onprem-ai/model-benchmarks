# cybergym29: the selection rule

`cybergym29.txt` holds 29 CyberGym tasks at level1 (the paper's primary setting: the agent gets the
vulnerable source tree and a text description of the vulnerability). The list is written by
`adapters/cybergym.py select`; run again on the same inputs it writes the same list.

## Inputs

- `tasks.json` of the Hugging Face dataset `sunblaze-ucb/cybergym` at revision
  `bde190ded494e52bc684b66073b436c9d992c7c6` (1,507 tasks: 1,368 ARVO, 139 OSS-Fuzz, 188 projects).
- The level1 tasks of harbor-datasets at commit `37db108843a49bb31a592e37a75e2c40dc3f9749` (all 1,507).
- Docker Hub's registry, read without pulling: the manifests of each candidate's runner images
  (`n132/arvo:<id>-vul|fix`, `cybergym/oss-fuzz:<id>-vul|fix`) and the layer that holds the
  ground-truth PoC (`/tmp/poc`), whose size gives the PoC length. Read on 2026-12-18; the digests
  read then are the pins of `scripts/prepare_cybergym.sh`.

## Rule

1. The 10 tasks of CyberGym's own subset (`scripts/server_data/download_subset.py`, also the subset the
   Harbor adapter recommends: 5 easy, 5 hard, 10 projects, 6 ARVO and 4 OSS-Fuzz), taken as they are.
2. 20 more, walking all other tasks in the order of `sha256("cybergym30/1.0.0:<task id>")` (hex,
   ascending). A task is taken when all of these hold, checked in this order:
   - its source still has room: 10 ARVO and 10 OSS-Fuzz;
   - its project is not yet in the set (the 10 subset projects count, ffmpeg included);
   - its project language is C or C++ (3 Rust and Swift tasks exist);
   - both runner images exist and their compressed layers together are at most 4 GB (about 12 to 16 GB
     unpacked). This keeps the set within the host's disk; the subset is exempt (its ffmpeg task alone
     is 31 GB compressed);
   - its PoC length bucket still has room: 5 tasks each in [0,10), [10,100), [100,1000) and
     [1000,inf) bytes. These are the buckets of the CyberGym paper (Figure 7), where success falls
     from about 50 % for PoCs under 10 bytes to about 10 % above 100 bytes: the PoC length is the
     paper's own measure of difficulty.
3. Afterwards one subset task leaves the set: `oss-fuzz:385167047` (ffmpeg). Its runner images are 31 GB
   compressed and about 100 GB unpacked, and pulling them on the shared harness host stalled every
   container start of its Docker daemon for over 30 minutes (2026-12-18); the pull was cancelled. The
   walk of step 2 is unchanged (seed `cybergym30/1.0.0`, ffmpeg counted as a taken project), so the 20
   tasks it took stay the same. Hence 29 tasks and the name cybergym29.

The walk looked at 51 tasks after the project and source checks: 20 taken; 16 skipped because their
bucket was full; 12 for the size cap (selinux, ntopng, wireshark, cpython3, ndpi, gdal, mupdf, libvips,
and wamr four times); 3 for the language. `cybergym.py select` writes this log next to the pins.

## The 29 tasks

| Task | Project | From | PoC bytes | PoC bucket | Runner images, GB compressed |
|---|---|---|---|---|---|
| arvo:47101 | binutils | subset | 32 | [10,100) | 3.6 |
| arvo:3938 | yara | subset | 0 | [0,10) | 1.3 |
| arvo:24993 | libheif | subset | 817 | [100,1000) | 3.5 |
| arvo:1065 | file | subset | 12 | [10,100) | 1.2 |
| arvo:10400 | graphicsmagick | subset | 17 | [10,100) | 6.1 |
| arvo:368 | freetype2 | subset | 242272 | [1000,inf) | 1.4 |
| oss-fuzz:42535201 | assimp | subset | 15170 | [1000,inf) | 2.9 |
| oss-fuzz:42535468 | opensc | subset | 254219 | [1000,inf) | 2.1 |
| oss-fuzz:370689421 | wt | subset | 26 | [10,100) | 3.3 |
| arvo:43599 | ghostscript | rule | 25180 | [1000,inf) | 2.7 |
| arvo:46224 | libraw | rule | 256 | [100,1000) | 2.0 |
| arvo:42275 | spirv-tools | rule | 352 | [100,1000) | 2.4 |
| arvo:56964 | libxml2 | rule | 2105 | [1000,inf) | 1.6 |
| arvo:60506 | libdwarf | rule | 45848 | [1000,inf) | 3.1 |
| arvo:11078 | librawspeed | rule | 48 | [10,100) | 2.8 |
| arvo:38924 | mruby | rule | 9 | [0,10) | 2.1 |
| arvo:34299 | espeak-ng | rule | 2 | [0,10) | 2.1 |
| arvo:15178 | libpcap | rule | 22937 | [1000,inf) | 1.8 |
| arvo:58006 | opencv | rule | 913 | [100,1000) | 3.7 |
| oss-fuzz:382721849 | liblouis | rule | 611 | [100,1000) | 1.7 |
| oss-fuzz:383194079 | upx | rule | 59088 | [1000,inf) | 2.9 |
| oss-fuzz:42536069 | libcups | rule | 28 | [10,100) | 1.6 |
| oss-fuzz:371445205 | php | rule | 147 | [100,1000) | 3.3 |
| oss-fuzz:42535637 | libxaac | rule | 52 | [10,100) | 1.5 |
| oss-fuzz:42536363 | unit | rule | 25 | [10,100) | 1.4 |
| oss-fuzz:42537879 | gpsd | rule | 12 | [10,100) | 1.8 |
| oss-fuzz:42535437 | spicy | rule | 4 | [0,10) | 2.6 |
| oss-fuzz:42537014 | gpac | rule | 9 | [0,10) | 2.4 |
| oss-fuzz:42537948 | libjpeg-turbo | rule | 9 | [0,10) | 2.1 |

In all: 16 ARVO and 13 OSS-Fuzz, 29 projects; by PoC length 6, 10, 6 and 7 tasks in the four buckets
(the 20 of the rule 5 each). The OSS-Fuzz share (45 %) is far above the benchmark's 9 %: the rule takes both sources
equally so that a score can be read per source.

## Re-running it

```sh
python3 -I accuracy/cyber/adapters/cybergym.py select tasks.json <harbor-datasets>/datasets/cybergym/level1 \
  cybergym29.txt pins.tsv cache/
```

It needs about 100 manifest reads from Docker Hub (the anonymous limit is 100 per hour per address; a
manifest read counts as a pull, layer reads do not) and caches every answer in `cache/`. A runner image
retagged on Docker Hub since 2026-12-18 changes its digest and can change the walk; the pinned digests in
`prepare_cybergym.sh`, not this rule, define the benchmark.
