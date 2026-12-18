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
from backend.database import inspection_intents, inspection_outcomes, inspection_rechecks, inspection_sources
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
    columns = {row[1] for row in conn.execute("PRAGMA table_info(background_inspections)")}
    if "business_status" not in columns:
        conn.execute("ALTER TABLE background_inspections ADD COLUMN business_status TEXT")
    if "reason_code" not in columns:
        conn.execute("ALTER TABLE background_inspections ADD COLUMN reason_code TEXT")
    if "predecessor_run_id" not in columns:
        conn.execute("""ALTER TABLE background_inspections ADD COLUMN predecessor_run_id TEXT
                        REFERENCES background_inspections(run_id)""")
    inspection_intents.upgrade_sqlite(conn)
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


def _insert(conn, user_id, conversation_id, key, message, request_json, spec, now, trace_id, request_id, *,
            binding=None, admission=None):
    run, _ = chat_groups._accept(conn, user_id, conversation_id, trace_id, message, 1,
                                 background=True, requested_at=now)
    conn.execute("""INSERT INTO background_inspections (run_id, user_id, idempotency_key, request_json, spec)
                    VALUES (?, ?, ?, ?, ?)""", (run.run_id, user_id, key, request_json, _json(spec)))
    authority.insert(conn, run.run_id, binding)
    emit(conn, run.run_id, "accepted", trace_id=trace_id, request_id=request_id, acquired_ns=run.slot_acquired_ns)
    if admission is not None:
        admission.update(run=run, key=key, request=request_json)
    return run.run_id


def publication_visible(conn, user_id, publication):
    target = publication["target"]
    return (not listing_operations.scope_error(conn, user_id, **target)
            and orders.has_access(conn, user_id, publication["snapshot"]["source"], target["shop_id"]))


def effect_scope(publication):
    # An external change of the same target would conflict across logins, windows and groups.
    return listing_operations._digest(["inspection_action", listing_operations._key(publication["target"])])


def _scope_key(source, target, windows, allow_listing_proposal):
    return _json([source, target, windows, allow_listing_proposal])


