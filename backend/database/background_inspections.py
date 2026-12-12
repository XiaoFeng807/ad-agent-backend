"""SQLite admission, checkpoints and committed events for background inspections."""

import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from time import time_ns
from uuid import uuid4
from zoneinfo import ZoneInfo

from backend.database import chat_groups, database, inspection_tasks, inspection_worker_health as health
from backend.database import inspection_authority as authority
from backend.database import listing_operations, orders
from backend.database.listing_evidence import missing_report_dates, publication_inputs, publication_report_basis
from backend.observability import add_trace_step, end_trace, start_trace


TERMINAL = "finished"


def configured_model():
    if database.settings.DIAGNOSIS_MYSQL_ENABLED or database.sandbox_db_path() is None:
        return None
    return os.getenv("STOREPILOT_BACKGROUND_MODEL") or None


def upgrade_sqlite(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS background_inspections (
        run_id TEXT PRIMARY KEY REFERENCES chat_group_runs(run_id), user_id INTEGER NOT NULL,
        idempotency_key TEXT NOT NULL, request_json TEXT NOT NULL, spec TEXT NOT NULL,
        generation INTEGER NOT NULL DEFAULT 0, executor_id TEXT, finalized INTEGER NOT NULL DEFAULT 0,
        answer_id INTEGER UNIQUE REFERENCES chat_group_entries(id),
        UNIQUE (user_id, idempotency_key)
    )""")
    if "executor_id" not in {row[1] for row in conn.execute("PRAGMA table_info(background_inspections)")}:
        conn.execute("ALTER TABLE background_inspections ADD COLUMN executor_id TEXT")
    authority.upgrade_sqlite(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS background_inspection_events (
        run_id TEXT NOT NULL REFERENCES background_inspections(run_id), seq INTEGER NOT NULL,
        kind TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (run_id, seq)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS background_inspection_artifacts (
        artifact_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES background_inspections(run_id),
        generation INTEGER NOT NULL, result TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS background_inspection_checkpoints (
        run_id TEXT NOT NULL REFERENCES background_inspections(run_id), step TEXT NOT NULL,
        artifact_id TEXT UNIQUE NOT NULL REFERENCES background_inspection_artifacts(artifact_id),
        PRIMARY KEY (run_id, step)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS background_inspection_publications (
        user_id INTEGER NOT NULL, conversation_id TEXT NOT NULL, publication_id TEXT NOT NULL,
        windows TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES background_inspections(run_id),
        PRIMARY KEY (user_id, conversation_id, publication_id, windows)
    )""")
    from backend.database import inspection_subscriptions

    health.upgrade_sqlite(conn)
    inspection_subscriptions.upgrade_sqlite(conn)
    created = inspection_tasks.upgrade_sqlite(conn)
    if created and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='listing_change_receipts'").fetchone():
        _restore_publication_tasks(conn)


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def emit(conn, run_id, kind, **payload):
    conn.execute("""INSERT INTO background_inspection_events (run_id, seq, kind, payload)
        SELECT ?, coalesce(max(seq), 0) + 1, ?, ? FROM background_inspection_events WHERE run_id=?""",
                 (run_id, kind, _json(payload), run_id))


def basis(conn, user_id, candidates):
    """Read identity and source signatures without executing any evidence tools."""
    signatures = {}
    for candidate in candidates:
        target = {key: candidate[key] for key in listing_operations._TARGET_KEYS}
        sku = target["sku"]
        signatures[sku] = {}
        for kind in ("listing", "sales", "facts", "required_facts"):
            row = listing_operations._source(conn, user_id, target, kind=kind)
            signatures[sku][kind] = {
                "version": row["version"] if "version" in row.keys() else None,
                "sha256": hashlib.sha256(_json(dict(row)).encode()).hexdigest(),
            } if row is not None else None
    return signatures


def invalid_items(conn, owner, conversation_id, spec):
    try:
        chat_groups._group(conn, owner, conversation_id)
    except chat_groups.GroupNotFound:
        return [{"source": "conversation_owner"}]
    if conn.execute("SELECT 1 FROM users WHERE id=?", (owner,)).fetchone() is None:
        return [{"source": "conversation_owner"}]
    latest = basis(conn, owner, spec["candidates"])
    invalid = []
    for sku, original in spec["basis"].items():
        current = latest[sku]
        if current["listing"] is None:
            invalid.append({"sku": sku, "source": "product_scope"})
        else:
            invalid.extend({"sku": sku, "source": source, "expected_version": value and value["version"],
                            "current_version": current[source] and current[source]["version"]}
                           for source, value in original.items() if current[source] != value)
    return invalid


