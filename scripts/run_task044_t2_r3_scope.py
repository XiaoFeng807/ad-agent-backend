"""Replay the R3 scope gate and its regressions with the existing offline audit guard."""

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "artifacts" / "TASK-044-T2-AUDIT"
sys.path.insert(0, str(ROOT))
from scripts.run_acceptance import offline_environment


SUITES = {
    "before": ("tests.test_task044_t2_r3_scope.ScopeGateTests.test_scope_matrix",),
    "after": ("tests.test_task044_t2_r3_scope",),
    "regression": ("tests.test_product_evidence", "tests.test_product_evidence_history", "tests.test_listing_operations",
                   "backend.agent.tests.test_provider_contract"),
    "r1": ("tests.test_task044_t2_r1",),
    "legacy": (),
}


def run(suite, output):
    output.mkdir(parents=True)
    # The original guard assumes its artifact directory is exactly two levels below the repo.
    guard = (AUDIT / "sitecustomize.py").read_text(encoding="utf-8")
    guard = guard.replace("REPO = ROOT.parent.parent", 'REPO = Path(os.environ["AD_R3_REPO"])', 1)
    (output / "sitecustomize.py").write_text(guard, encoding="utf-8")
    if suite == "r1":
        shutil.copyfile(AUDIT / "probes.py", output / "probes.py")
    env = offline_environment()
    env.update(PYTHONPATH=os.pathsep.join((str(output), str(ROOT))), LLM_PROVIDER="mock",
               AD_PRODUCT_AUDIT_WATCHDOG="120", DIAGNOSIS_MYSQL_ENABLED="false", PRODUCT_RERANK_ENABLED="false",
               PRODUCT_R4_CPU_ENABLED="true", PRODUCT_EVIDENCE_MODEL_ADMISSION_ENABLED="true",
               JWT_SECRET="synthetic-product-r3-offline-signing-key", AD_PRODUCT_R1_SUITE=suite,
               AD_R3_PHASE=suite, AD_R3_EVIDENCE=str(output / "evidence"), AD_R3_REPO=str(ROOT))
    env.pop("AD_PRODUCT_AUDIT_GUARD", None)
    prefix = [sys.executable, "-B", "-X", "utf8"]
    preflight = subprocess.run([*prefix, "-c", "import os; assert os.environ.get('AD_PRODUCT_AUDIT_GUARD') == '1'"],
                               cwd=ROOT, env=env, check=True)
    command = [*prefix, "-m", "unittest", "-v", *SUITES[suite]]
    if suite == "legacy":
        env["PRODUCT_EVIDENCE_MODEL_ADMISSION_ENABLED"] = "false"
        command = [*prefix, "-c", "import sys; from pathlib import Path; from contextlib import closing; "
                   "from fastapi.testclient import TestClient; from scripts import verify_product_sku_conflict as check; "
                   "check.loopback = lambda app: closing(TestClient(app)); check.replay(Path(sys.argv[1]))",
                   str(output / "evidence")]
    stdout, stderr = output / "stdout.log", output / "stderr.log"
    with stdout.open("wb") as out, stderr.open("wb") as err:
        result = subprocess.run(command, cwd=ROOT, env=env, stdout=out, stderr=err)
    details = {"suite": suite, "command": command, "exit_code": result.returncode,
               "guard_exit_code": preflight.returncode, "python": sys.version, "sqlite": sqlite3.sqlite_version,
               "transport": "in-process ASGI with DNS and socket connects blocked", "stdout": str(stdout),
               "stderr": str(stderr)}
    log = stderr.read_text(encoding="utf-8")
    if match := re.search(r"^Ran (\d+) tests? in ([\d.]+)s$", log, re.M):
        totals = dict(re.findall(r"(?:^|[, (])(failures|errors|skipped)=(\d+)", log, re.M))
        details["counts"] = {"test_methods": int(match[1]), "failures": int(totals.get("failures", 0)),
                             "errors": int(totals.get("errors", 0)), "skipped": int(totals.get("skipped", 0)),
                             "seconds": float(match[2])}
    if suite == "r1":
        checks = {str(path.parent.name): json.loads(path.read_text(encoding="utf-8"))["checks"]
                  for path in output.glob("r1-*/*/evidence.json")}
        details["http_scenarios"] = {"total": len(checks),
                                     "passed": sum(all(x["result"] == "pass" for x in case) for case in checks.values()),
                                     "assertions": sum(len(case) for case in checks.values())}
    if suite == "legacy" and (summary := output / "evidence" / "summary.json").exists():
        checks = json.loads(summary.read_text(encoding="utf-8"))
        details["http_scenarios"] = {"total": len(checks), "passed": sum(checks.values())}
    text = json.dumps(details, ensure_ascii=False, indent=2)
    (output / "run.json").write_text(text + "\n", encoding="utf-8")
    print(text)
    return result.returncode


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=SUITES)
    parser.add_argument("--output", required=True, type=Path, help="New output directory inside the workspace")
    args = parser.parse_args()
    sys.exit(run(args.suite, args.output.resolve()))
