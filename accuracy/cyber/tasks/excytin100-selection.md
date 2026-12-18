# excytin100: how the 100 tasks are chosen

`excytin100.txt` lists 100 questions of ExCyTIn-Bench. `adapters/excytin.py select` writes the same list
again from the pinned sources (`scripts/prepare_excytin.sh` checks that before it builds anything).

Source: the test questions `secgym/questions/o1/v1/test/` of microsoft/SecRL at commit
`a1b234f7a846133f08b7b5e1614c5c63b96f3b5c`: the paper's test set with upstream's fix of fabricated
account e-mail addresses, and the set upstream's `excytin_env.py` loads. 589 questions over 8 incidents.

A task id is `incident<n>-<i>`: question `<i>` (0-based, 3 digits) of the incident's question file.

## Rule

1. **One checkable value.** The gold answer, with surrounding quotes and backticks removed, must be one
   value of a kind code can compare: IPv4 or IPv6 address, e-mail address or UPN, SID, GUID, hash, URL,
   Azure resource id, file name, number (AppId, process id), domain or host name, account name (one
   token) or display name (two or three words). Dropped (71): answers that combine fields ("Process Id:
   9780, Command Line: ...", "<pid>__<time>__<command line>"), command lines on their own, time stamps
   and sentences. Upstream grades these with a judge model that accepts other formats; an exact check
   would grade the format, not the investigation.
2. **Present in the logs.** The value must occur (case ignored) in the CSV files the incident's
   database loads; a URL without its scheme and trailing slash, a host name by its first label. All 518
   values of step 1 pass.
3. **One question per answer per incident.** Many questions of an incident ask for the same value (for
   example eight ask for AppId 100). Within an incident the questions are ordered by
   `sha256("excytin100/1.0.0:<task id>")` and only the first question per distinct answer (case
   ignored) stays: 155 candidates (363 repeats dropped).
4. **Spread over difficulty.** Upstream's difficulty of a question is the length of its shortest alert
   path (1, 3, 5, 7, 9; `experiments/result_analysis/analysis.py`). Here: 1 easy, 3 medium, 5 or more
   hard. Each incident's candidates are split by difficulty, each part kept in hash order, and the parts
   are taken in turn (hard, medium, easy) into the incident's queue.
5. **Spread over incidents.** The incidents are taken in turn in the order 5, 34, 38, 39, 55, 134, 166,
   322, one task from each queue per turn, an empty queue skipped, until 100.

## Result

| Incident | 5 | 34 | 38 | 39 | 55 | 134 | 166 | 322 | all |
|---|---|---|---|---|---|---|---|---|---|
| questions | 98 | 82 | 11 | 98 | 100 | 57 | 87 | 56 | 589 |
| candidates (step 3) | 29 | 12 | 5 | 32 | 36 | 11 | 13 | 17 | 155 |
| chosen | 15 | 12 | 5 | 15 | 15 | 11 | 13 | 14 | 100 |

Difficulty of the 100: 13 easy, 59 medium, 28 hard. Answer kinds: 19 IPv4, 16 file name, 14 GUID,
12 e-mail, 11 account name, 8 SID, 6 host name, 4 URL, 4 number, 4 display name, 1 domain, 1 Azure
resource id.

Of the 589 questions, 71 cannot be graded without a judge model (step 1); 363 more repeat an answer
already asked in the same incident (step 3) and are left out by the rule, not because they are broken.