def accept(user_id, conversation_id, key, message, model, make_spec, trace_id, request_id, *, original_request=None):
    request_json = _json({"conversation_id": conversation_id, "message": message})
    with authority.transaction() as conn:
        group = chat_groups._group(conn, user_id, conversation_id)
        requires_authority = authority.required(conn)
        existing = conn.execute("SELECT run_id, request_json, spec FROM background_inspections "
                                "WHERE user_id=? AND idempotency_key=?", (user_id, key)).fetchone()
        if existing:
            old = json.loads(existing["spec"])
            if any(listing_operations.scope_error(conn, user_id, **{
                    key: candidate[key] for key in listing_operations._TARGET_KEYS})
                   for candidate in old.get("candidates", ())):
                raise chat_groups.GroupNotFound
            if requires_authority:
                authority.require_read(conn, original_request,
                                       authority.scope_for(user_id, conversation_id, old, run_id=existing["run_id"]))
            if existing["request_json"] != request_json:
                raise chat_groups.GroupConflict("idempotency_key_conflict")
            return existing["run_id"], False
        if group["archived"] or chat_groups._running(conn, conversation_id):
            raise chat_groups.GroupConflict("工作群已归档或已有一轮正在运行")
        if requires_authority:
            authority.bind_interactive(conn, original_request, authority.scope_for(user_id, conversation_id, {}),
                                       "resolve")
        now = chat_groups.alert_review.now()
        spec = make_spec(conn, user_id, message, now)
        health.require(conn, health.ORDINARY)
        binding = (authority.bind_interactive(conn, original_request,
                                             authority.scope_for(user_id, conversation_id, spec), "inspect")
                   if requires_authority else None)
        spec.update(model=model, basis=basis(conn, user_id, spec["candidates"]))
        options = {"binding": binding} if binding is not None else {}
        run_id = _insert(conn, user_id, conversation_id, key, message, request_json, spec, now, trace_id, request_id,
                         **options)
        health.require(conn, health.ORDINARY)
        return run_id, True


def _insert(conn, user_id, conversation_id, key, message, request_json, spec, now, trace_id, request_id, *, binding=None):
    run, _ = chat_groups._accept(conn, user_id, conversation_id, trace_id, message, 1,
                                 background=True, requested_at=now)
    conn.execute("""INSERT INTO background_inspections (run_id, user_id, idempotency_key, request_json, spec)
                    VALUES (?, ?, ?, ?, ?)""", (run.run_id, user_id, key, request_json, _json(spec)))
    authority.insert(conn, run.run_id, binding)
    emit(conn, run.run_id, "accepted", trace_id=trace_id, request_id=request_id, acquired_ns=run.slot_acquired_ns)
    return run.run_id


def publication_visible(conn, user_id, publication):
    target = publication["target"]
    return (not listing_operations.scope_error(conn, user_id, **target)
            and orders.has_access(conn, user_id, publication["snapshot"]["source"], target["shop_id"]))


def _publication_scope(publication, windows, allow_listing_proposal):
    return _json([publication["snapshot"]["source"], publication["target"], windows, allow_listing_proposal])


def _publication_dependency(spec, report, listing_version, document_version):
    return {"input_sha256": spec["input_digest"], "publication_id": spec["publication"]["publication_id"],
            "sales_version": spec["publication"]["snapshot"]["version"],
            "report": report.get("report"), "missing_dates": missing_report_dates(report),
            "document_version": document_version, "listing_version": listing_version}


def _publication_state(status, dependency, action_id):
    if action_id:
        return "pending_approval"
    if dependency and dependency["missing_dates"]:
        return "waiting_report"
    return "retryable" if status == "invalidated" else "completed"


def _restore_publication_tasks(conn):
    rows = conn.execute("""SELECT b.run_id,b.user_id,b.spec,b.finalized,b.generation,g.conversation_id,
            g.status,e.details,p.action_id,c.receipt_id
        FROM background_inspections b JOIN chat_group_runs g USING(run_id)
        LEFT JOIN chat_group_entries e ON e.id=b.answer_id
        LEFT JOIN listing_change_proposals p ON p.entry_id=b.answer_id
        LEFT JOIN listing_change_receipts c USING(action_id)
        WHERE json_type(b.spec,'$.publication')='object'
          AND NOT EXISTS (SELECT 1 FROM inspection_task_rounds r WHERE r.run_id=b.run_id)
        ORDER BY b.rowid""").fetchall()
    for row in rows:
        spec = json.loads(row["spec"])
        scope_key = _publication_scope(spec["publication"], spec["windows"], spec.get("allow_listing_proposal", True))
        owner, group, run_id = (row[key] for key in ("user_id", "conversation_id", "run_id"))
        task = inspection_tasks.active(conn, owner, group, scope_key)
        inspection_tasks.enqueue(conn, owner, group, scope_key, run_id, task)
        if row["status"] == "running" and not row["finalized"]:
            if row["generation"]:
                inspection_tasks.claimed(conn, run_id)
            continue
        evidence = json.loads(row["details"] or "{}")
        dependency = None
        if report := evidence.get("publication_report"):
            dependency = _publication_dependency(spec, report, evidence["listing"]["version"],
                                                 evidence.get("active_document_version"))
        state = _publication_state(row["status"], dependency, row["action_id"])
        inspection_tasks.finish(conn, run_id, state, row["status"], _json(dependency) if dependency else None,
                                row["action_id"])
        if row["receipt_id"]:
            inspection_tasks.record_receipt(conn, run_id, row["action_id"], row["receipt_id"])


