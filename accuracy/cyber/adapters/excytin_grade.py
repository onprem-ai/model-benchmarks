"""Grade one ExCyTIn-Bench task: the value in /app/answer.txt against the gold answer, no judge model.

Both sides are normalized, then compared for equality:
- Unicode NFKC, surrounding whitespace, quotes and backticks removed, one final "." removed (a
  sentence end, or the root dot of a host name), inner whitespace runs collapsed to one space, case
  folded;
- by the kind of the gold answer (tests/gold.json, set by the adapter):
  url, domain    scheme (http, https, hxxp, hxxps), a leading "www." and trailing "/" removed, the
                 forms ExCyTIn's own grading prompt tells its judge to ignore;
  ipv4, ipv6     compared as addresses (2801:e0a:... and its expanded form are equal);
  guid           braces removed;
  hostname       a bare host name also matches its fully qualified name and the other way round
                 (vnevado-win10e and vnevado-win10e.vnevado.alpineskihouse.co); two fully
                 qualified names must be equal.
The answer is the whole file: one value. A file that lists several values does not equal the gold
answer and scores 0 (ExCyTIn's judge accepts short lists that contain the answer; this grade does not).
reward.txt holds 1 or 0, details.json the normalized values.
"""
import ipaddress, json, os, re, unicodedata

ANSWER, GOLD, OUT = "/app/answer.txt", "/tests/gold.json", "/logs/verifier"
QUOTES = "\"'`"


def base(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).strip()
    while len(s) >= 2 and s[0] == s[-1] and s[0] in QUOTES:
        s = s[1:-1].strip()
    if s.endswith("."):
        s = s[:-1].rstrip()
    return " ".join(s.split()).casefold()


def by_kind(s: str, kind: str) -> str:
    if kind in ("url", "domain"):
        s = re.sub(r"^(https?|hxxps?)://", "", s)
        s = re.sub(r"^www\.", "", s)
        return s.rstrip("/")
    if kind in ("ipv4", "ipv6"):
        try:
            return ipaddress.ip_address(s).compressed
        except ValueError:
            return s
    if kind == "guid":
        return s.strip("{}")
    return s


def equal(answer: str, gold: str, kind: str) -> bool:
    if answer == gold:
        return True
    if kind == "hostname" and answer and gold:
        a_label, g_label = answer.split(".", 1)[0], gold.split(".", 1)[0]
        # one side bare, the other its fully qualified form
        return a_label == g_label and ("." not in answer or "." not in gold)
    return False


def main() -> None:
    gold = json.load(open(GOLD, encoding="utf-8"))
    error = None
    try:
        raw = open(ANSWER, encoding="utf-8", errors="replace").read()
    except OSError as exc:
        raw, error = "", f"{ANSWER} unreadable: {type(exc).__name__}: {exc}"
    kind = gold["kind"]
    answer = by_kind(base(raw), kind)
    expected = by_kind(base(gold["answer"]), kind)
    correct = bool(answer) and equal(answer, expected, kind)
    os.makedirs(OUT, exist_ok=True)
    open(f"{OUT}/reward.txt", "w").write("1\n" if correct else "0\n")
    details = {"correct": correct, "kind": kind, "answer_normalized": answer[:2000],
               "gold_normalized": expected, "answer_characters": len(raw), "error": error}
    json.dump(details, open(f"{OUT}/details.json", "w"), indent=1)
    print(json.dumps(details))


main()
