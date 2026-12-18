"""SQLite plan lifecycle operations for an already authorized write transaction."""


class PlanRejected(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _owned_plan(conn, plan_id, user_id):
    row = conn.execute(
        "SELECT id, status, archived_at FROM ad_plans WHERE id=? AND user_id=?",
        (plan_id, user_id),
    ).fetchone()
    if row is None:
        raise PlanRejected(404, "计划不存在")
    return dict(row)


def delete(conn, plan_id, user_id):
    _owned_plan(conn, plan_id, user_id)
    # Include persisted business references that predate explicit foreign keys.
    # A sandbox registration alone is disposable and has its own delete trigger.
    retained = conn.execute(
        """SELECT EXISTS (
            SELECT 1 FROM plan_metric_bindings WHERE plan_id=:plan
            UNION ALL SELECT 1 FROM diagnosis_tasks WHERE plan_id=:plan
            UNION ALL SELECT 1 FROM diagnosis_pause_proposals WHERE plan_id=:plan
            UNION ALL SELECT 1 FROM chat_group_pause_proposals WHERE plan_id=:plan
            UNION ALL SELECT 1 FROM alerts WHERE plan_id=:plan AND user_id=:owner
            UNION ALL SELECT 1 FROM materials WHERE plan_id=:plan AND user_id=:owner
        )""",
        {"plan": plan_id, "owner": user_id},
    ).fetchone()[0]
    if retained:
        raise PlanRejected(409, "plan_has_history")
    conn.execute("DELETE FROM ad_plans WHERE id=? AND user_id=?", (plan_id, user_id))


def set_archived(conn, plan_id, user_id, archived):
    plan = _owned_plan(conn, plan_id, user_id)
    if (plan["archived_at"] is not None) == archived:
        return plan
    if archived:
        conn.execute(
            """UPDATE ad_plans
               SET archived_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), status='paused'
               WHERE id=? AND user_id=?""",
            (plan_id, user_id),
        )
    else:
        conn.execute("UPDATE ad_plans SET archived_at=NULL WHERE id=? AND user_id=?", (plan_id, user_id))
    return _owned_plan(conn, plan_id, user_id)


def set_status(conn, plan_id, user_id, status):
    plan = _owned_plan(conn, plan_id, user_id)
    if status == "active" and plan["archived_at"] is not None:
        raise PlanRejected(409, "plan_archived")
    if plan["status"] != status:
        conn.execute("UPDATE ad_plans SET status=? WHERE id=? AND user_id=?", (status, plan_id, user_id))
        plan["status"] = status
    return plan


def toggle(conn, plan_id, user_id):
    plan = _owned_plan(conn, plan_id, user_id)
    if plan["archived_at"] is not None:
        raise PlanRejected(409, "plan_archived")
    status = "paused" if plan["status"] == "active" else "active"
    conn.execute("UPDATE ad_plans SET status=? WHERE id=? AND user_id=?", (status, plan_id, user_id))
    return status
