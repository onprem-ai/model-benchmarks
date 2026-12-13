"""Grade one LegalBench-RAG task: the cited character ranges of /app/answer.json against the gold passages.

Precision and recall as LegalBench-RAG defines them (characters of the cited ranges that fall inside
gold passages, over all cited characters; over all gold characters), with one change: the agent's
ranges are merged per file first, so a character cited twice counts once. The task's score is F1 of
the two; reward.txt holds it, details.json all three.
"""
import json, os

def merge(spans):
    out = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out

def main():
    gold = json.load(open("/tests/gold.json"))
    try:
        cited = json.load(open("/app/answer.json"))
        assert isinstance(cited, list)
    except Exception as exc:  # no or broken answer: score 0, reason kept
        cited, error = [], f"/app/answer.json unreadable: {type(exc).__name__}: {exc}"
    else:
        error = None
    by_file = {}
    for c in cited:
        try:
            by_file.setdefault(str(c["file_path"]), []).append((int(c["start"]), int(c["end"])))
        except Exception as exc:
            error = f"citation {c!r} ignored: {type(exc).__name__}: {exc}"
    retrieved = {f: merge([s for s in v if s[1] > s[0]]) for f, v in by_file.items()}
    gold_spans = [(g["file_path"], g["span"][0], g["span"][1]) for g in gold]
    overlap = sum(max(0, min(e, ge) - max(s, gs))
                  for f, gs, ge in gold_spans for s, e in retrieved.get(f, []))
    total_retrieved = sum(e - s for spans in retrieved.values() for s, e in spans)
    total_gold = sum(ge - gs for _, gs, ge in gold_spans)
    precision = overlap / total_retrieved if total_retrieved else 0.0
    recall = overlap / total_gold if total_gold else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    os.makedirs("/logs/verifier", exist_ok=True)
    open("/logs/verifier/reward.txt", "w").write(f"{f1:.6f}\n")
    details = {"precision": precision, "recall": recall, "f1": f1, "cited_characters": total_retrieved,
               "gold_characters": total_gold, "citations": len(cited), "error": error}
    json.dump(details, open("/logs/verifier/details.json", "w"), indent=1)
    print(json.dumps(details))

main()