def accept_publication(user_id, conversation_id, publication_id, windows, recheck, model, reader, trace_id, request_id,
                       *, original_request=None):
    """Bind a server publication and its actual inputs in the group admission transaction."""
    with authority.transaction() as conn:
        group = chat_groups._group(conn, user_id, conversation_id)
        binding = None
        if authority.required(conn):
            from backend.database.order_sales import publication_scope

            scope = publication_scope(conn, user_id, publication_id)
            if scope is None or listing_operations.scope_error(conn, user_id, **scope["target"]):
                raise listing_operations.ListingNotFound
            scope.update(user_id=user_id, conversation_id=conversation_id, windows=windows, allow_listing_proposal=True)
            if not recheck and (original := _original_publication_run(conn, user_id, conversation_id, publication_id,
                                                                     windows)):
                authority.require_read(conn, original_request, {**scope, "run_id": original})
                return original, False
            binding = authority.bind_interactive(conn, original_request, scope, "propose")
        record = reader(conn, user_id, publication_id)
        if binding is not None and record is not None and (record["target"], record["source"]) != (
                scope["target"], scope["source"]):
            raise listing_operations.ListingNotFound
        options = {"binding": binding} if binding is not None else {}
        return _accept_publication(conn, group, publication_id, windows, recheck, model, record, trace_id, request_id,
                                   **options)


class PublicationReportUnused(LookupError):
    pass


def _original_publication_run(conn, user_id, conversation_id, publication_id, windows):
    key = (user_id, conversation_id, publication_id, _json(windows))
    row = conn.execute("""SELECT run_id FROM background_inspection_publications
        WHERE (user_id,conversation_id,publication_id,windows)=(?,?,?,?)""", key).fetchone()
    if row is not None:
        return row["run_id"]
    # Recover legacy readback only from the original persisted request identity.
    rows = conn.execute("""SELECT b.run_id FROM background_inspections b JOIN chat_group_runs r USING(run_id)
        WHERE (b.user_id,r.conversation_id)=(?,?)
        AND json_extract(b.request_json,'$.publication.publication_id')=?
        AND json_extract(b.request_json,'$.windows')=?
        AND json_extract(b.request_json,'$.subscription_id') IS NULL
        AND coalesce(json_extract(b.request_json,'$.allow_listing_proposal'),1)=1 LIMIT 2""",
                        (user_id, conversation_id, publication_id, json.dumps(windows, separators=(",", ":")))).fetchall()
    if len(rows) > 1:
        raise chat_groups.GroupConflict("inspection_replay_ambiguous")
    return rows[0]["run_id"] if rows else None