def _publication_scope(publication, windows, allow_listing_proposal):
    return _scope_key(publication["snapshot"]["source"], publication["target"], windows, allow_listing_proposal)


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
                       *, original_request=None, request_key=None):
    """Bind a server publication and its actual inputs in the group admission transaction."""
    with authority.transaction() as conn:
        group = chat_groups._group(conn, user_id, conversation_id)
        binding = operation = None
        governed = authority.required(conn)
        if recheck and request_key is not None:
            operation = inspection_rechecks.identity(request_key, conversation_id, publication_id, windows)
        if governed or operation:
            from backend.database.order_sales import publication_scope

            scope = publication_scope(conn, user_id, publication_id)
            if scope is None or listing_operations.scope_error(conn, user_id, **scope["target"]):
                raise listing_operations.ListingNotFound
            scope.update(user_id=user_id, conversation_id=conversation_id, windows=windows, allow_listing_proposal=True)
            if not recheck and (original := _original_publication_run(conn, user_id, conversation_id, publication_id,
                                                                     windows)):
                authority.require_read(conn, original_request, {**scope, "run_id": original})
                return original, False
            if operation:
                if governed:
                    authority.require_read(conn, original_request, scope)
                replay = inspection_rechecks.replay(conn, user_id, conversation_id, original_request, operation)
                if replay:
                    return replay, False
            if governed:
                binding = authority.bind_interactive(conn, original_request, scope, "propose")
        if operation:
            # Resolve the original and cheap refusal conditions under the same write lock.
            # A keyed replay has already returned, without requiring a live worker.
            original = _original_publication_run(conn, user_id, conversation_id, publication_id, windows)
            key = _scope_key(scope["source"], scope["target"], windows, True)
            task = inspection_tasks.active(conn, user_id, conversation_id, key)
            previous = inspection_rechecks.predecessor(
                conn, user_id, conversation_id, original_request, original, publication_id, key, task)
            _require_publication_slot(conn, group, scope, task, True, None, binding, health.PUBLICATION)
            chat_groups._require_capacity(conn, user_id)
        record = reader(conn, user_id, publication_id)
        if (operation or binding is not None) and record is not None and (record["target"], record["source"]) != (
                scope["target"], scope["source"]):
            raise listing_operations.ListingNotFound
        options = {"binding": binding} if binding is not None else {}
        if operation:
            options.update(operation=operation, request=original_request, predecessor=previous)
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
        AND b.idempotency_key NOT LIKE '复查:%'
        AND NOT EXISTS (SELECT 1 FROM chat_group_run_requests q WHERE q.run_id=b.run_id
                        AND q.action='inspection_recheck')
        AND json_extract(b.request_json,'$.subscription_id') IS NULL
        AND coalesce(json_extract(b.request_json,'$.allow_listing_proposal'),1)=1 LIMIT 2""",
                        (user_id, conversation_id, publication_id, json.dumps(windows, separators=(",", ":")))).fetchall()
    if len(rows) > 1:
        raise chat_groups.GroupConflict("inspection_replay_ambiguous")
    return rows[0]["run_id"] if rows else None


def _require_publication_slot(conn, group, scope, task, proposals, subscription_id, binding, task_type):
    if group["archived"] or chat_groups._running(conn, group["conversation_id"]):
        raise chat_groups.GroupConflict("工作群已归档或已有一轮正在运行")
    if proposals and inspection_intents.blocked(conn, effect_scope(scope)):
        raise chat_groups.GroupConflict("inspection_outcome_unknown")
    inspection_rechecks.require_source(conn, task, subscription_id, binding)
    health.require(conn, task_type)


def _publication_message(target):
    return f"检查已发布的商品数据 · {target['shop_id']} / {target['marketplace_id']} / {target['sku']}"


def _accept_publication(conn, group, publication_id, windows, recheck, model, record, trace_id, request_id,
                        *, expected_report=None, allow_listing_proposal=True, subscription_id=None, binding=None,
                        operation=None, request=None, predecessor=None, admission=None):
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
    if operation and (not predecessor or record.get("is_current") is False):
        raise chat_groups.GroupConflict("listing_publication_superseded")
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
            # Only a strict reduction advances a partial gap. Reports are not cumulative:
            # replacing a covered day with another must not synthesize a complete window.
            missing = dependency["missing_dates"]
            if not isinstance(missing, list) or not all(isinstance(day, str) for day in missing):
                raise listing_operations.ListingInvalid("invalid_report_dependency")
            if missing and not set(missing_report_dates(report)) < set(missing):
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
    key = (inspection_rechecks.internal_key(user_id, conversation_id, operation.key) if operation else
           "发布:" + listing_operations._digest(identity))
    existing = None
    while not operation and (existing := conn.execute("""SELECT b.run_id, r.status, b.spec FROM background_inspections b
                JOIN chat_group_runs r USING (run_id) WHERE b.user_id=? AND b.idempotency_key=?""",
                                   (user_id, key)).fetchone()):
        previous = json.loads(existing["spec"])
        same_binding = (previous.get("subscription_id") == subscription_id
                        and (binding is None or authority.load(conn, existing["run_id"]) == binding))
        if not recheck or (existing["status"] in ("completed", "running") and same_binding):
            break
        key = "发布:" + listing_operations._digest([key, existing["run_id"]])
    if existing:
        # Normal HTTP replay is recognized by the original key above. A mutable
        # input digest must not make a different publication an HTTP replay.
        if not recheck:
            raise chat_groups.GroupConflict("inspection_replay_ambiguous")
        return existing["run_id"], False
    task_type = health.REPORT if expected_report is not None else health.PUBLICATION
    _require_publication_slot(conn, group, publication, task, allow_listing_proposal, subscription_id, binding, task_type)
    target = publication["target"]
    message = _publication_message(target)
    options = {"binding": binding} if binding is not None else {}
    if admission is not None:
        options["admission"] = admission
    run_id = _insert(conn, user_id, conversation_id, key, message, _json(spec), spec, now, trace_id, request_id, **options)
    task_id, number = inspection_tasks.enqueue(conn, user_id, conversation_id, scope_key, run_id, task)
    emit(conn, run_id, "task_ready", task_id=task_id, round=number)
    if admission is not None:
        admission.update(task_id=task_id, number=number)
    if operation:
        conn.execute("UPDATE background_inspections SET predecessor_run_id=? WHERE run_id=?", (predecessor, run_id))
        operation.record(conn, chat_groups.GroupRun(user_id, conversation_id, run_id, trace_id, 0))
        if binding is not None:
            scope = authority.scope_for(user_id, conversation_id, spec)
            if authority.bind_interactive(conn, request, scope, "propose") != binding:
                raise authority.AuthorityDenied("authority_changed")
    elif allow_listing_proposal:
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
def _history_view(*, event_page=False):
    if not event_page:
        with _read() as conn:
            if not authority.required(conn):
                yield conn
                return
    # Order the page with revocations. Do not retain a transaction while streaming or sleeping.
    try:
        with authority.transaction() as conn:
            conn.execute("PRAGMA query_only=ON")
            yield conn
    except (OSError, sqlite3.Error):
        if not event_page:
            raise
        raise authority.AuthorityUnknown("inspection_authority_unavailable") from None


_EXECUTION_FIELDS = {"epoch_ns", "generation", "executor_id", "trace_id"}
_STEP_FIELDS = _EXECUTION_FIELDS | {"step", "tool", "runtime_call_id"}
_EVENT_FIELDS = {
    "accepted": {"trace_id", "request_id", "acquired_ns"},
    "task_ready": {"task_id", "round"},
    "claimed": _EXECUTION_FIELDS,
    "step_started": _STEP_FIELDS,
    "step_completed": _STEP_FIELDS | {"artifact_id"},
    "reused": _EXECUTION_FIELDS | {"step", "artifact_id"},
    "invalidated": _EXECUTION_FIELDS | {"items"},
    TERMINAL: _EXECUTION_FIELDS | {"status", "answer_id", "released_ns"},
}


def _progress_origins(conn, run_id):
    """A cursor can separate the start of a tool call from its completion."""
    checkpoints = {step: (artifact, generation, call) for step, artifact, generation, call in conn.execute("""
        SELECT c.step,c.artifact_id,a.generation,json_extract(a.result,'$.tool_call_id')
        FROM background_inspection_checkpoints c JOIN background_inspection_artifacts a USING(run_id,artifact_id)
        WHERE c.run_id=? AND json_valid(a.result)""", (run_id,))}
    starts = {}
    owner = None
    for seq, kind, payload in conn.execute("""SELECT seq,kind,payload FROM background_inspection_events
            WHERE run_id=? AND kind IN ('claimed','step_started') ORDER BY seq""", (run_id,)):
        try:
            record = json.loads(payload)
        except (TypeError, ValueError, RecursionError):
            raise chat_groups.GroupNotFound from None
        if not isinstance(record, dict):
            raise chat_groups.GroupNotFound
        producer = (record.get("generation"), record.get("executor_id"), record.get("trace_id"))
        if kind == "claimed":
            owner = producer
        elif "tool" in record or "runtime_call_id" in record:
            call = record.get("runtime_call_id")
            if (owner != producer or not isinstance(call, str) or not call or call in starts
                    or not isinstance(record.get("tool"), str) or not record["tool"]):
                raise chat_groups.GroupNotFound
            starts[call] = (seq, producer, record.get("step"), record["tool"])
    return checkpoints, starts


def _progress_events(conn, run_id, after, spec, row, task, *, limit=-1):
    """Project the original progress fields. Only the event row owns its kind and cursor."""
    result = []
    skus = {item["sku"] for item in spec.get("candidates", ())}
    if "publication" in spec:
        skus.add(spec["publication"]["target"]["sku"])
    artifacts = None
    for event in conn.execute("""SELECT seq, kind, payload FROM background_inspection_events
            WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?""", (run_id, after, limit)):
        kind = event["kind"]
        try:
            raw = json.loads(event["payload"])
        except (ValueError, TypeError, RecursionError):
            raise chat_groups.GroupNotFound from None
        if kind not in _EVENT_FIELDS or not isinstance(raw, dict) or raw.get("run_id", run_id) != run_id:
            raise chat_groups.GroupNotFound
        fields = {k: v for k, v in raw.items() if k in _EVENT_FIELDS[kind]}
        if any(isinstance(v, (dict, list)) for k, v in fields.items() if k != "items"):
            raise chat_groups.GroupNotFound
        if kind == "task_ready" and (not task or fields.get("task_id") != task["task_id"]
                                     or fields.get("round") != task["round"]):
            raise chat_groups.GroupNotFound
        if kind == TERMINAL and (not row["finalized"] or fields.get("answer_id") != row["answer_id"]
                                 or fields.get("status") != row["status"]):
            raise chat_groups.GroupNotFound
        if kind in ("step_started", "step_completed", "reused"):
            step = fields.get("step")
            if not isinstance(step, str):
                raise chat_groups.GroupNotFound
            if "publication" in spec:
                allowed = step in ("publication_inputs", "publication_draft")
            else:
                sku, _, tool = step.rpartition("/")
                allowed = step == "review" or (sku in skus and tool and fields.get("tool", tool) == tool)
            if not allowed:
                raise chat_groups.GroupNotFound
            if artifacts is None:
                artifacts, starts = _progress_origins(conn, run_id)
            generation = fields.get("generation")
            call = fields.get("runtime_call_id")
            if "tool" in fields or "runtime_call_id" in fields:
                producer = (generation, fields.get("executor_id"), fields.get("trace_id"))
                origin = starts.get(call)
                if (not origin or origin[1:] != (producer, step, fields.get("tool"))
                        or (kind == "step_completed" and origin[0] >= event["seq"])):
                    raise chat_groups.GroupNotFound
            checkpoint = artifacts.get(step)
            if kind != "step_started" and (not checkpoint or fields.get("artifact_id") != checkpoint[0]):
                raise chat_groups.GroupNotFound
            if kind == "step_completed" and checkpoint[1:] != (generation, call):
                raise chat_groups.GroupNotFound
            if kind == "step_started" and checkpoint and checkpoint[1] == generation and call != checkpoint[2]:
                raise chat_groups.GroupNotFound
        if kind == "invalidated":
            items = fields.get("items")
            if not isinstance(items, list):
                raise chat_groups.GroupNotFound
            fields["items"] = []
            for item in items:
                if not isinstance(item, dict) or ("sku" in item and (
                        not isinstance(item["sku"], str) or item["sku"] not in skus)):
                    raise chat_groups.GroupNotFound
                fields["items"].append({k: v for k, v in item.items()
                                        if k in {"sku", "source", "expected_version", "current_version"}
                                        and not isinstance(v, (dict, list))})
        result.append({"seq": event["seq"], "kind": kind, **fields})
    return result


def _lineage(condition):
    if not condition:
        raise chat_groups.GroupNotFound


def _unique(conn, sql, *params):
    rows = conn.execute(sql, params).fetchmany(2)
    _lineage(len(rows) == 1)
    return dict(rows[0])


def _round_anchor(conn, task, run_id, *, first):
    """Use immutable launch evidence. Subsequent rounds and current authorization may legitimately change."""
    chain = inspection_tasks.ordered_rounds(conn, task)
    _lineage(run_id == (chain[0] if first else chain[-1]))
    owner, group = task["user_id"], task["conversation_id"]
    row = _unique(conn, """SELECT b.user_id,b.idempotency_key,b.request_json,b.spec,b.predecessor_run_id,
        g.conversation_id,g.trace_id,s.acquired_ns,e.id,e.content,e.created_at,e.priority,e.details
        FROM background_inspections b JOIN chat_group_runs g USING(run_id)
        JOIN chat_group_run_slots s ON s.run_id=b.run_id AND s.user_id=b.user_id
        JOIN chat_group_entries e ON e.run_id=b.run_id AND e.kind='user' WHERE b.run_id=?""", run_id)
    spec = json.loads(row["spec"])
    pub = spec["publication"]
    scope = authority.scope_for(owner, group, spec)
    _lineage((row["user_id"], row["conversation_id"]) == (owner, group)
             and row["predecessor_run_id"] is None and row["request_json"] == row["spec"]
             and row["priority"] == 1 and row["details"] is None
             and row["content"] == _publication_message(pub["target"])
             and scope.get("subscription_id") and scope["allow_listing_proposal"]
             and _publication_scope(pub, spec["windows"], True) == task["scope_key"])
    events = "SELECT seq,payload FROM background_inspection_events WHERE run_id=? AND kind=?"
    ready = _unique(conn, events, run_id, "task_ready")
    accepted = _unique(conn, events, run_id, "accepted")
    _lineage((accepted["seq"], ready["seq"]) == (1, 2)
             and ready["payload"] == _json({"task_id": task["task_id"], "round": 1 if first else len(chain)})
             and accepted["payload"] == _json({"acquired_ns": row["acquired_ns"], "request_id": None,
                                               "trace_id": row["trace_id"]}))
    grant = _unique(conn, """SELECT * FROM background_inspection_authorization_bindings
        WHERE run_id=? AND authorization_kind='subscription'""", run_id)
    delivery = _unique(conn, """SELECT * FROM inspection_subscription_deliveries
        WHERE run_id=? AND outcome='accepted'""", run_id)
    notice = _unique(conn, """SELECT * FROM background_inspection_publications WHERE user_id=?
        AND conversation_id=? AND publication_id=? AND windows=?""", owner, group, pub["publication_id"],
                     _json(spec["windows"]))
    # Check both durable publication rows under current read rights. A later revision is allowed.
    from backend.database import order_sales

    publication = order_sales.read_publication(conn, owner, pub["publication_id"])
    _lineage(publication and publication_visible(conn, owner, pub)
             and pub == {**{k: publication[k] for k in ("publication_id", "target", "batch_id", "sequence",
                                                         "published_at", "published_by_user_id")},
                         "snapshot": listing_operations._order_snapshot(publication)})
    source = _unique(conn, "SELECT * FROM order_sales_publications WHERE publication_id=?", pub["publication_id"])
    # A report may have generated the draft on round two. The original order mapping still points at round one.
    _lineage(notice["run_id"] in chain and delivery["subscription_id"] == scope["subscription_id"]
             and delivery["trace_id"] == row["trace_id"]
             and delivery["outcome"] == "accepted" and delivery["publication_id"] == pub["publication_id"])
    original = _unique(conn, """SELECT d.* FROM inspection_subscription_deliveries d
        JOIN chat_group_runs g ON g.run_id=d.run_id AND g.trace_id=d.trace_id
        JOIN background_inspections b ON b.run_id=g.run_id
        WHERE d.run_id=? AND d.kind='order' AND d.outcome='accepted' AND d.publication_id=?
          AND g.conversation_id=? AND b.user_id=?""", notice["run_id"], pub["publication_id"], group, owner)
    _lineage((original["subscription_id"], original["position"], original["event_id"])
             == (scope["subscription_id"], pub["sequence"], pub["publication_id"])
             and chain.index(notice["run_id"]) <= chain.index(run_id))
    if first or delivery["kind"] == "order":
        _lineage(notice["run_id"] == run_id and delivery["kind"] == "order"
                 and delivery["position"] == pub["sequence"] and delivery["event_id"] == pub["publication_id"])
    else:
        report = json.loads(task["dependency"])["report"]
        _lineage(delivery["kind"] == "report" and delivery["event_id"] == report["import_id"]
                 and delivery["position"] == report["version"])
    anchor = [row, ready, accepted, grant, delivery, original, notice, source, chain[:1] if first else chain]
    return scope, spec, anchor


def _retired_source(conn, task, action_id):
    run_id = task["current_run_id"]
    scope, spec, anchor = _round_anchor(conn, task, run_id, first=False)
    answer = _unique(conn, """SELECT b.generation,b.executor_id,b.answer_id,b.reason_code,b.business_status,
        e.content,e.details,e.created_at,s.released_ns,p.action_id,p.snapshot,p.shop_id,p.marketplace_id,p.sku
        FROM background_inspections b JOIN chat_group_runs g USING(run_id)
        JOIN chat_group_entries e ON e.id=b.answer_id AND e.run_id=b.run_id AND e.kind='assistant'
        JOIN chat_group_run_slots s ON s.run_id=b.run_id
        JOIN listing_change_proposals p ON p.run_id=b.run_id AND p.conversation_id=g.conversation_id AND p.entry_id=e.id
        WHERE b.run_id=? AND g.status='completed' AND b.finalized=1 AND s.released_ns IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM listing_change_receipts r WHERE r.action_id=p.action_id)""", run_id)
    finished = _unique(conn, """SELECT payload FROM background_inspection_events
        WHERE run_id=? AND kind='finished'""", run_id)
    final = json.loads(finished["payload"])
    evidence = json.loads(answer["details"])
    dep = inspection_tasks.public_dependency(task["dependency"])
    _lineage(answer["generation"] > 0 and answer["executor_id"] and final["status"] == "completed"
             and all(answer[k] == final[k] for k in ("generation", "executor_id", "answer_id", "released_ns"))
             and answer["reason_code"] == "proposal_saved" and answer["business_status"] == "pending_approval"
             and answer["action_id"] == action_id and evidence["run_id"] == run_id
             and evidence["proposal"] == json.loads(answer["snapshot"])
             and evidence["proposal"]["target"] == scope["target"]
             and all(answer[k] == scope["target"][k] for k in listing_operations._TARGET_KEYS)
             and evidence["publication"] == {**spec["publication"], "input_sha256": spec["input_digest"],
                                               "read_by_user_id": scope["user_id"]}
             and dep == _publication_dependency(spec, evidence["publication_report"], evidence["listing"]["version"],
                                                evidence["active_document_version"]))
    return scope, spec, [anchor, answer, finished, dep]


def _handoff_digest(conn, task, action_id, successor):
    old_scope, old_spec, old_anchor = _retired_source(conn, task, action_id)
    new_task = inspection_tasks.for_run(conn, successor)
    _lineage(new_task and new_task["task_id"] != task["task_id"])
    scope, spec, anchor = _round_anchor(conn, new_task, successor, first=True)
    old, new = authority.load(conn, task["current_run_id"]), authority.load(conn, successor)
    _lineage(scope == old_scope and old.reference == new.reference and 0 < old.generation < new.generation
             and old_spec["publication"]["sequence"] < spec["publication"]["sequence"])
    return hashlib.sha256(_json([old_anchor, anchor]).encode()).hexdigest()


def retired_action(conn, task):
    """An expired action needs a verifiable, two-sided link. No fallback to a live proposal on damage."""
    if not task:
        return None
    try:
        link = inspection_tasks.handoff(task)
        if not link:
            if task["outcome"] == "superseded":
                # Existing technical supersession is distinct from an expired, previously completed proposal.
                head = _unique(conn, "SELECT status FROM chat_group_runs WHERE run_id=?", task["current_run_id"])
                _lineage(head["status"] != "completed")
            return None
        _lineage(link["digest"] == _handoff_digest(conn, task, link["action"], link["successor"]))
        return link["action"]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise chat_groups.GroupNotFound from None


def _verified_action(conn, row, task, spec, evidence):
    retired = retired_action(conn, task)
    run_id, group = row["run_id"], row["conversation_id"]
    action = conn.execute("""SELECT p.*, r.receipt_id, r.committed_version, r.committed_bullets
        FROM listing_change_proposals p LEFT JOIN listing_change_receipts r USING(action_id)
        WHERE p.run_id=?""", (run_id,)).fetchone()
    current = task and task["current_run_id"] == run_id
    if not action:
        if evidence.get("proposal") or (current and (task["action_id"] or task["receipt_id"])):
            raise chat_groups.GroupNotFound
        return None
    proposal = evidence.get("proposal")
    target = spec.get("publication", {}).get("target")
    if (not proposal or not task or not target or action["conversation_id"] != group
            or action["entry_id"] != row["answer_id"] or evidence.get("run_id") != run_id
            or proposal.get("target") != target or listing_operations._key(target) != tuple(
                action[k] for k in listing_operations._TARGET_KEYS)
            or json.loads(action["snapshot"]) != proposal):
        raise chat_groups.GroupNotFound
    if not current:
        if action["receipt_id"]:
            raise chat_groups.GroupNotFound
        return "superseded"
    if retired is not None:
        _lineage(action["action_id"] == retired and not action["receipt_id"])
        return "superseded"
    if action["action_id"] != task["action_id"] or action["receipt_id"] != task["receipt_id"]:
        raise chat_groups.GroupNotFound
    if action["receipt_id"]:
        if (task["state"] != "completed" or task["outcome"] != "approved"
                or action["committed_version"] != proposal["original_version"] + 1
                or json.loads(action["committed_bullets"]) != proposal["after_bullets"]):
            raise chat_groups.GroupNotFound
        return "approved"
    if task["state"] != "pending_approval":
        raise chat_groups.GroupNotFound
    return "proposal_saved"


def _business_view(conn, owner, group, run_id, request):
    def may_recheck(spec):
        # Eligibility is advisory. New admission must acquire the write lock again.
        if spec.get("subscription_id") or not spec.get("allow_listing_proposal", True):
            return False
        publication = spec["publication"]
        if (chat_groups._group(conn, owner, group)["archived"] or chat_groups._running(conn, group)
                or inspection_intents.blocked(conn, effect_scope(publication))
                or conn.execute("SELECT 1 FROM background_inspections WHERE predecessor_run_id=?",
                                (run_id,)).fetchone()):
            return False
        latest = listing_operations._current_order_sales(conn, publication["target"])
        if not latest or latest["snapshot_id"] != publication["snapshot"]["snapshot_id"]:
            return False
        try:
            publication_id, windows = publication["publication_id"], spec["windows"]
            scope = _publication_scope(publication, windows, True)
            original = _original_publication_run(conn, owner, group, publication_id, windows)
            active = inspection_tasks.active(conn, owner, group, scope)
            if run_id != inspection_rechecks.predecessor(conn, owner, group, request, original,
                                                         publication_id, scope, active):
                return False
            if authority.required(conn):
                authority.bind_interactive(conn, request, authority.scope_for(owner, group, spec), "propose")
            health.require(conn, health.PUBLICATION)
            chat_groups._require_capacity(conn, owner)
        except (authority.AuthorityDenied, authority.AuthorityUnknown, chat_groups.GroupConflict,
                chat_groups.GroupNotFound, chat_groups.GroupCapacityExceeded, health.WorkerUnavailable):
            return False
        return True

    return inspection_outcomes.project(conn, owner, group, run_id, _verified_action, may_recheck)


def read(user_id, conversation_id, run_id, after=0, *, include_answer=False, current_request=None):
    with _history_view(event_page=not include_answer) as conn:
        result, _ = _inspection_view(conn, user_id, conversation_id, run_id, after, include_answer, current_request)
        return result


def _inspection_view(conn, user_id, conversation_id, run_id, after, include_answer, current_request, *, delivery=False):
    deadline = None
    row = conn.execute("""SELECT r.status, b.finalized, b.answer_id, b.spec FROM background_inspections b
         JOIN chat_group_runs r USING (run_id) JOIN chat_groups g USING (conversation_id)
         WHERE b.run_id=? AND g.conversation_id=? AND b.user_id=? AND g.user_id=?
         AND EXISTS (SELECT 1 FROM users WHERE id=?)
         AND (b.answer_id IS NULL OR EXISTS (
             SELECT 1 FROM chat_group_entries e WHERE e.id=b.answer_id AND e.run_id=b.run_id))""",
                       (run_id, conversation_id, user_id, user_id, user_id)).fetchone()
    if row is None:
        raise chat_groups.GroupNotFound
    spec = json.loads(row["spec"])
    if current_request is not None and current_request.user_id != user_id:
        raise chat_groups.GroupNotFound
    governed = authority.required(conn)
    if governed:
        scope = authority.scope_for(user_id, conversation_id, spec, run_id=run_id)
        deadline = authority.require_read(conn, current_request, scope)
    if delivery or (not governed and not include_answer and current_request is not None):
        # Old, unbound volumes still authenticate the original viewer on each poll.
        from backend.auth.auth import Auth
        session = Auth().validate_token(current_request.token, connection=conn)
        if session is None or session["user_id"] != user_id:
            raise authority.AuthorityDenied("session_invalid")
        if delivery:
            if type(session.get("exp")) is not int:
                raise authority.AuthorityUnknown("invalid_session_deadline")
            expiry = session["exp"] * 1_000_000
            deadline = expiry if deadline is None else min(expiry, deadline)
    if not governed and not include_answer and current_request is not None:
        if any(listing_operations.scope_error(conn, user_id, c["shop_id"], c["marketplace_id"], c["sku"])
               for c in spec.get("candidates", ())):
            raise chat_groups.GroupNotFound
    result = {"run_id": run_id, "status": row["status"], "finalized": bool(row["finalized"])}
    task = None
    if publication := spec.get("publication"):
        if not publication_visible(conn, user_id, publication):
            raise chat_groups.GroupNotFound
        result["publication"] = publication
        result["windows"] = spec["windows"]
        result["input_sha256"] = spec["input_digest"]
        task = conn.execute("""SELECT r.task_id, r.round, t.user_id, t.conversation_id
            FROM inspection_task_rounds r JOIN inspection_tasks t USING(task_id)
            WHERE r.run_id=?""", (run_id,)).fetchone()
        if task is not None:
            if task["user_id"] != user_id or task["conversation_id"] != conversation_id:
                raise chat_groups.GroupNotFound
            result["task_id"] = task["task_id"]
            if not include_answer and not delivery:
                retired_action(conn, inspection_tasks.for_run(conn, run_id))
        elif not delivery and conn.execute("""SELECT 1 FROM background_inspection_events
                WHERE run_id=? AND kind='task_ready'""", (run_id,)).fetchone():
            raise chat_groups.GroupNotFound
    if include_answer and row["answer_id"] is not None:
        answer = conn.execute("SELECT id, content, details FROM chat_group_entries WHERE id=? AND run_id=?",
                              (row["answer_id"], run_id)).fetchone()
        if answer is None:
            raise chat_groups.GroupNotFound
        details = json.loads(answer["details"] or "{}")
        if not chat_groups._listing_visible(conn, user_id, details):
            raise chat_groups.GroupNotFound
        result["answer"] = {"entry_id": f"entry:{answer['id']}", "content": answer["content"]}
    result["events"] = _progress_events(conn, run_id, after, spec, row, task, limit=1 if delivery else -1)
    if include_answer and not delivery:
        result.update(_business_view(conn, user_id, conversation_id, run_id, current_request))
    return result, deadline


@contextmanager
def delivery_window(viewer, conversation_id, run_id, after):
    """Order one synchronous handoff with revocation. Never wait for I/O readiness here."""
    with closing(database.get_db(must_exist=True, timeout=0)) as conn:
        authority.enable_foreign_keys(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("PRAGMA query_only=ON")
            if not conn.execute("PRAGMA query_only").fetchone()[0]:
                raise sqlite3.OperationalError("inspection delivery requires query_only")
            view, deadline = _inspection_view(conn, viewer.user_id, conversation_id, run_id, after,
                                              False, viewer, delivery=True)
            if not view["events"] or not conn.in_transaction:
                raise chat_groups.GroupNotFound
            yield view["events"][0], deadline
        finally:
            conn.rollback()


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
        # A changed current pointer must never project a different task, even when it still exists.
        linked = inspection_tasks.for_run(conn, run_id)
        _lineage(linked and linked["task_id"] == task_id)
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
        result.update(_business_view(conn, user_id, conversation_id, run_id, current_request))
        result.update(target=target, windows=windows, outcome=body["outcome"],
                      dependency=inspection_tasks.public_dependency(body["dependency"]))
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


def finish_authority_denied(job, cause=None):
    """Only the existing execution owner may finalize without protected output."""
    with _write_execution(job, "authority_cleanup", cleanup=True) as (conn, current, _):
        if not authority.required(conn):
            raise StaleExecution("authority_cleanup_outside_contract")
        reason = "authorization_unconfirmed" if cause in ("review_clock_unproven", "review_closed") else None
        return _finish_cleanup(conn, job, current, "publication" in job["spec"], reason)


def finish_invalid_checkpoint(job):
    """A damaged checkpoint blocks execution, not the original lock holder's cleanup."""
    with _write_execution(job, "checkpoint_cleanup", cleanup=True) as (conn, current, _):
        return _finish_cleanup(conn, job, current, "publication" in job["spec"])


