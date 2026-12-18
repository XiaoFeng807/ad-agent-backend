"""Durable delivery of committed order and report changes to the B executor."""

import json
import logging
import sqlite3
from contextlib import closing
from uuid import uuid4
from zoneinfo import ZoneInfo

from backend.database import background_inspections as inspections, chat_groups, database, inspection_tasks
from backend.database import inspection_authority as authority
from backend.database import inspection_worker_health as health, inspection_intents
from backend.database import listing_operations as listings, order_sales, orders
from backend.observability import add_trace_step, end_trace, start_trace


_SCAN_PAGE = 8
_RETRY_INTERVAL_NS = (1_000_000_000, 2_000_000_000, 4_000_000_000, 8_000_000_000)
_EXPECTED_DEFERRALS = (chat_groups.GroupNotFound, chat_groups.GroupConflict, chat_groups.GroupCapacityExceeded,
                       authority.AuthorityDenied, authority.AuthorityUnknown)
_LOGGER = logging.getLogger(__name__)


def upgrade_sqlite(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS inspection_subscriptions (
        subscription_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
        conversation_id TEXT NOT NULL REFERENCES chat_groups(conversation_id),
        source TEXT NOT NULL, shop_id TEXT NOT NULL, marketplace_id TEXT NOT NULL, sku TEXT NOT NULL,
        windows TEXT NOT NULL, allow_listing_proposal INTEGER NOT NULL CHECK (allow_listing_proposal IN (0, 1)),
        order_after INTEGER NOT NULL DEFAULT 0, report_after INTEGER NOT NULL DEFAULT 0,
        order_basis TEXT,
        UNIQUE (user_id, conversation_id, source, shop_id, marketplace_id, sku, windows)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS inspection_subscription_deliveries (
        subscription_id TEXT NOT NULL REFERENCES inspection_subscriptions(subscription_id),
        kind TEXT NOT NULL CHECK (kind IN ('order', 'report')), position INTEGER NOT NULL, event_id TEXT NOT NULL,
        publication_id TEXT, outcome TEXT NOT NULL, run_id TEXT REFERENCES background_inspections(run_id),
        trace_id TEXT NOT NULL, PRIMARY KEY (subscription_id, kind, position)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS inspection_task_report_cursors (
        task_id TEXT PRIMARY KEY REFERENCES inspection_tasks(task_id), report_after INTEGER NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS inspection_consumer_backoff (
        kind TEXT NOT NULL CHECK (kind IN ('order', 'report', 'manual_report')),
        consumer_id TEXT NOT NULL, position INTEGER NOT NULL, authority TEXT NOT NULL,
        retry_after_ns INTEGER NOT NULL, failures INTEGER NOT NULL CHECK (failures BETWEEN 1 AND 4),
        PRIMARY KEY (kind, consumer_id)
    )""")


def _visible(conn, user_id, source, scope):
    return orders.has_access(conn, user_id, source, scope[0]) and not listings.scope_error(conn, user_id, *scope)


def register(user_id, conversation_id, source, target, windows, allow_listing_proposal):
    scope = listings._key(target)
    if source not in orders.SOURCES:
        raise listings.ListingInvalid("invalid_order_source")
    b_start, b_end, c_start, c_end = map(listings._date, windows)
    if not 0 <= (b_end - b_start).days == (c_end - c_start).days < 90 or b_end >= c_start:
        raise listings.ListingInvalid("invalid_listing_sales_window")
    with chat_groups._write() as conn:
        group = chat_groups._group(conn, user_id, conversation_id)
        if group["archived"]:
            raise chat_groups.GroupConflict("请先恢复归档工作群")
        if not _visible(conn, user_id, source, scope):
            raise listings.ListingNotFound
        if c_end >= chat_groups.alert_review.now().astimezone(ZoneInfo(listings.SALES_TIMEZONE)).date():
            raise listings.ListingInvalid("请提供两个已结束的销量比较窗口")
        scope_key = (user_id, conversation_id, source, *scope, inspections._json(windows))
        conn.execute("""INSERT INTO inspection_subscriptions
            (subscription_id,user_id,conversation_id,source,shop_id,marketplace_id,sku,windows,allow_listing_proposal)
            VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id,conversation_id,source,shop_id,marketplace_id,sku,windows)
            DO NOTHING""", (uuid4().hex, *scope_key, allow_listing_proposal))
        row = conn.execute("""SELECT subscription_id,allow_listing_proposal FROM inspection_subscriptions
            WHERE (user_id,conversation_id,source,shop_id,marketplace_id,sku,windows)=(?,?,?,?,?,?,?)""",
                           scope_key).fetchone()
        if bool(row["allow_listing_proposal"]) != allow_listing_proposal:
            raise chat_groups.GroupConflict("inspection_subscription_actions_conflict")
        return row["subscription_id"]


_ORDER_FEED = """FROM listing_order_sales_snapshots s JOIN order_sales_publications p USING(snapshot_id)
    WHERE (s.shop_id,s.marketplace_id,s.sku,s.source)=(?,?,?,?) AND p.sequence>?"""


def _work(conn, after, through):
    return conn.execute("""SELECT a.rowid,a.subscription_id,a.user_id
        FROM inspection_subscriptions a JOIN chat_groups g USING(conversation_id)
        JOIN order_shop_access o ON (o.source,o.shop_id,o.user_id)=(a.source,a.shop_id,a.user_id)
        JOIN listing_test_shops l ON (l.shop_id,l.marketplace_id,l.user_id)=(a.shop_id,a.marketplace_id,a.user_id)
        JOIN listing_test_products product ON (product.shop_id,product.marketplace_id,product.sku)=
            (a.shop_id,a.marketplace_id,a.sku)
        WHERE a.rowid>? AND a.rowid<=? AND g.user_id=a.user_id AND NOT g.archived AND (
            EXISTS (SELECT 1 FROM listing_order_sales_snapshots s JOIN order_sales_publications p USING(snapshot_id)
                WHERE (s.shop_id,s.marketplace_id,s.sku,s.source)=(a.shop_id,a.marketplace_id,a.sku,a.source)
                AND p.sequence>a.order_after)
            OR EXISTS (SELECT 1 FROM search_term_report_imports r
                WHERE r.conversation_id=a.conversation_id AND r.version>a.report_after))
        ORDER BY a.rowid LIMIT ?""", (after, through, _SCAN_PAGE)).fetchall()


def _order_basis(publication, windows):
    b_start, b_end, c_start, c_end = windows

    def included(day):
        return b_start <= day <= b_end or c_start <= day <= c_end

    evidence = publication["evidence"]
    series = {day: units for day, units in publication["series"].items() if included(day)}
    coverage = sorted(day for day in (evidence["coverage"] or {}).get("days", ()) if included(day))
    unknown = [day for day in evidence["unverified_days"] if included(day)]
    unresolved = [day for day in evidence.get("unresolved_days", ()) if included(day)]
    if not (series or coverage or unknown or unresolved):
        return None
    inputs = sorted(row["input_id"] for row in evidence["inputs"] if included(row["day"]))
    basis = [series, coverage, unknown, inputs, evidence["counted_statuses"],
             evidence["mapping"], evidence["timezone"]]
    if unresolved:
        basis.append({day: evidence.get("unresolved_inputs", {}).get(day, []) for day in unresolved})
    return listings._digest(basis)


def _next_order(conn, subscription, scope):
    return conn.execute("SELECT p.sequence AS position,p.publication_id AS event_id " + _ORDER_FEED
                        + " ORDER BY p.sequence LIMIT 1", (*scope, subscription["source"],
                                                           subscription["order_after"])).fetchone()


def _next_report(conn, subscription):
    return conn.execute("""SELECT version AS position,import_id AS event_id
        FROM search_term_report_imports WHERE conversation_id=? AND version>? ORDER BY version LIMIT 1""",
                        (subscription["conversation_id"], subscription["report_after"])).fetchone()


def _current_publication(conn, scope):
    return conn.execute("""SELECT p.publication_id,s.source FROM listing_order_sales_snapshots s
        LEFT JOIN order_sales_publications p USING(snapshot_id)
        WHERE (s.shop_id,s.marketplace_id,s.sku)=(?,?,?) ORDER BY s.version DESC LIMIT 1""", scope).fetchone()


def _checked_windows(windows):
    if not isinstance(windows, list) or len(windows) != 4 or not all(isinstance(day, str) for day in windows):
        raise listings.ListingInvalid("invalid_listing_sales_window")
    return windows


def _read_manifest(encoded):
    document = json.loads(encoded)
    if not isinstance(document, dict) or (document and not all(
        isinstance(document.get(field), str) for field in ("shop_id", "marketplace", "start_date", "end_date")
    )):
        raise listings.ListingInvalid("invalid_search_term_report_manifest")
    return document


def _deliver(conn, subscription, group, kind, event, scope, model, trace_id, *, binding=None,
             admission=None):
    windows = _checked_windows(json.loads(subscription["windows"]))
    order_basis = subscription["order_basis"]
    publication_id = None
    run_id = None
    manifest = None
    if kind == "report":
        report = conn.execute("SELECT manifest FROM search_term_report_imports WHERE import_id=?",
                              (event["event_id"],)).fetchone()
        manifest = _read_manifest(report["manifest"])
    current = _current_publication(conn, scope)
    if current is not None and current["source"] == subscription["source"]:
        publication_id = current["publication_id"]
    if kind == "order" and publication_id != event["event_id"]:
        outcome = "superseded"
        publication_id = event["event_id"]
    elif manifest and ((manifest["shop_id"], manifest["marketplace"]) != scope[:2]
                       or manifest["end_date"] < windows[-2] or manifest["start_date"] > windows[-1]):
        outcome = "report_unused"
    elif publication_id is None:
        outcome = "no_publication"
    else:
        if conn.execute("""SELECT 1 FROM order_sales_pending
            WHERE (shop_id,marketplace_id,sku)=(?,?,?)""", scope).fetchone():
            return None
        record = order_sales.read_publication(conn, subscription["user_id"], publication_id)
        if record is None:
            return None
        next_basis = _order_basis(record, windows) if kind == "order" else order_basis
        if kind == "order" and next_basis == order_basis:
            outcome = "outside_window"
        else:
            try:
                options = {"binding": binding} if binding is not None else {}
                if admission is not None:
                    options["admission"] = admission
                run_id, created = inspections._accept_publication(
                    conn, group, publication_id, windows, True, model, record, trace_id, None,
                    expected_report=event["event_id"] if kind == "report" else None,
                    allow_listing_proposal=bool(subscription["allow_listing_proposal"]),
                    subscription_id=subscription["subscription_id"], **options)
                outcome = "accepted" if created else "replayed"
            except inspections.PublicationReportUnused as error:
                outcome = str(error)
        order_basis = next_basis
    subscription_id = subscription["subscription_id"]
    conn.execute("""INSERT INTO inspection_subscription_deliveries
        (subscription_id,kind,position,event_id,publication_id,outcome,run_id,trace_id) VALUES (?,?,?,?,?,?,?,?)""",
                 (subscription_id, kind, event["position"], event["event_id"], publication_id, outcome, run_id, trace_id))
    order_after = event["position"] if kind == "order" else subscription["order_after"]
    report_after = event["position"] if kind == "report" else subscription["report_after"]
    conn.execute("""UPDATE inspection_subscriptions SET order_after=?,report_after=?,order_basis=?
        WHERE subscription_id=?""", (order_after, report_after, order_basis, subscription_id))
    return {"subscription_id": subscription_id, "kind": kind, "position": event["position"],
            "event_id": event["event_id"], "publication_id": publication_id, "outcome": outcome,
            "run_id": run_id, "trace_id": trace_id}


def _trace_result(trace_id, outcome, *, evidence=None):
    try:
        if evidence is not None:
            add_trace_step(trace_id, "publication_delivery", outcome, evidence=evidence)
        end_trace(trace_id, outcome)
    except OSError:
        # A trace sink failure cannot change or re-enqueue the business transaction.
        _LOGGER.warning("Could not persist inspection delivery trace")


def _retry_record(conn, key):
    return conn.execute("""SELECT position,authority,retry_after_ns,failures FROM inspection_consumer_backoff
        WHERE (kind,consumer_id)=(?,?)""", key).fetchone()


def _attempt(conn, kind, consumer_id, position, user_id, capability, pending, deliver):
    health.require(conn, capability)
    authority = health.identity(conn)
    if authority is None:
        raise health.WorkerUnavailable
    key = (kind, consumer_id)
    previous = _retry_record(conn, key)

    def same_retry(previous):
        return previous is not None and (previous["position"], previous["authority"]) == (position, authority)

    if same_retry(previous):
        if health.monotonic_ns() < previous["retry_after_ns"]:
            return None
    trace_id = start_trace(user_id=user_id, source="automatic_listing_publication")
    conn.execute("SAVEPOINT inspection_delivery")
    try:
        delivery = deliver(trace_id)
        if delivery is not None and previous is not None:
            conn.execute("DELETE FROM inspection_consumer_backoff WHERE (kind,consumer_id)=(?,?)", key)
        health.require(conn, capability)
    except (sqlite3.IntegrityError, json.JSONDecodeError, listings.ListingInvalid) as error:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK TO inspection_delivery")
                conn.execute("RELEASE inspection_delivery")
            else:
                # A pre-commit SQLite constraint may have rolled the outer transaction back.
                # Recheck its event and retry state after another writer may have advanced it.
                if ((getattr(error, "sqlite_errorcode", 0) or 0) & 0xFF) != sqlite3.SQLITE_CONSTRAINT:
                    raise
                conn.execute("BEGIN IMMEDIATE")
                health.require(conn, capability)
                if health.identity(conn) != authority or not pending():
                    _trace_result(trace_id, "deferred")
                    return None
                previous = _retry_record(conn, key)
                if same_retry(previous) and health.monotonic_ns() < previous["retry_after_ns"]:
                    _trace_result(trace_id, "deferred")
                    return None
            failures = min((previous["failures"] if same_retry(previous) else 0) + 1, len(_RETRY_INTERVAL_NS))
            retry_after = health.monotonic_ns() + _RETRY_INTERVAL_NS[failures - 1]
            conn.execute("""INSERT INTO inspection_consumer_backoff VALUES (?,?,?,?,?,?)
                ON CONFLICT(kind,consumer_id) DO UPDATE SET position=excluded.position,authority=excluded.authority,
                    retry_after_ns=excluded.retry_after_ns,failures=excluded.failures""",
                         (*key, position, authority, retry_after, failures))
            health.require(conn, capability)
        except (*_EXPECTED_DEFERRALS, health.WorkerUnavailable):
            _trace_result(trace_id, "deferred")
            raise
        except (sqlite3.Error, OSError):
            _trace_result(trace_id, "failed")
            raise
        return {
            "outcome": "retry_deferred", "trace_id": trace_id,
            "kind": kind, "consumer_id": consumer_id, "position": position,
            "failures": failures, "retry_after_ns": retry_after,
        }
    except (*_EXPECTED_DEFERRALS, health.WorkerUnavailable):
        _trace_result(trace_id, "deferred")
        raise
    except BaseException:
        _trace_result(trace_id, "failed")
        raise
    conn.execute("RELEASE inspection_delivery")
    if delivery is None:
        _trace_result(trace_id, "deferred")
    return delivery


def _subscription_event(conn, subscription_id):
    row = conn.execute("SELECT * FROM inspection_subscriptions WHERE subscription_id=?",
                       (subscription_id,)).fetchone()
    if row is None:
        return None
    scope = tuple(row[key] for key in listings._TARGET_KEYS)
    group = chat_groups._group(conn, row["user_id"], row["conversation_id"])
    if (group["archived"] or chat_groups._running(conn, row["conversation_id"])
            or not _visible(conn, row["user_id"], row["source"], scope)):
        return None
    kind, event = "order", _next_order(conn, row, scope)
    if event is None:
        kind, event = "report", _next_report(conn, row)
    if event is not None:
        return row, group, scope, kind, event
    return None


class _NeedExecutorLock(chat_groups.GroupConflict):
    def __init__(self, probe):
        super().__init__("inspection_handoff_lock_required")
        self.probe = probe


def _require_handoff(condition):
    if not condition:
        raise chat_groups.GroupConflict("inspection_handoff_unproven")


def _probe_handoff(conn, row, scope, event, trusted, binding):
    current = _current_publication(conn, scope)
    if not current or (current["source"], current["publication_id"]) != (row["source"], event["event_id"]):
        return None
    key = inspections._scope_key(row["source"], trusted["target"], trusted["windows"], True)
    task = inspection_tasks.active(conn, row["user_id"], row["conversation_id"], key)
    if not task or task["state"] != "pending_approval":
        return None
    run_id = task["current_run_id"]
    previous = authority.load(conn, run_id)
    if previous == binding:
        return None
    _require_handoff(isinstance(run_id, str) and len(run_id) == 32
                     and all(c in "0123456789abcdef" for c in run_id))
    proof = authority.prove_regrant(conn, previous, binding, trusted, "propose")
    return run_id, dict(task), dict(row), dict(event), proof


def _check_frontier(conn, row):
    """Compare both consumed prefixes in the subscription's own feeds, not global sequence numbers."""
    target = tuple(row[key] for key in listings._TARGET_KEYS)
    args = (*target, row["source"], 0, row["order_after"], row["conversation_id"],
            row["report_after"], row["subscription_id"])
    audit = conn.execute("""
        WITH feed(kind,position,event_id) AS (
            SELECT 'order',p.sequence,p.publication_id """ + _ORDER_FEED + """ AND p.sequence<=?
            UNION ALL SELECT 'report',version,import_id FROM search_term_report_imports
                WHERE conversation_id=? AND version>0 AND version<=?
        ), delivered AS (
            SELECT kind,position,event_id FROM inspection_subscription_deliveries WHERE subscription_id=?
        )
        SELECT coalesce(max(CASE WHEN kind='order' THEN position END),0),
               coalesce(max(CASE WHEN kind='report' THEN position END),0),
               NOT EXISTS(SELECT * FROM feed EXCEPT SELECT * FROM delivered),
               NOT EXISTS(SELECT * FROM delivered EXCEPT SELECT * FROM feed)
        FROM delivered""", args).fetchone()
    _require_handoff(tuple(audit) == (row["order_after"], row["report_after"], 1, 1))


def _retire_for_correction(conn, task, row, event, trusted):
    """Only a proven in-window correction can retire an already finalized, unexecuted proposal."""
    _require_handoff(task["outcome"] == "completed" and task["action_id"] and not task["receipt_id"])
    original, spec, _ = inspections._retired_source(conn, task, task["action_id"])
    pub, windows = spec["publication"], trusted["windows"]
    _check_frontier(conn, row)
    _require_handoff(original == trusted and not inspection_intents.blocked(conn, inspections.effect_scope(pub))
                     and not conn.execute("""SELECT 1 FROM inspection_action_intents
                         WHERE run_id=? AND effect!='not_applied'""", (task["current_run_id"],)).fetchone())
    uid = row["user_id"]
    old = order_sales.read_publication(conn, uid, pub["publication_id"])
    new = order_sales.read_publication(conn, uid, event["event_id"])
    _require_handoff(old and new and not old["is_current"] and new["is_current"]
                     and old["source"] == new["source"] == row["source"]
                     and old["target"] == new["target"] == trusted["target"]
                     and all(old[k] == v for k, v in pub.items() if k != "snapshot")
                     and listings._order_snapshot(old) == pub["snapshot"]
                     and old["sequence"] <= row["order_after"] < new["sequence"] == event["position"]
                     and _order_basis(old, windows) == row["order_basis"]
                     and not conn.execute("""SELECT 1 FROM background_inspection_publications
                         WHERE user_id=? AND conversation_id=? AND publication_id=? AND windows=?""",
                                          (uid, row["conversation_id"], new["publication_id"], row["windows"])).fetchone())
    basis = _order_basis(new, windows)
    _require_handoff(basis and basis != row["order_basis"])
    listings.require_sales_correction(conn, task, trusted["target"], windows, pub["snapshot"])
    health.require(conn, health.PUBLICATION)
    chat_groups._require_capacity(conn, uid)
    inspection_tasks.retire_pending(conn, task)
    return basis


def _check_handoff(conn, task, row, event, result, basis, binding, admission):
    """Compare against the actual request and slot captured at creation, after all writes."""
    run = admission["run"]
    successor = run.run_id
    _require_handoff(result["run_id"] == successor and admission["number"] == 1)
    active = inspection_tasks.active(conn, row["user_id"], row["conversation_id"], task["scope_key"])
    cursor = conn.execute("SELECT * FROM inspection_subscriptions WHERE subscription_id=?",
                          (row["subscription_id"],)).fetchone()
    # These are admission-time facts. The same round can later be claimed or completed.
    initial = conn.execute("""SELECT 1 FROM background_inspections b
        JOIN chat_group_runs g USING(run_id) JOIN chat_group_run_slots s USING(run_id)
        JOIN chat_group_entries e USING(run_id)
        WHERE b.run_id=? AND b.idempotency_key=? AND b.request_json=? AND b.spec=b.request_json
          AND g.trace_id=? AND s.acquired_ns=? AND e.id=? AND e.kind='user'
          AND b.generation=0 AND b.executor_id IS NULL AND b.finalized=0
          AND b.answer_id IS NULL AND b.business_status IS NULL AND b.reason_code IS NULL
          AND g.status='running' AND s.released_ns IS NULL
          AND (SELECT count(*) FROM background_inspection_events v WHERE v.run_id=b.run_id)=2
          AND (SELECT count(*) FROM chat_group_entries t WHERE t.run_id=b.run_id)=1
          AND NOT EXISTS (SELECT 1 FROM inspection_action_intents i WHERE i.run_id=b.run_id)
          AND NOT EXISTS (SELECT 1 FROM listing_change_proposals p WHERE p.run_id=b.run_id)
          AND NOT EXISTS (SELECT 1 FROM background_inspection_checkpoints c WHERE c.run_id=b.run_id)
          AND NOT EXISTS (SELECT 1 FROM background_inspection_artifacts a WHERE a.run_id=b.run_id)""",
                           (successor, admission["key"], admission["request"], run.trace_id,
                            run.slot_acquired_ns, run.message_id)).fetchone()
    _require_handoff(initial and active and cursor and active["current_run_id"] == successor
                     and active["task_id"] == admission["task_id"] and active["state"] == "ready"
                     and all(active[k] is None for k in ("dependency", "action_id", "outcome", "receipt_id"))
                     and inspection_tasks.ordered_rounds(conn, active) == [successor]
                     and authority.load(conn, successor) == binding
                     and dict(cursor) == {**dict(row), "order_after": event["position"], "order_basis": basis})
    _check_frontier(conn, cursor)
    closed = inspection_tasks.for_run(conn, task["current_run_id"])
    _require_handoff(inspections.retired_action(conn, closed) == task["action_id"])


def _consume(subscription_id, model):
    try:
        return _consume_once(subscription_id, model)
    except _NeedExecutorLock as pending:
        probe = pending.probe
    # Drop the probe transaction before trying the same OS lock as the executor.
    # Keep that lock until the entire replacement transaction commits or rolls back.
    from backend.agent.background_inspection import _lock_directory, executor_lock

    with executor_lock(_lock_directory(), probe[0]) as acquired:
        if acquired:
            return _consume_once(subscription_id, model, probe)
    return None


def _consume_once(subscription_id, model, expected=None):
    with authority.transaction() as conn:
        item = _subscription_event(conn, subscription_id)
        if item is None:
            return None
        row, group, scope, kind, event = item
        checks = []

        def pending():
            latest = _subscription_event(conn, subscription_id)
            if latest is None:
                return False
            _, _, _, current_kind, current_event = latest
            return (current_kind, current_event["position"], current_event["event_id"]) == (
                kind, event["position"], event["event_id"])

        def apply(trace_id):
            binding = None
            if authority.required(conn):
                permit = bool(row["allow_listing_proposal"])
                trusted_scope = {
                    "user_id": row["user_id"], "conversation_id": row["conversation_id"],
                    "target": dict(zip(listings._TARGET_KEYS, scope)), "source": row["source"],
                    "windows": _checked_windows(json.loads(row["windows"])),
                    "allow_listing_proposal": permit, "subscription_id": subscription_id,
                }
                binding = authority.bind_subscription(conn, subscription_id, trusted_scope,
                                                      "propose" if permit else "inspect")
            delivery = conn.execute("""SELECT * FROM inspection_subscription_deliveries
                WHERE (subscription_id,kind,position)=(?,?,?)""", (subscription_id, kind, event["position"])).fetchone()
            if expected is not None:
                _require_handoff(delivery is None)
            if delivery is None:
                if (binding and kind == "order" and permit and authority.supports_regrant()):
                    probe = _probe_handoff(conn, row, scope, event, trusted_scope, binding)
                    if probe and expected is None:
                        raise _NeedExecutorLock(probe)
                    _require_handoff(probe == expected)
                    if probe:
                        task = probe[1]
                        try:
                            basis = _retire_for_correction(conn, task, row, event, trusted_scope)
                            admission = {}
                            result = _deliver(conn, row, group, kind, event, scope, model, trace_id,
                                              binding=binding, admission=admission)
                            _require_handoff(result and result["outcome"] == "accepted" and admission)
                            successor = result["run_id"]
                            digest = inspections._handoff_digest(conn, task, task["action_id"], successor)
                            inspection_tasks.link_successor(conn, task, successor, digest)
                            checks.append((trusted_scope, basis, admission))
                            return result
                        except (KeyError, AttributeError, ValueError, TypeError, listings.ListingConflict,
                                listings.ListingNotFound) as error:
                            raise chat_groups.GroupConflict("inspection_handoff_unproven") from error
                _require_handoff(expected is None)
                options = {"binding": binding} if binding is not None else {}
                return _deliver(conn, row, group, kind, event, scope, model, trace_id, **options)
            cursor = "order_after" if kind == "order" else "report_after"
            conn.execute(f"UPDATE inspection_subscriptions SET {cursor}=? WHERE subscription_id=?",
                         (event["position"], subscription_id))
            return {**dict(delivery), "outcome": "duplicate", "trace_id": trace_id}

        capability = health.PUBLICATION if kind == "order" else health.REPORT
        result = _attempt(conn, kind, subscription_id, event["position"], row["user_id"], capability, pending, apply)
        if checks:
            proof = expected[-1]
            trusted, basis, admission = checks[0]
            _require_handoff(authority.prove_regrant(conn, proof.previous, proof.current, trusted, "propose") == proof)
            _check_handoff(conn, expected[1], row, event, result, basis, proof.current, admission)
        return result


# Use the same eligibility at discovery, original-authority check and event read.
# Only the locked input comparison below can establish a reduction in missing days.
_MANUAL_DUE = """(b.reason_code IS NULL OR t.outcome='invalidated' OR
    (t.state='waiting_report' AND b.reason_code IN ('report_missing','incomplete_review','coverage_missing')))"""

_MANUAL_REPORT = f"""FROM inspection_tasks t JOIN background_inspections b ON b.run_id=t.current_run_id
    JOIN chat_groups g ON g.conversation_id=t.conversation_id AND g.user_id=t.user_id AND NOT g.archived
    JOIN listing_test_shops l ON (l.user_id,l.shop_id,l.marketplace_id)=(t.user_id,
      json_extract(CASE WHEN json_valid(b.spec) THEN b.spec END,'$.publication.target.shop_id'),
      json_extract(CASE WHEN json_valid(b.spec) THEN b.spec END,'$.publication.target.marketplace_id'))
    JOIN listing_test_products p ON (p.shop_id,p.marketplace_id,p.sku)=(l.shop_id,l.marketplace_id,
      json_extract(CASE WHEN json_valid(b.spec) THEN b.spec END,'$.publication.target.sku'))
    LEFT JOIN inspection_task_report_cursors c USING(task_id)
    JOIN search_term_report_imports r ON r.conversation_id=t.conversation_id
      AND r.version > max(coalesce(c.report_after,0),
          coalesce(json_extract(CASE WHEN json_valid(t.dependency) THEN t.dependency END,'$.report.version'),0))
      AND CASE WHEN json_valid(r.manifest) AND json_valid(b.spec) THEN (
          json_extract(r.manifest,'$.shop_id')=json_extract(b.spec,'$.publication.target.shop_id')
          AND json_extract(r.manifest,'$.marketplace')=json_extract(b.spec,'$.publication.target.marketplace_id')
          AND json_extract(r.manifest,'$.start_date')<=json_extract(b.spec,'$.windows[3]')
          AND json_extract(r.manifest,'$.end_date')>=json_extract(b.spec,'$.windows[2]')
      ) ELSE json_valid(b.spec) END
    WHERE t.state IN ('waiting_report','retryable')
      AND {_MANUAL_DUE}
      AND (t.dependency IS NULL OR json_valid(t.dependency))
      AND (b.reason_code IS NULL OR t.outcome='invalidated' OR
          json_array_length(CASE WHEN json_valid(t.dependency) THEN t.dependency END,'$.missing_dates')>0)
      AND json_extract(CASE WHEN json_valid(b.spec) THEN b.spec END,'$.subscription_id') IS NULL
      AND EXISTS (SELECT 1 FROM order_shop_access o WHERE o.user_id=t.user_id
          AND o.shop_id=json_extract(CASE WHEN json_valid(b.spec) THEN b.spec END,'$.publication.target.shop_id')
          AND o.source=json_extract(CASE WHEN json_valid(b.spec) THEN b.spec END,'$.publication.snapshot.source'))"""


def _manual_event(conn, task_id):
    row = conn.execute("SELECT t.*, b.spec, r.version, r.import_id, r.manifest " + _MANUAL_REPORT
                       + " AND t.task_id=? ORDER BY r.version LIMIT 1", (task_id,)).fetchone()
    if row is None or chat_groups._running(conn, row["conversation_id"]):
        return None
    spec = json.loads(row["spec"])
    scope = listings._key(spec["publication"]["target"])
    source = spec["publication"]["snapshot"]["source"]
    if _visible(conn, row["user_id"], source, scope):
        return row, spec, scope, source
    return None


def _consume_manual_report(task_id, model):
    with authority.transaction() as conn:
        binding = None
        if authority.required(conn):
            head = conn.execute(f"""SELECT t.current_run_id,b.spec FROM inspection_tasks t
                JOIN background_inspections b ON b.run_id=t.current_run_id
                WHERE t.task_id=? AND t.state IN ('waiting_report','retryable')
                  AND {_MANUAL_DUE} AND json_valid(b.spec)""",
                                (task_id,)).fetchone()
            if head is None:
                return None
            parent = head["current_run_id"]
            binding = authority.load(conn, parent)
            if binding is None or binding.kind != "session":
                return None
            authority.enforce(authority.check_execution(conn, parent, "inspect", "report_continuation"))
            spec = json.loads(head["spec"])
            if spec.get("allow_listing_proposal", True):
                authority.enforce(authority.check_execution(conn, parent, "propose", "report_continuation"))
        item = _manual_event(conn, task_id)
        if item is None:
            return None
        row, spec, scope, source = item

        def pending():
            latest = _manual_event(conn, task_id)
            return latest is not None and (latest[0]["version"], latest[0]["import_id"]) == (
                row["version"], row["import_id"])

        def apply(trace_id):
            _read_manifest(row["manifest"])
            windows = _checked_windows(spec.get("windows"))
            current = _current_publication(conn, scope)
            if not current or current["source"] != source:
                return None
            if conn.execute("SELECT 1 FROM order_sales_pending WHERE (shop_id,marketplace_id,sku)=(?,?,?)",
                            scope).fetchone():
                return None
            record = order_sales.read_publication(conn, row["user_id"], current["publication_id"])
            if record is None:
                return None
            group = chat_groups._group(conn, row["user_id"], row["conversation_id"])
            run_id = None
            try:
                options = {"binding": binding} if binding is not None else {}
                run_id, created = inspections._accept_publication(
                    conn, group, record["publication_id"], windows, True, model, record, trace_id, None,
                    expected_report=row["import_id"], allow_listing_proposal=spec.get("allow_listing_proposal", True),
                    **options)
                outcome = "accepted" if created else "replayed"
            except inspections.PublicationReportUnused as error:
                outcome = str(error)
            conn.execute("""INSERT INTO inspection_task_report_cursors VALUES (?,?)
                ON CONFLICT(task_id) DO UPDATE SET report_after=excluded.report_after""", (task_id, row["version"]))
            return {"task_id": task_id, "kind": "report", "position": row["version"], "event_id": row["import_id"],
                    "run_id": run_id, "outcome": outcome, "trace_id": trace_id}

        return _attempt(conn, "manual_report", task_id, row["version"], row["user_id"], health.REPORT, pending, apply)


def _manual_work(conn, after, through):
    if authority.required(conn):
        # Scan scheduler keys only. Report manifests are loaded under the
        # original interactive authorization in _consume_manual_report.
        return conn.execute(f"""SELECT t.rowid,t.task_id,t.user_id FROM inspection_tasks t
            JOIN background_inspections b ON b.run_id=t.current_run_id
            WHERE t.state IN ('waiting_report','retryable')
            AND {_MANUAL_DUE} AND json_valid(b.spec)
            AND json_extract(CASE WHEN json_valid(b.spec) THEN b.spec END,'$.subscription_id') IS NULL
            AND t.rowid>? AND t.rowid<=? ORDER BY t.rowid LIMIT ?""", (after, through, _SCAN_PAGE)).fetchall()
    return conn.execute("SELECT DISTINCT t.rowid,t.task_id,t.user_id " + _MANUAL_REPORT
                        + " AND t.rowid>? AND t.rowid<=? ORDER BY t.rowid LIMIT ?",
                        (after, through, _SCAN_PAGE)).fetchall()


def _page(conn, scan, table, read):
    if table in scan:
        after, through = scan[table]
    else:
        after = 0
        through = conn.execute(f"SELECT coalesce(max(rowid),0) FROM {table}").fetchone()[0]
    rows = read(conn, after, through)
    if len(rows) < _SCAN_PAGE or rows[-1][0] == through:
        scan.pop(table, None)
    else:
        scan[table] = (rows[-1][0], through)
    return rows


def consume(model, *, scan=None):
    """Advance one event per item in a bounded page of each independent stream."""
    if scan is None:
        scan = {}
    user_limit = (chat_groups.INFLIGHT_LIMITS or (0, 0))[0]
    full_accounts = set()
    progressed = False
    # Each preflight gets a fresh read, including slots committed earlier in this pass.
    with closing(database.get_db(read_only=True)) as conn:
        for table, read, deliver in (("inspection_subscriptions", _work, _consume),
                                     ("inspection_tasks", _manual_work, _consume_manual_report)):
            for _, key, user_id in _page(conn, scan, table, read):
                if user_id in full_accounts:
                    continue
                if user_limit and conn.execute(
                    "SELECT count(*) FROM chat_group_run_slots WHERE user_id=? AND released_ns IS NULL", (user_id,)
                ).fetchone()[0] >= user_limit:
                    full_accounts.add(user_id)
                    continue
                try:
                    delivery = deliver(key, model)
                except (*_EXPECTED_DEFERRALS, health.WorkerUnavailable):
                    continue
                if delivery:
                    progressed |= delivery["outcome"] != "retry_deferred"
                    trace_id = delivery.pop("trace_id")
                    _trace_result(trace_id, delivery["outcome"], evidence=delivery)
    return progressed