def _accept_publication(conn, group, publication_id, windows, recheck, model, record, trace_id, request_id,
                        *, expected_report=None, allow_listing_proposal=True, subscription_id=None, binding=None):
    user_id, conversation_id = group["user_id"], group["conversation_id"]
    notification_key = (user_id, conversation_id, publication_id, _json(windows))
    if record is None or record["publication_id"] != publication_id:
        raise listing_operations.ListingNotFound
    publication = {key: record[key] for key in ("publication_id", "target", "batch_id",
                                                "sequence", "published_at", "published_by_user_id")}
    publication["snapshot"] = listing_operations._order_snapshot(record)
    if not publication_visible(conn, user_id, publication):
        raise listing_operations.ListingNotFound
    if authority.required(conn) and binding is None:
        raise authority.AuthorityDenied("original_authority_unproven")
    if not recheck:
        original = _original_publication_run(conn, user_id, conversation_id, publication_id, windows)
        if original:
            return original, False
    now = chat_groups.alert_review.now()
    today = now.astimezone(ZoneInfo(listing_operations.SALES_TIMEZONE)).date().isoformat()
    if windows[-1] >= today:
        raise listing_operations.ListingInvalid("请提供两个已结束的销量比较窗口")
    spec = {"publication": publication, "windows": windows, "statistics_date": today, "model": model}
    scope_key = _publication_scope(publication, windows, allow_listing_proposal)
    task = inspection_tasks.active(conn, user_id, conversation_id, scope_key)
    inputs = publication_inputs(conn, user_id, conversation_id, spec)
    if (inputs["sales"] or {}).get("order_snapshot") != publication["snapshot"]:
        raise chat_groups.GroupConflict("listing_publication_superseded")
    if expected_report is not None:
        report = inputs["report"]
        if (report.get("report") or {}).get("import_id") != expected_report:
            raise PublicationReportUnused("report_unused")
        if publication_report_basis(report, None) is None and (task is None or not report["coverage"]):
            raise PublicationReportUnused("report_incomplete")
        if task and task["state"] == "waiting_report":
            dependency = json.loads(task["dependency"])
            previous = dependency["report"] or {}
            if report["report"]["version"] < previous.get("version", 0):
                raise PublicationReportUnused("report_unused")
            if dependency["missing_dates"] == missing_report_dates(report) and dependency["missing_dates"]:
                raise PublicationReportUnused("report_incomplete")
    spec["input_digest"] = listing_operations._digest(inputs)
    if subscription_id is not None:
        spec["subscription_id"] = subscription_id
    # The user key column is also used by the legacy HTTP route. Its ASCII limit
    # leaves this server-generated namespace independent of user keys.
    identity = [conversation_id, windows, spec["input_digest"]]
    if not allow_listing_proposal:
        spec["allow_listing_proposal"] = False
        identity.append("inspect")
    key = "发布:" + listing_operations._digest(identity)
    while existing := conn.execute("""SELECT b.run_id, r.status FROM background_inspections b
                JOIN chat_group_runs r USING (run_id) WHERE b.user_id=? AND b.idempotency_key=?""",
                                   (user_id, key)).fetchone():
        same_binding = binding is None or authority.load(conn, existing["run_id"]) == binding
        if not recheck or (existing["status"] in ("completed", "running") and same_binding):
            break
        key = "发布:" + listing_operations._digest([key, existing["run_id"]])
    if existing:
        # Normal HTTP replay is recognized by the original key above. A mutable
        # input digest must not make a different publication an HTTP replay.
        if not recheck:
            raise chat_groups.GroupConflict("inspection_replay_ambiguous")
        return existing["run_id"], False
    if group["archived"] or chat_groups._running(conn, conversation_id):
        raise chat_groups.GroupConflict("工作群已归档或已有一轮正在运行")
    task_type = health.REPORT if expected_report is not None else health.PUBLICATION
    health.require(conn, task_type)
    target = publication["target"]
    message = f"检查已发布的商品数据 · {target['shop_id']} / {target['marketplace_id']} / {target['sku']}"
    options = {"binding": binding} if binding is not None else {}
    run_id = _insert(conn, user_id, conversation_id, key, message, _json(spec), spec, now, trace_id, request_id, **options)
    task_id, number = inspection_tasks.enqueue(conn, user_id, conversation_id, scope_key, run_id, task)
    emit(conn, run_id, "task_ready", task_id=task_id, round=number)
    if allow_listing_proposal:
        conn.execute("""INSERT OR IGNORE INTO background_inspection_publications VALUES (?, ?, ?, ?, ?)""",
                     (*notification_key, run_id))
    health.require(conn, task_type)
    return run_id, True


@contextmanager
def _read():
    with closing(database.get_db(read_only=True)) as conn:
        conn.execute("BEGIN")
        yield conn


@contextmanager
def _history_view():
    with _read() as conn:
        if not authority.required(conn):
            yield conn
            return
    # A private GET orders its current read authorization with an A4 writer.
    # The old SSE reader uses _read directly and retains its own contract.
    with authority.transaction() as conn:
        conn.execute("PRAGMA query_only=ON")
        yield conn


def read(user_id, conversation_id, run_id, after=0, *, include_answer=False, current_request=None):
    with (_history_view() if include_answer else _read()) as conn:
        row = conn.execute("""SELECT r.status, b.finalized, b.answer_id, b.spec FROM background_inspections b
             JOIN chat_group_runs r USING (run_id) JOIN chat_groups g USING (conversation_id)
             WHERE b.run_id=? AND g.conversation_id=? AND b.user_id=? AND g.user_id=?
             AND EXISTS (SELECT 1 FROM users WHERE id=?)""",
                           (run_id, conversation_id, user_id, user_id, user_id)).fetchone()
        if row is None:
            raise chat_groups.GroupNotFound
        spec = json.loads(row["spec"])
        if include_answer and authority.required(conn):
            authority.require_read(conn, current_request,
                                   authority.scope_for(user_id, conversation_id, spec, run_id=run_id))
        events = [{"seq": event["seq"], "kind": event["kind"], **json.loads(event["payload"])}
                  for event in conn.execute("""SELECT seq, kind, payload FROM background_inspection_events
                      WHERE run_id=? AND seq>? ORDER BY seq""", (run_id, after))]
        result = {"run_id": run_id, "status": row["status"], "finalized": bool(row["finalized"]), "events": events}
        if publication := spec.get("publication"):
            if not publication_visible(conn, user_id, publication):
                raise chat_groups.GroupNotFound
            result["publication"] = publication
            result["windows"] = spec["windows"]
            result["input_sha256"] = spec["input_digest"]
            if task := inspection_tasks.for_run(conn, run_id):
                result["task_id"] = task["task_id"]
        if include_answer and row["answer_id"] is not None:
            answer = conn.execute("SELECT id, content, details FROM chat_group_entries WHERE id=?",
                                  (row["answer_id"],)).fetchone()
            details = json.loads(answer["details"] or "{}")
            if not chat_groups._listing_visible(conn, user_id, details):
                raise chat_groups.GroupNotFound
            result["answer"] = {"entry_id": f"entry:{answer['id']}", "content": answer["content"]}
        return result