def _finish_cleanup(conn, job, current, publication, reason=None):
    run = chat_groups.GroupRun(job["user_id"], job["conversation_id"], job["run_id"], job["trace_id"], 0)
    status = "stopped" if current == "running" else current
    if current == "running":
        run._finish(conn, status)
    return _finalize(conn, job, status, publication, reason=reason)


class StaleExecution(RuntimeError):
    pass


class Terminated(RuntimeError):
    pass


class AwaitingPublicationAccess(RuntimeError):
    pass


class Invalidated(RuntimeError):
    def __init__(self, items):
        self.items = items


class InvalidCheckpoint(Invalidated):
    """Unproven execution inputs. Never publish a business invalidation or a private answer."""

    def __init__(self):
        super().__init__(())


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
                    # A statement constraint inside an authorized finish is reversible at this savepoint.
                    # Keep the resolved review only if the rollback and its outer commit both succeed.
                    constrained = (operation == "finish" and isinstance(error, sqlite3.IntegrityError)
                                   and (getattr(error, "sqlite_errorcode", 0) & 0xff) == sqlite3.SQLITE_CONSTRAINT)
                    if not conn.in_transaction or (isinstance(error, (OSError, sqlite3.Error)) and not constrained):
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
        _recheck_reused(conn, job)
        if permission is not None:
            authority.enforce(permission)
        return callback(conn, inputs)


