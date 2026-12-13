"""Record an OfficeQA answer's score at the tolerances the bundle reports beside the exact grade.

The task's reward is the exact grade (tolerance 0.0, set by prepare.sh in tests/config.json). This adds
/logs/verifier/details.json with the score at 0.0, 0.1, 1 and 5 % relative error, with the benchmark's
own reward.py. It never changes reward.txt; a failure is written into details.json with its reason.
"""
import json, sys
sys.path.insert(0, "/tests")

def main():
    details = {"tolerances": {}, "error": None}
    try:
        from reward import score_answer
        config = json.load(open("/tests/config.json"))
        try:
            prediction = open("/app/answer.txt", encoding="utf-8").read().strip()
        except FileNotFoundError:
            prediction = ""
        for tol in (0.0, 0.001, 0.01, 0.05):
            details["tolerances"][str(tol)] = float(score_answer(config["expected_answer"], prediction, tol))
    except Exception as exc:
        details["error"] = f"{type(exc).__name__}: {exc}"
    json.dump(details, open("/logs/verifier/details.json", "w"), indent=1)
    print(json.dumps(details))

main()