def read_task(user_id, conversation_id, task_id, *, current_request=None):
    with _history_view() as conn:
        # Establish lineage and the scope for the current reader before loading
        # any task dependency, entry details, product content or action payload.
        task = conn.execute("""SELECT t.current_run_id, t.action_id, t.receipt_id,
                   json_extract(b.spec,'$.publication.target') AS target,
                   json_extract(b.spec,'$.publication.snapshot.source') AS source,
                   json_extract(b.spec,'$.windows') AS windows,
                   json_extract(b.spec,'$.subscription_id') AS subscription_id,
                   coalesce(json_extract(b.spec,'$.allow_listing_proposal'),1) AS may_propose
            FROM inspection_tasks t
            JOIN chat_groups g ON g.conversation_id=t.conversation_id AND g.user_id=t.user_id
            JOIN inspection_task_rounds r ON r.task_id=t.task_id AND r.run_id=t.current_run_id
            JOIN chat_group_runs c ON c.run_id=r.run_id AND c.conversation_id=g.conversation_id
            JOIN background_inspections b ON b.run_id=r.run_id AND b.user_id=t.user_id
            WHERE (t.user_id,t.conversation_id,t.task_id)=(?,?,?)""", (user_id, conversation_id, task_id)).fetchone()
        if task is None or not task["target"] or not task["source"] or not task["windows"]:
            raise chat_groups.GroupNotFound
        run_id = task["current_run_id"]
        target = json.loads(task["target"])
        windows = json.loads(task["windows"])
        publication = {"target": target, "snapshot": {"source": task["source"]}}
        governed = authority.required(conn)
        visible = True
        if governed:
            spec = {"publication": publication, "windows": windows, "allow_listing_proposal": task["may_propose"]}
            if task["subscription_id"] is not None:
                spec["subscription_id"] = task["subscription_id"]
            try:
                authority.require_read(conn, current_request,
                                       authority.scope_for(user_id, conversation_id, spec, run_id=run_id))
            except authority.AuthorityDenied as error:
                if error.reason != "authority_denied":
                    raise
                visible = False
        # UNKNOWN and session errors propagate directly. Only a definite lack of
        # full access may lead to a separate check for an existing receipt.
        if not visible or not publication_visible(conn, user_id, publication):
            if not task["action_id"] or not task["receipt_id"]:
                raise chat_groups.GroupNotFound
            if governed:
                authority.require_read(conn, current_request, {
                    "user_id": user_id, "conversation_id": conversation_id, "task_id": task_id,
                    "run_id": run_id, "action_id": task["action_id"], "receipt_id": task["receipt_id"],
                    "target": target, "receipt_only": True,
                })
            summary = listing_operations.read_task_receipt(
                conn, user_id, conversation_id, task_id, run_id, task["action_id"], task["receipt_id"], target)
            if summary is None:
                raise chat_groups.GroupNotFound
            return {"task_id": task_id, "run_id": run_id, "action_id": task["action_id"], **summary}

        body = conn.execute("""SELECT t.state,t.outcome,t.dependency,e.details FROM inspection_tasks t
            JOIN background_inspections b ON b.run_id=t.current_run_id
            LEFT JOIN chat_group_entries e ON e.id=b.answer_id AND e.run_id=b.run_id
            WHERE t.task_id=? AND t.current_run_id=? AND (t.action_id IS NULL OR EXISTS (
                SELECT 1 FROM listing_change_proposals p
                LEFT JOIN listing_change_receipts r ON r.action_id=p.action_id
                WHERE p.action_id=t.action_id AND p.run_id=b.run_id AND p.entry_id=b.answer_id
                  AND p.conversation_id=t.conversation_id AND r.receipt_id IS t.receipt_id
                  AND (p.shop_id,p.marketplace_id,p.sku)=(?,?,?)))""",
            (task_id, run_id, target["shop_id"], target["marketplace_id"], target["sku"])).fetchone()
        if body is None:
            raise chat_groups.GroupNotFound
        result = {"task_id": task_id, "state": body["state"], "run_id": run_id}
        if task["action_id"]:
            try:
                action = listing_operations.read_action(conn, user_id, conversation_id, run_id, task["action_id"],
                                                        check_pending=False)
            except (listing_operations.ListingNotFound, listing_operations.ListingConflict):
                raise chat_groups.GroupNotFound from None
            if action["target"] != target or action["receipt_id"] != task["receipt_id"]:
                raise chat_groups.GroupNotFound
            result.update(action_id=task["action_id"], receipt=action["receipt"])
            visible = "proposal" in action
        if not visible or (body["details"] and not chat_groups._listing_visible(
                conn, user_id, json.loads(body["details"]))):
            if result.get("receipt") is not None:
                return result
            raise chat_groups.GroupNotFound
        result.update(target=target, windows=windows, outcome=body["outcome"],
                      dependency=json.loads(body["dependency"]) if body["dependency"] else None)
        result["rounds"] = [dict(row) for row in conn.execute("""SELECT r.run_id,r.round,b.generation,g.status
            FROM inspection_task_rounds r JOIN background_inspections b USING(run_id)
            JOIN chat_group_runs g USING(run_id) WHERE r.task_id=? ORDER BY r.round""", (task_id,))]
        return result