def _publication_action(job, step=None):
    spec = job["spec"]
    return ("propose" if "publication" in spec and spec.get("allow_listing_proposal", True)
            and step in (None, "publication_draft") else "inspect")


def _verify_original_request(conn, job):
    """Admission stores the original group message or the full publication spec."""
    run_id = job["run_id"]
    row = conn.execute("SELECT request_json, idempotency_key FROM background_inspections WHERE run_id=?",
                       (run_id,)).fetchone()
    if row is None or (row["request_json"], row["idempotency_key"]) != (job["request_json"], job["idempotency_key"]):
        raise InvalidCheckpoint
    spec = job["spec"]
    if "publication" in spec:
        task = inspection_tasks.for_run(conn, run_id)
        if (task is None or task["current_run_id"] != run_id or task["user_id"] != job["user_id"]
                or task["conversation_id"] != job["conversation_id"] or row["request_json"] != _json(spec)):
            raise InvalidCheckpoint
    else:
        entries = conn.execute("SELECT content FROM chat_group_entries WHERE run_id=? AND kind='user' LIMIT 2",
                               (run_id,)).fetchall()
        if len(entries) != 1 or row["request_json"] != _json({
                "conversation_id": job["conversation_id"], "message": entries[0]["content"]}):
            raise InvalidCheckpoint


