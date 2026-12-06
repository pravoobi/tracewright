"""A fake `playwright` CLI for run_tests tests. Prints the JSON report at $FAKE_PW_REPORT
(or exits with FAKE_PW_EXIT and no JSON) and records argv/env to $FAKE_PW_RECORD."""
import json
import os
import sys
import time

rec = os.environ.get("FAKE_PW_RECORD")
if rec:
    with open(rec, "w", encoding="utf-8") as f:
        json.dump({"argv": sys.argv[1:], "env": {k: v for k, v in os.environ.items()}, "cwd": os.getcwd()}, f)
if os.environ.get("FAKE_PW_SLEEP"):
    time.sleep(float(os.environ["FAKE_PW_SLEEP"]))
report = os.environ.get("FAKE_PW_REPORT")
if not report:
    sys.stderr.write("\x1b[31mError: no tests found\x1b[0m\n")
    sys.exit(int(os.environ.get("FAKE_PW_EXIT", "1")))
sys.stdout.write(open(report, encoding="utf-8").read())
sys.exit(1 if "fail" in open(report, encoding="utf-8").read() else 0)