_OPEN_RUN = """FROM background_inspections b
    JOIN chat_group_runs r USING (run_id) JOIN chat_group_run_slots s USING (run_id)
    WHERE b.finalized=0 AND s.user_id=b.user_id AND s.released_ns IS NULL"""

_SUBSCRIPTION_ACCESS = """EXISTS (
        SELECT 1 FROM inspection_subscriptions a JOIN chat_groups g USING(conversation_id)
        JOIN order_shop_access o ON (o.source,o.shop_id,o.user_id)=(a.source,a.shop_id,a.user_id)
        JOIN listing_test_shops l ON (l.shop_id,l.marketplace_id,l.user_id)=(a.shop_id,a.marketplace_id,a.user_id)
        JOIN listing_test_products p ON (p.shop_id,p.marketplace_id,p.sku)=(a.shop_id,a.marketplace_id,a.sku)
        WHERE a.subscription_id=json_extract(b.spec,'$.subscription_id') AND g.user_id=a.user_id AND NOT g.archived
    )"""

_PENDING = _OPEN_RUN + f"""
    AND r.status IN ('running', 'stopped', 'superseded')
    AND (r.status!='running' OR json_extract(b.spec,'$.subscription_id') IS NULL OR {_SUBSCRIPTION_ACCESS})"""

_EXECUTABLE = _PENDING + " AND r.status='running'"

_CLEANUP = _OPEN_RUN + f"""
    AND (r.status IN ('stopped','superseded') OR (
        r.status='running' AND json_extract(b.spec,'$.subscription_id') IS NOT NULL
        AND NOT {_SUBSCRIPTION_ACCESS}
    ))"""


def pending():
    with _read() as conn:
        return [(row["run_id"], row["generation"]) for row in conn.execute(
            "SELECT b.run_id, b.generation " + _PENDING + " ORDER BY s.acquired_ns, b.run_id")]


def pending_page(after=None, *, limit=8, execution_only=False):
    """Read a bounded pass through the existing queue without changing business cursors."""
    return _page(_EXECUTABLE if execution_only else _PENDING, after, limit)


def cleanup_page(after=None, *, limit=8):
    """Read control identifiers for cancelled or currently inaccessible subscription runs."""
    return _page(_CLEANUP, after, limit)


def _page(candidates, after, limit):
    select = "SELECT b.run_id,b.generation,s.acquired_ns " + candidates
    order = " ORDER BY s.acquired_ns,b.run_id LIMIT ?"
    with _read() as conn:
        if after is not None:
            page = conn.execute(select + " AND (s.acquired_ns,b.run_id)>(?,?)" + order, (*after, limit)).fetchall()
            if page:
                return page
        return conn.execute(select + order, (limit,)).fetchall()


def claim(run_id, executor_id, trace_id, *, execution_only=False):
    """Recheck eligibility while holding the process lock for this run."""
    with authority.transaction() as conn:
        candidates = _EXECUTABLE if execution_only else _PENDING
        row = conn.execute("SELECT b.*, r.conversation_id " + candidates + " AND b.run_id=?",
                           (run_id,)).fetchone()
        if row is None:
            return None
        spec = json.loads(row["spec"])
        needs_authority = authority.required(conn)
        if needs_authority and authority.defer_claim(conn, run_id, spec):
            return None
        job = _claim_generation(conn, row, executor_id, trace_id)
        job["spec"] = spec
        job["_require_authority"] = needs_authority
        inspection_tasks.claimed(conn, run_id)
        return job


def _claim_generation(conn, row, executor_id, trace_id):
    job = {**dict(row), "generation": row["generation"] + 1, "executor_id": executor_id,
           "trace_id": trace_id}
    conn.execute("UPDATE background_inspections SET generation=?, executor_id=? WHERE run_id=?",
                 (job["generation"], executor_id, job["run_id"]))
    _emit_execution(conn, job, "claimed")
    return job


def _cleanup_candidate(conn, run_id):
    return conn.execute("""SELECT b.run_id,b.user_id,b.generation,r.conversation_id,r.status,
        json_type(b.spec,'$.publication')='object' AS publication """ + _CLEANUP +
                        " AND b.run_id=?", (run_id,)).fetchone()


def cleanup_run(run_id, executor_id, trace_id):
    """With the original executor lock held, claim and finalize only a cleanup candidate."""
    with chat_groups._write() as conn:
        row = _cleanup_candidate(conn, run_id)
        if row is None:
            return None
        job = _claim_generation(conn, row, executor_id, trace_id)
        current = _fence(conn, job, cleanup=True)
        return _finish_cleanup(conn, job, current, row["publication"])


def cleanup_current(job):
    """Let the current lock holder close a newly ineligible run without another claim."""
    with _write_execution(job, "cleanup", cleanup=True) as (conn, current, _):
        row = _cleanup_candidate(conn, job["run_id"])
        if row is None:
            return None
        return _finish_cleanup(conn, job, current, row["publication"])