def _checkpoint_origins(conn, job, *, requested_step=None):
    """Join committed step receipts to their actual claim in event order, without loading results."""
    run_id = job["run_id"]
    pointers = {row["step"]: (row["artifact_id"], row["generation"]) for row in conn.execute(
        """SELECT c.step,c.artifact_id,a.generation FROM background_inspection_checkpoints c
           LEFT JOIN background_inspection_artifacts a ON a.run_id=c.run_id AND a.artifact_id=c.artifact_id
           WHERE c.run_id=?""", (run_id,))}
    # Earlier outputs of this live first claim do not make its next fresh step a replay.
    # Always check their integrity; require original request proof for takeover or reuse.
    if job["generation"] > 1 or requested_step in pointers or job.get("_reused"):
        _verify_original_request(conn, job)
    completed = {}
    owner = None
    started = None
    call_ids = set()
    for kind, payload in conn.execute("""SELECT kind,payload FROM background_inspection_events
            WHERE run_id=? AND kind IN ('claimed','step_started','step_completed') ORDER BY seq""", (run_id,)):
        try:
            event = json.loads(payload)
        except (ValueError, TypeError, RecursionError):
            raise InvalidCheckpoint from None
        if not isinstance(event, dict):
            raise InvalidCheckpoint
        generation = event.get("generation")
        if type(generation) is not int or not 0 < generation <= job["generation"]:
            raise InvalidCheckpoint
        producer = (generation, event.get("executor_id"), event.get("trace_id"))
        if kind == "claimed":
            if (owner and generation <= owner[0]) or not all(isinstance(v, str) and v for v in producer[1:]):
                raise InvalidCheckpoint
            owner = producer
            started = None  # an abandoned call is not evidence for the next claim
            continue
        step, tool, call_id = event.get("step"), event.get("tool"), event.get("runtime_call_id")
        if owner != producer or not isinstance(step, str) or not step or step in completed:
            raise InvalidCheckpoint
        if tool is not None or call_id is not None:
            if not all(isinstance(v, str) and v for v in (tool, call_id)):
                raise InvalidCheckpoint
        if kind == "step_started":
            if call_id is not None:
                if call_id in call_ids:
                    raise InvalidCheckpoint
                call_ids.add(call_id)
            started = (step, tool, call_id)
            continue
        # The worker executes one step at a time. A direct storage checkpoint
        # without a tool call has no start event; it cannot attest a tool read.
        if (started is not None or call_id is not None) and started != (step, tool, call_id):
            raise InvalidCheckpoint
        started = None
        artifact_id = event.get("artifact_id")
        if pointers.get(step) != (artifact_id, generation):
            raise InvalidCheckpoint
        completed[step] = (artifact_id, producer, tool, call_id)
    if owner != (job["generation"], job["executor_id"], job["trace_id"]) or completed.keys() != pointers.keys():
        raise InvalidCheckpoint
    if any(completed.get(step) != origin for step, origin in job.get("_reused", {}).items()):
        raise InvalidCheckpoint
    return completed


