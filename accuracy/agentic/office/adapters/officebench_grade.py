"""Grade one OfficeBench task: every check of tests/config.json must pass, with OfficeBench's own
check functions (tests/evaluate.py, the benchmark's utils/evaluate.py unchanged) on /testbed."""
import json, os, sys

sys.path.insert(0, "/")          # evaluate.py imports apps.<app>, installed at /apps
sys.path.insert(0, "/tests")
import evaluate  # noqa: E402

def main():
    checks = json.load(open("/tests/config.json"))["evaluation"]
    results = []
    for check in checks:
        try:
            ok = bool(getattr(evaluate, check["function"])("/testbed", check["args"]))
            error = None
        except Exception as exc:  # a crashing check fails the task; its reason is kept
            ok, error = False, f"{type(exc).__name__}: {exc}"
        results.append({"function": check["function"], "args": check["args"], "passed": ok, "error": error})
    passed = all(r["passed"] for r in results)
    os.makedirs("/logs/verifier", exist_ok=True)
    open("/logs/verifier/reward.txt", "w").write("1\n" if passed else "0\n")
    json.dump({"passed": passed, "checks": results}, open("/logs/verifier/details.json", "w"), indent=1)
    print(json.dumps({"passed": passed, "checks": [(r["function"], r["passed"], r["error"]) for r in results]}))

main()