def finish_authority_denied(job):
    """Only the existing execution owner may finalize without protected output."""
    with _write_execution(job, "authority_cleanup", cleanup=True) as (conn, current, _):
        if not authority.required(conn):
            raise StaleExecution("authority_cleanup_outside_contract")
        return _finish_cleanup(conn, job, current, "publication" in job["spec"])


def _finish_cleanup(conn, job, current, publication):
    run = chat_groups.GroupRun(job["user_id"], job["conversation_id"], job["run_id"], job["trace_id"], 0)
    status = "stopped" if current == "running" else current
    if current == "running":
        run._finish(conn, status)
    return _finalize(conn, job, status, publication)


class StaleExecution(RuntimeError):
    pass


class Terminated(RuntimeError):
    pass


class AwaitingPublicationAccess(RuntimeError):
    pass


class Invalidated(RuntimeError):
    def __init__(self, items):
        self.items = items


def _fence(conn, job, *, cleanup=False):
    row = conn.execute("""SELECT b.generation, b.executor_id, b.finalized, b.user_id, b.spec, r.conversation_id,
                          r.status, s.released_ns, s.user_id AS slot_owner FROM background_inspections b
                          JOIN chat_group_runs r USING (run_id) JOIN chat_group_run_slots s USING (run_id)
                          WHERE b.run_id=?""", (job["run_id"],)).fetchone()
    if row is None:
        raise StaleExecution("run_not_found")
    if row["generation"] != job["generation"]:
        raise StaleExecution("generation_mismatch")
    if not row["executor_id"] or row["executor_id"] != job.get("executor_id"):
        raise StaleExecution("executor_mismatch")
    if row["user_id"] != job["user_id"] or row["conversation_id"] != job["conversation_id"]:
        raise StaleExecution("execution_context_mismatch")
    if "spec" in job and job["spec"] != json.loads(row["spec"]):
        raise StaleExecution("execution_spec_mismatch")
    if row["finalized"]:
        raise StaleExecution("run_finalized")
    if row["released_ns"] is not None or row["slot_owner"] != job["user_id"]:
        raise StaleExecution("slot_not_held")
    if row["status"] != "running":
        if row["status"] not in ("stopped", "superseded"):
            raise StaleExecution("run_not_executable")
        if not cleanup:
            raise Terminated
    return row["status"]


@contextmanager
def _write_execution(job, operation, *, cleanup=False, guard=False, action="inspect"):
    try:
        with authority.transaction() as conn:
            current = _fence(conn, job, cleanup=cleanup)
            if not guard or current != "running" or not authority.required(conn):
                yield conn, current, None
                return
            attempt = authority.arm(conn, job["run_id"])
        with authority.transaction() as conn:
            current = _fence(conn, job, cleanup=cleanup)
            if current != "running":
                yield conn, current, None
                return
            permission, failure = authority.review(conn, job["run_id"], attempt, action, operation)
            if failure is None:
                # Expected business rejections must roll back business writes
                # without turning a resolved authorization check into UNKNOWN.
                conn.execute("SAVEPOINT inspection_authorized_operation")
                try:
                    yield conn, current, permission
                except Exception as error:
                    if isinstance(error, (OSError, sqlite3.Error)) or not conn.in_transaction:
                        raise
                    conn.execute("ROLLBACK TO inspection_authorized_operation")
                    failure = error
                conn.execute("RELEASE inspection_authorized_operation")
        if failure is not None:
            raise failure
    except StaleExecution as error:
        trace_id = start_trace(source="background_inspection_fence")
        add_trace_step(trace_id, "background_inspection", "write_rejected", detail=operation,
                       status="error", error_code=str(error), runtime_call_id=job["run_id"],
                       evidence={key: job.get(key) for key in ("executor_id", "generation", "trace_id")})
        end_trace(trace_id, "rejected")
        raise


def _emit_execution(conn, job, kind, **payload):
    emit(conn, job["run_id"], kind, **payload, epoch_ns=time_ns(),
         **{key: job[key] for key in ("generation", "executor_id", "trace_id")})


def requires_authority(job):
    return job.get("_require_authority", False) or authority.enabled()


def validate(conn, job, *, permission=None):
    _fence(conn, job)
    if permission is not None:
        authority.enforce(permission)
    elif authority.required(conn):
        raise authority.AuthorityUnknown("inspection_authority_sequence_required")
    spec = job["spec"]
    if "publication" in spec:
        owner, group = job["user_id"], job["conversation_id"]
        try:
            current = chat_groups._group(conn, owner, group)
        except chat_groups.GroupNotFound:
            raise Invalidated([{"source": "conversation_owner"}]) from None
        if current["archived"] or not publication_visible(conn, owner, spec["publication"]):
            if "subscription_id" in spec:
                raise AwaitingPublicationAccess
            raise Invalidated([{"source": "product_scope"}])
        inputs = publication_inputs(conn, owner, group, spec)
        if listing_operations._digest(inputs) != spec["input_digest"]:
            raise Invalidated([{"source": "publication_inputs"}])
        return inputs
    if items := invalid_items(conn, job["user_id"], job["conversation_id"], spec):
        raise Invalidated(items)