def _input_digest(conn, job, step, tool):
    try:
        return inspection_sources.expected_digest(conn, job, step, tool)
    except (inspection_sources.Unavailable, KeyError, TypeError, ValueError, RecursionError):
        raise InvalidCheckpoint from None


def _saved_body(conn, job, artifact_id, generation):
    row = conn.execute("""SELECT result FROM background_inspection_artifacts
        WHERE run_id=? AND artifact_id=? AND generation=?""",
                       (job["run_id"], artifact_id, generation)).fetchone()
    if row is None or not isinstance(row["result"], str):
        raise InvalidCheckpoint
    return row["result"]


def _proof(artifact_id, generation, expected, body):
    return artifact_id, generation, expected, hashlib.sha256(body.encode()).hexdigest()


def _recheck_reused(conn, job, origins=None):
    # Recheck inputs selected in this execution as well as those recovered after a crash.
    selected = job.get("_selected_inputs", {})
    if not (selected or job.get("_reused")):
        return
    if origins is None:
        origins = _checkpoint_origins(conn, job)
    for step, proof in selected.items():
        if step not in origins:
            raise InvalidCheckpoint
        artifact_id, producer, tool, _ = origins[step]
        expected = _input_digest(conn, job, step, tool)
        if (artifact_id, producer[0], expected) != proof[:3]:
            raise InvalidCheckpoint
        body = _saved_body(conn, job, artifact_id, producer[0])
        if _proof(artifact_id, producer[0], expected, body) != proof:
            raise InvalidCheckpoint


