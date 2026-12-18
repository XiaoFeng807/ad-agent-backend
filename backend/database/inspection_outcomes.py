"""Closed, domain-neutral result vocabulary, independent of transport and execution status."""

import json
from sqlite3 import IntegrityError

from backend.database import chat_groups, inspection_tasks

_REASONS = {
    "pending": ("running", "awaiting_takeover"),
    "cancelled": ("stopped", "superseded", "authorization_unconfirmed"),
    "failed": ("execution_error",),
    "waiting_report": ("report_missing", "coverage_missing"),
    "needs_review": ("incomplete_review", "invalid_model_output", "unverified_facts", "unresolved_order",
                     "legacy_unproven", "evidence_incomplete"),
    "pending_approval": ("proposal_saved",),
    "succeeded": ("approved", "inspection_verified", "no_action_verified"),
}
_STATUS = {reason: status for status, reasons in _REASONS.items() for reason in reasons}


def result(reason):
    return {"business_status": _STATUS[reason], "reason_code": reason}


def terminal(technical, reason, action_id):
    if technical == "failed":
        return result("execution_error")
    if technical in ("stopped", "superseded", "invalidated"):
        if reason == "authorization_unconfirmed":
            return result(reason)
        return result("stopped" if technical == "stopped" else "superseded")
    if technical != "completed" or bool(action_id) != (reason == "proposal_saved"):
        raise IntegrityError("inspection_result_mismatch")
    return result(reason or "evidence_incomplete")


def project(conn, owner, group, run_id, verify_action, may_recheck):
    """Caller must establish full current read authority. Never update historic decisions here."""
    row = conn.execute("""SELECT b.*, r.status, r.conversation_id, e.details, e.kind
        FROM background_inspections b JOIN chat_group_runs r USING(run_id)
        LEFT JOIN chat_group_entries e ON (e.run_id,e.id)=(b.run_id,b.answer_id)
        WHERE (b.run_id,b.user_id,r.conversation_id)=(?,?,?)""", (run_id, owner, group)).fetchone()
    if row is None or (row["answer_id"] is not None and row["kind"] != "assistant"):
        raise chat_groups.GroupNotFound
    if not row["finalized"]:
        return {**result("running"), "may_recheck": False}
    spec = json.loads(row["spec"])
    task = inspection_tasks.for_run(conn, run_id)
    evidence = json.loads(row["details"] or "{}")
    reason, status = row["reason_code"], row["business_status"]
    legacy = reason is None and status is None
    if not legacy and (reason not in _STATUS or _STATUS[reason] != status):
        raise chat_groups.GroupNotFound
    if task and (task["user_id"] != owner or task["conversation_id"] != group):
        raise chat_groups.GroupNotFound
    action_result = verify_action(conn, row, task, spec, evidence)
    if action_result:
        if row["status"] != "completed" or (not legacy and reason != "proposal_saved"):
            raise chat_groups.GroupNotFound
        decision = result(action_result)
    elif row["status"] != "completed":
        decision = terminal(row["status"], reason, None)
    elif legacy:
        waiting = (task and task["current_run_id"] == run_id and task["state"] == "waiting_report"
                   and (json.loads(task["dependency"] or "{}") or {}).get("missing_dates"))
        decision = result("report_missing" if waiting else "legacy_unproven")
    elif reason in ("proposal_saved", "approved") or not evidence or evidence.get("run_id") != run_id:
        raise chat_groups.GroupNotFound
    else:
        decision = result(reason)
    return {**decision, "may_recheck": bool(task and task["current_run_id"] == run_id and may_recheck(spec))}