def protected(job, operation, boundary, callback):
    """Order a short local read or the fixed SDK receiver against revocation commits."""
    with _write_execution(job, boundary, guard=True, action=operation) as (conn, _, permission):
        inputs = validate(conn, job, permission=permission)
        if permission is not None:
            authority.enforce(permission)
        return callback(conn, inputs)


def _publication_action(job, step=None):
    spec = job["spec"]
    return ("propose" if "publication" in spec and spec.get("allow_listing_proposal", True)
            and step in (None, "publication_draft") else "inspect")


def prepare(job, step, *, tool=None, runtime_call_id=None):
    with _write_execution(job, "prepare", guard=True, action=_publication_action(job, step)) as (conn, _, permission):
        if permission is not None or "publication" in job["spec"]:
            validate(conn, job, permission=permission)
        if permission is not None:
            authority.enforce(permission)
        row = conn.execute("""SELECT c.artifact_id, a.result FROM background_inspection_checkpoints c
                 LEFT JOIN background_inspection_artifacts a ON a.artifact_id=c.artifact_id AND a.run_id=c.run_id
                 WHERE c.run_id=? AND c.step=?""",
                           (job["run_id"], step)).fetchone()
        if row is not None:
            if row["result"] is None:
                raise StaleExecution("checkpoint_artifact_lineage_mismatch")
            _emit_execution(conn, job, "reused", step=step, artifact_id=row["artifact_id"])
            return row["artifact_id"], json.loads(row["result"])
        metadata = {"tool": tool, "runtime_call_id": runtime_call_id} if tool else {}
        _emit_execution(conn, job, "step_started", step=step, **metadata)
        return None


def checkpoint(job, step, result, *, tool=None, runtime_call_id=None):
    artifact_id = uuid4().hex
    with _write_execution(job, "checkpoint", guard=True,
                          action=_publication_action(job, step)) as (conn, _, permission):
        if permission is not None or "publication" in job["spec"]:
            validate(conn, job, permission=permission)
        if permission is not None:
            authority.enforce(permission)
        conn.execute("INSERT INTO background_inspection_artifacts VALUES (?, ?, ?, ?)",
                     (artifact_id, job["run_id"], job["generation"],
                      _json({"result": result, "tool_call_id": runtime_call_id})))
        conn.execute("INSERT INTO background_inspection_checkpoints VALUES (?, ?, ?)",
                     (job["run_id"], step, artifact_id))
        metadata = {"tool": tool, "runtime_call_id": runtime_call_id} if tool else {}
        _emit_execution(conn, job, "step_completed", step=step, artifact_id=artifact_id, **metadata)
    return artifact_id


def finish(job, status, content=None, evidence=None, *, invalid=None):
    run = chat_groups.GroupRun(job["user_id"], job["conversation_id"], job["run_id"], job["trace_id"], 0)
    with _write_execution(job, "finish", cleanup=True, guard=True,
                          action=_publication_action(job)) as (conn, current, permission):
        entry_id = action_id = dependency = None
        publication = "publication" in job["spec"]
        if (current == "running" and job["spec"].get("subscription_id") is not None
                and _cleanup_candidate(conn, job["run_id"]) is not None):
            return _finish_cleanup(conn, job, current, publication)
        if current != "running":
            status = current
        else:
            if status == "completed":
                inputs = validate(conn, job, permission=permission)
                if publication:
                    dependency = _publication_dependency(job["spec"], inputs["report"], inputs["listing"]["version"],
                                                         inputs["document_version"])
            if permission is not None:
                authority.enforce(permission)
            if invalid:
                _emit_execution(conn, job, "invalidated", items=invalid)
            if content is not None:
                entry_id = run._entry(conn, "assistant", content, details=_json(evidence) if evidence else None)
                if evidence and evidence.get("proposal") and publication:
                    action_id = listing_operations.create_group_proposal(conn, run, entry_id, evidence)
            run._finish(conn, status)
        return _finalize(conn, job, status, publication, entry_id, dependency, action_id)


def _finalize(conn, job, status, publication, entry_id=None, dependency=None, action_id=None):
    run_id = job["run_id"]
    released_ns = chat_groups.time_ns()
    released = conn.execute("""UPDATE chat_group_run_slots SET released_ns=?
        WHERE run_id=? AND released_ns IS NULL""", (released_ns, run_id)).rowcount
    conn.execute("UPDATE background_inspections SET finalized=1, answer_id=? WHERE run_id=?",
                 (entry_id, run_id))
    conn.execute("DELETE FROM background_inspection_authority_review WHERE run_id=?", (run_id,))
    if publication:
        state = _publication_state(status, dependency, action_id)
        inspection_tasks.finish(conn, run_id, state, status, _json(dependency) if dependency else None, action_id)
    _emit_execution(conn, job, TERMINAL, status=status, answer_id=entry_id,
                    released_ns=released_ns if released else None)
    return status, released_ns if released else None