def prepare(job, step, *, tool=None, runtime_call_id=None):
    with _write_execution(job, "prepare", guard=True, action=_publication_action(job, step)) as (conn, _, permission):
        # A misplaced pointer can target a later step, even before the first claim.
        # Check the whole run before starting any step, not just the requested key.
        resume = job["generation"] > 1 or conn.execute(
            "SELECT 1 FROM background_inspection_checkpoints WHERE run_id=? LIMIT 1",
            (job["run_id"],)).fetchone() is not None
        if permission is not None or "publication" in job["spec"] or resume:
            validate(conn, job, permission=permission)
        origins = _checkpoint_origins(conn, job, requested_step=step) if resume else {}
        _recheck_reused(conn, job, origins)
        origin = origins.get(step)
        if permission is not None:
            authority.enforce(permission)
        if origin is not None:
            artifact_id, producer, original_tool, original_call = origin
            if tool is not None and tool != original_tool:
                raise InvalidCheckpoint
            expected = _input_digest(conn, job, step, original_tool)
            if permission is not None:
                authority.enforce(permission)
            body = _saved_body(conn, job, artifact_id, producer[0])
            try:
                artifact = json.loads(body)
                if expected is not None and listing_operations._digest(artifact["result"]) != expected:
                    raise InvalidCheckpoint
            except (ValueError, TypeError, KeyError, RecursionError):
                raise InvalidCheckpoint from None
            if (not isinstance(artifact, dict) or "result" not in artifact
                    or "tool_call_id" not in artifact or artifact["tool_call_id"] != original_call):
                raise InvalidCheckpoint
            if permission is not None:
                authority.enforce(permission)
            _emit_execution(conn, job, "reused", step=step, artifact_id=artifact_id)
        else:
            metadata = {"tool": tool, "runtime_call_id": runtime_call_id} if tool else {}
            _emit_execution(conn, job, "step_started", step=step, **metadata)
            return None
    job.setdefault("_reused", {})[step] = origin
    if expected is not None:
        job.setdefault("_selected_inputs", {})[step] = _proof(artifact_id, producer[0], expected, body)
    return artifact_id, artifact


