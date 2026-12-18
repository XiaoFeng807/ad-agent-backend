"""Explicit operation identity and lineage. All admission functions run under the caller's write lock."""

import json
from hashlib import sha256

from backend.database import chat_groups, inspection_authority as authority, inspection_tasks

ACTION = "inspection_recheck"


def identity(key, group, publication_id, windows):
    return chat_groups.RunRequest.from_payload(ACTION, key, {
        "v": 1, "action": ACTION, "conversation_id": group, "publication_id": publication_id,
        "windows": list(windows), "recheck": True,
    })


def internal_key(owner, group, key):
    encoded = json.dumps([owner, group, ACTION, key], ensure_ascii=False, separators=(",", ":"))
    return "复查:" + sha256(encoded.encode("utf-8")).hexdigest()


def _conflict():
    raise chat_groups.GroupConflict("inspection_recheck_unproven")


def _read_spec(conn, owner, group, run_id, request):
    row = conn.execute("""SELECT b.spec,b.request_json,b.idempotency_key FROM background_inspections b
        JOIN chat_group_runs r USING(run_id) WHERE (b.user_id,r.conversation_id,b.run_id)=(?,?,?)""",
                       (owner, group, run_id)).fetchone()
    if not row:
        raise chat_groups.GroupNotFound
    try:
        spec = json.loads(row["spec"])
        scope = authority.scope_for(owner, group, spec, run_id=run_id)
        if not scope.get("target") or not scope.get("source"):
            raise chat_groups.GroupNotFound
    except (ValueError, AttributeError, KeyError, TypeError):
        raise chat_groups.GroupNotFound from None
    if authority.required(conn):
        authority.require_read(conn, request, scope)
    from backend.database.background_inspections import publication_visible
    if not publication_visible(conn, owner, spec["publication"]):
        raise chat_groups.GroupNotFound
    if (spec.get("subscription_id") is not None or not scope["allow_listing_proposal"]
            or row["request_json"] != row["spec"] or not isinstance(spec.get("windows"), list)
            or not spec["publication"].get("publication_id")):
        _conflict()
    return spec, row["idempotency_key"]


def _verify_mapping(conn, owner, group, run_id, spec, internal):
    record = conn.execute("SELECT * FROM chat_group_run_requests WHERE run_id=?", (run_id,)).fetchone()
    if record is None:
        if internal.startswith("复查:"):
            _conflict()
        return
    expected = identity(record["request_key"], group, spec["publication"]["publication_id"], spec["windows"])
    if ((record["user_id"], record["conversation_id"], record["action"]) != (owner, group, ACTION)
            or expected.fingerprint != record["fingerprint"]
            or internal_key(owner, group, expected.key) != internal):
        _conflict()


def replay(conn, owner, group, request, operation):
    """Dual lookup detects either half of a lost mapping. Check both scopes before reporting conflicts."""
    record = conn.execute("""SELECT run_id,fingerprint FROM chat_group_run_requests
        WHERE (user_id,conversation_id,action,request_key)=(?,?,?,?)""",
                          (owner, group, ACTION, operation.key)).fetchone()
    internal = internal_key(owner, group, operation.key)
    bound = conn.execute("SELECT run_id FROM background_inspections WHERE user_id=? AND idempotency_key=?",
                         (owner, internal)).fetchone()
    if not record and not bound:
        return None
    run_id = (record or bound)["run_id"]
    spec, actual = _read_spec(conn, owner, group, run_id, request)
    if not record or not bound or bound["run_id"] != run_id or actual != internal:
        _conflict()
    _verify_mapping(conn, owner, group, run_id, spec, internal)
    task = inspection_tasks.for_run(conn, run_id)
    if task is None or (task["user_id"], task["conversation_id"]) != (owner, group):
        _conflict()
    if record["fingerprint"] != operation.fingerprint:
        raise chat_groups.GroupConflict("idempotency_key_conflict")
    return run_id


def require_source(conn, task, subscription_id, binding):
    """New interactive authority may supersede an interactive round, never a different subscription."""
    if task is None:
        return
    head = task["current_run_id"]
    row = conn.execute("SELECT spec FROM background_inspections WHERE run_id=?", (head,)).fetchone()
    if not row or json.loads(row["spec"]).get("subscription_id") != subscription_id:
        _conflict()
    if binding is not None:
        prior = authority.load(conn, head)
        if prior is None or prior.kind != binding.kind or (subscription_id is not None and binding != prior):
            _conflict()


def predecessor(conn, owner, group, request, original, publication_id, scope_key, task):
    """Resolve a single tip from persisted rounds, not from wall time, input hash or login."""
    if not original:
        _conflict()
    seen = set()
    tip = original
    while True:
        if tip in seen:
            _conflict()
        seen.add(tip)
        spec, internal = _read_spec(conn, owner, group, tip, request)
        from backend.database.background_inspections import _publication_scope
        if (spec["publication"]["publication_id"] != publication_id
                or _publication_scope(spec["publication"], spec["windows"], True) != scope_key):
            _conflict()
        parent = inspection_tasks.for_run(conn, tip)
        if (not parent or (parent["user_id"], parent["conversation_id"], parent["scope_key"]) !=
                (owner, group, scope_key)):
            _conflict()
        prior = authority.load(conn, tip)
        if (prior and prior.kind != "session") or (tip == original and internal.startswith("复查:")):
            _conflict()
        _verify_mapping(conn, owner, group, tip, spec, internal)
        children = conn.execute("SELECT run_id FROM background_inspections WHERE predecessor_run_id=? LIMIT 2",
                                (tip,)).fetchall()
        following = conn.execute("""SELECT r.run_id,b.predecessor_run_id FROM inspection_task_rounds r
            JOIN background_inspections b USING(run_id) WHERE task_id=? AND round=?""",
                                 (parent["task_id"], parent["round"] + 1)).fetchone()
        if following:
            if (parent["current_run_id"] == tip or following["predecessor_run_id"] not in (None, tip)
                    or any(r["run_id"] != following["run_id"] for r in children)):
                _conflict()
            tip = following["run_id"]
            continue
        if parent["current_run_id"] != tip or len(children) > 1:
            _conflict()
        if not children:
            if conn.execute("SELECT 1 FROM inspection_task_rounds WHERE task_id=? AND round>?",
                            (parent["task_id"], parent["round"])).fetchone():
                _conflict()
            break
        tip = children[0]["run_id"]
        successor = inspection_tasks.for_run(conn, tip)
        if parent["state"] != "completed" or not successor or successor["round"] != 1:
            _conflict()
    if (task and task["current_run_id"] != tip) or parent["state"] in ("ready", "running"):
        _conflict()
    if not conn.execute("SELECT 1 FROM background_inspections WHERE run_id=? AND finalized=1", (tip,)).fetchone():
        _conflict()
    # Any disconnected interactive round makes the tip ambiguous, including unkeyed, closed
    # legacy parents. A timestamp or a coincidentally identical set of inputs cannot link them.
    other = conn.execute("""SELECT b.run_id FROM background_inspections b JOIN chat_group_runs r USING(run_id)
        WHERE b.user_id=? AND r.conversation_id=? AND json_valid(b.spec)
        AND json_extract(b.spec,'$.subscription_id') IS NULL
        AND coalesce(json_extract(b.spec,'$.allow_listing_proposal'),1)=1
        AND json_extract(b.spec,'$.publication.publication_id')=? AND json_extract(b.spec,'$.windows')=?""",
                         (owner, group, publication_id, json.dumps(spec["windows"], separators=(",", ":"))))
    if any(row["run_id"] not in seen for row in other):
        _conflict()
    return tip