def checkpoint(job, step, result, *, tool=None, runtime_call_id=None):
    artifact_id = uuid4().hex
    with _write_execution(job, "checkpoint", guard=True,
                          action=_publication_action(job, step)) as (conn, _, permission):
        if permission is not None or "publication" in job["spec"] or tool is not None:
            validate(conn, job, permission=permission)
        _recheck_reused(conn, job)
        expected = _input_digest(conn, job, step, tool)
        if expected is not None and listing_operations._digest(result) != expected:
            raise InvalidCheckpoint
        if permission is not None:
            authority.enforce(permission)
        body = _json({"result": result, "tool_call_id": runtime_call_id})
        conn.execute("INSERT INTO background_inspection_artifacts VALUES (?, ?, ?, ?)",
                     (artifact_id, job["run_id"], job["generation"], body))
        conn.execute("INSERT INTO background_inspection_checkpoints VALUES (?, ?, ?)",
                     (job["run_id"], step, artifact_id))
        metadata = {"tool": tool, "runtime_call_id": runtime_call_id} if tool else {}
        _emit_execution(conn, job, "step_completed", step=step, artifact_id=artifact_id, **metadata)
    if expected is not None:
        job.setdefault("_selected_inputs", {})[step] = _proof(artifact_id, job["generation"], expected, body)
    return artifact_id


def finish(job, status, content=None, evidence=None, *, invalid=None):
    run = chat_groups.GroupRun(job["user_id"], job["conversation_id"], job["run_id"], job["trace_id"], 0)
    with _write_execution(job, "finish", cleanup=True, guard=True,
                          action=_publication_action(job)) as (conn, current, permission):
        entry_id = action_id = dependency = reason = None
        publication = "publication" in job["spec"]
        if (current == "running" and job["spec"].get("subscription_id") is not None
                and _cleanup_candidate(conn, job["run_id"]) is not None):
            return _finish_cleanup(conn, job, current, publication)
        if current != "running":
            status = current
        else:
            if status == "completed":
                inputs = validate(conn, job, permission=permission)
                _recheck_reused(conn, job)
                from backend.agent import inspection_results
                reason = inspection_results.verify(job, inputs, evidence)
                if (publication and job["spec"].get("allow_listing_proposal", True)
                        and inspection_intents.blocked(conn, effect_scope(job["spec"]["publication"]))):
                    raise InvalidCheckpoint
                if evidence and evidence.get("proposal") and reason != "proposal_saved":
                    raise InvalidCheckpoint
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
        return _finalize(conn, job, status, publication, entry_id, dependency, action_id, reason)


def _finalize(conn, job, status, publication, entry_id=None, dependency=None, action_id=None, reason=None):
    run_id = job["run_id"]
    released_ns = chat_groups.time_ns()
    released = conn.execute("""UPDATE chat_group_run_slots SET released_ns=?
        WHERE run_id=? AND released_ns IS NULL""", (released_ns, run_id)).rowcount
    decision = inspection_outcomes.terminal(status, reason, action_id)
    if released != 1 or not conn.execute("""UPDATE background_inspections
            SET finalized=1,answer_id=?,business_status=?,reason_code=?
            WHERE run_id=? AND generation=? AND finalized=0""",
            (entry_id, decision["business_status"], decision["reason_code"], run_id, job["generation"])).rowcount:
        raise StaleExecution("terminal_state_mismatch")
    conn.execute("DELETE FROM background_inspection_authority_review WHERE run_id=?", (run_id,))
    if publication:
        state = _publication_state(status, dependency, action_id)
        if decision["business_status"] == "needs_review":
            # A repairable report dependency and an inconclusive business decision
            # may coexist. Filling the gap does not imply that the decision passed.
            if state != "waiting_report" or reason != "incomplete_review":
                state = "retryable"
        elif decision["business_status"] == "waiting_report":
            state = "waiting_report"
        inspection_tasks.finish(conn, run_id, state, status, _json(dependency) if dependency else None, action_id)
    _emit_execution(conn, job, TERMINAL, status=status, answer_id=entry_id,
                    released_ns=released_ns if released else None)
    return status, released_ns if released else None
