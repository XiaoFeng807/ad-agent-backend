"""Consume A4 decisions at the isolated inspection database boundary."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
import sqlite3
from time import time_ns


ALLOW = "ALLOW"
DENY = "DENY"
UNKNOWN = "UNKNOWN"
REQUIRED_ENV = "STOREPILOT_INSPECTION_AUTHORITY_REQUIRED"
REVIEW_NS = 30_000_000_000
_authority = ContextVar("inspection_authority", default=None)
_foreign_keys = ContextVar("inspection_foreign_keys", default=False)

_TABLES = {
    "background_inspection_authorization_bindings": """CREATE TABLE background_inspection_authorization_bindings (
        run_id TEXT NOT NULL PRIMARY KEY
            REFERENCES background_inspections(run_id) ON DELETE RESTRICT,
        authorization_kind TEXT NOT NULL,
        authorization_ref TEXT NOT NULL CHECK (typeof(authorization_ref) = 'text' AND length(authorization_ref) > 0),
        authorization_generation INTEGER,
        session_expires_at_us INTEGER,
        CHECK (
            (authorization_kind = 'session' AND authorization_generation IS NULL
                AND typeof(session_expires_at_us) = 'integer' AND session_expires_at_us > 0)
            OR
            (authorization_kind = 'subscription' AND session_expires_at_us IS NULL
                AND typeof(authorization_generation) = 'integer' AND authorization_generation > 0)
        )
    )""",
    "background_inspection_authority_review": """CREATE TABLE background_inspection_authority_review (
        run_id TEXT NOT NULL PRIMARY KEY
            REFERENCES background_inspection_authorization_bindings(run_id) ON DELETE RESTRICT,
        deadline_mono_ns INTEGER NOT NULL
            CHECK (typeof(deadline_mono_ns) = 'integer' AND deadline_mono_ns >= 0),
        clock_domain TEXT NOT NULL CHECK (typeof(clock_domain) = 'text' AND length(clock_domain) > 0)
    )""",
}


@dataclass(frozen=True)
class RequestContext:
    user_id: int
    token: str = field(repr=False)


@dataclass(frozen=True)
class Binding:
    kind: str
    reference: str
    generation: int | None = None
    expires_at_us: int | None = None


@dataclass(frozen=True)
class Decision:
    state: str
    reason: str = ""
    valid_until_us: int | None = None


@dataclass(frozen=True)
class Regrant:
    """Two distinct committed authority decisions. Never inferred from a denial or worker generation."""
    previous: Binding
    current: Binding
    user_id: int
    scope_digest: str
    operation: str
    cause: str
    revoked_at: int
    granted_at: int


class AuthorityDenied(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class AuthorityUnknown(RuntimeError):
    pass


@contextmanager
def use(authority):
    """Attach an explicitly supplied local authority consumer for this call context."""
    token = _authority.set(authority)
    try:
        yield
    finally:
        _authority.reset(token)


def enabled():
    return _authority.get() is not None or os.getenv(REQUIRED_ENV) == "1"


def required(conn):
    # Once bound work exists on a volume, losing the adapter must never restore
    # the legacy execution path, including for its old unbound rows.
    return enabled() or conn.execute(
        "SELECT 1 FROM background_inspection_authorization_bindings LIMIT 1"
    ).fetchone() is not None


def enable_foreign_keys(conn):
    if conn.in_transaction:
        raise sqlite3.OperationalError("inspection foreign keys require a fresh database connection")
    conn.execute("PRAGMA foreign_keys=ON")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise sqlite3.OperationalError("inspection foreign keys unavailable")


@contextmanager
def transaction():
    from backend.database import chat_groups

    token = _foreign_keys.set(True)
    try:
        with chat_groups._write() as conn:
            yield conn
    finally:
        _foreign_keys.reset(token)


def configure_connection(conn):
    if _foreign_keys.get():
        enable_foreign_keys(conn)


def upgrade_sqlite(conn):
    for name, ddl in _TABLES.items():
        row = conn.execute("SELECT sql FROM sqlite_schema WHERE name=?", (name,)).fetchone()
        if row is None:
            conn.execute(ddl)
        elif row[0] is None or " ".join(row[0].split()) != " ".join(ddl.split()):
            raise sqlite3.OperationalError("incompatible background inspection authority schema")


def insert(conn, run_id, binding):
    if binding is not None:
        if not conn.in_transaction or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise sqlite3.OperationalError("binding write requires a foreign-key checked transaction")
        conn.execute("""INSERT INTO background_inspection_authorization_bindings
            (run_id,authorization_kind,authorization_ref,authorization_generation,session_expires_at_us)
            VALUES (?,?,?,?,?)""", (run_id, binding.kind, binding.reference, binding.generation, binding.expires_at_us))


def load(conn, run_id):
    row = conn.execute("""SELECT authorization_kind,authorization_ref,authorization_generation,session_expires_at_us
        FROM background_inspection_authorization_bindings WHERE run_id=?""", (run_id,)).fetchone()
    return Binding(*row) if row is not None else None


def _checked_decision(decision):
    if not isinstance(decision, Decision) or decision.state not in (ALLOW, DENY, UNKNOWN):
        return Decision(UNKNOWN, "invalid_authority_response")
    if decision.valid_until_us is not None:
        if type(decision.valid_until_us) is not int:
            return Decision(UNKNOWN, "invalid_authority_deadline")
        if decision.state == ALLOW and time_ns() // 1000 >= decision.valid_until_us:
            return Decision(DENY, "authorization_expired")
    return decision


def enforce(decision):
    decision = _checked_decision(decision)
    if decision.state == DENY:
        # Expose only signed, non-sensitive session codes. Authority details
        # stay with the producer, including unknown resource identifiers.
        reason = decision.reason if decision.reason in ("session_invalid", "session_expired") else "authority_denied"
        raise AuthorityDenied(reason)
    if decision.state != ALLOW:
        raise AuthorityUnknown("inspection_authority_unavailable")


def _bind(method, kind, conn, reference, scope, operation, *, read_deadline=False, with_decision=False):
    authority = _authority.get()
    if authority is None:
        raise AuthorityUnknown("inspection_authority_unavailable")
    if reference is None:
        raise AuthorityDenied("session_invalid" if kind == "session" else "authority_denied")
    try:
        response = getattr(authority, method)(conn, reference, scope, operation)
    except (OSError, sqlite3.Error):
        raise AuthorityUnknown("inspection_authority_unavailable") from None
    if not isinstance(response, tuple) or len(response) != 2:
        raise AuthorityUnknown("invalid_authority_response")
    decision, binding = response
    enforce(decision)
    if not _valid_binding(binding, kind):
        raise AuthorityUnknown("invalid_authority_binding")
    if binding.expires_at_us is not None and time_ns() // 1000 >= binding.expires_at_us:
        raise AuthorityDenied("session_expired")
    if read_deadline:
        # A narrower read permission must not inherit a longer session lifetime.
        return min(t for t in (decision.valid_until_us, binding.expires_at_us) if t is not None)
    return (binding, decision) if with_decision else binding


def _valid_binding(binding, kind):
    if not isinstance(binding, Binding) or binding.kind != kind or not isinstance(binding.reference, str):
        return False
    if not binding.reference:
        return False
    if kind == "session":
        return (binding.generation is None and type(binding.expires_at_us) is int and binding.expires_at_us > 0)
    return (binding.expires_at_us is None and type(binding.generation) is int and binding.generation > 0)


def bind_interactive(conn, request, scope, operation):
    return _bind("bind_interactive", "session", conn, request, scope, operation)


def bind_subscription(conn, subscription_id, scope, operation):
    return _bind("bind_subscription", "subscription", conn, subscription_id, scope, operation)


def supports_regrant():
    return callable(getattr(_authority.get(), "prove_regrant", None))


def prove_regrant(conn, previous, current, scope, operation):
    """Only the local authority can certify an explicit revocation committed before a fresh grant."""
    if (not conn.in_transaction or not supports_regrant()
            or not _valid_binding(previous, "subscription") or not _valid_binding(current, "subscription")
            or previous.reference != current.reference or previous.generation >= current.generation):
        raise AuthorityDenied("authority_denied")
    digest = sha256(json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    bound, permit = _bind("bind_subscription", "subscription", conn, scope["subscription_id"], scope,
                          operation, with_decision=True)
    if bound != current:
        raise AuthorityDenied("authority_changed")
    try:
        result = _authority.get().prove_regrant(conn, previous, current, scope, operation)
    except (OSError, sqlite3.Error):
        raise AuthorityUnknown("inspection_authority_unavailable") from None
    if not isinstance(result, tuple) or len(result) != 2:
        raise AuthorityUnknown("invalid_authority_response")
    decision, proof = result
    enforce(decision)
    enforce(permit)
    if (not isinstance(proof, Regrant) or not _valid_binding(proof.previous, "subscription")
            or not _valid_binding(proof.current, "subscription")
            or (proof.previous, proof.current) != (previous, current)
            or type(proof.user_id) is not int or proof.user_id != scope["user_id"]
            or proof.scope_digest != digest or proof.operation != operation or proof.cause != "explicit_revocation"
            or type(proof.revoked_at) is not int or type(proof.granted_at) is not int
            or not 0 < proof.revoked_at < proof.granted_at):
        raise AuthorityDenied("authority_denied")
    return proof


def require_read(conn, request, scope):
    authority = _authority.get()
    if authority is None:
        raise AuthorityUnknown("inspection_authority_unavailable")
    if request is None:
        raise AuthorityDenied("session_invalid")
    check = getattr(authority, "check_read", None)
    if check is None:
        # An interactive binding proves access to a complete inspection scope.
        # It cannot answer an independent, Listing-only historical receipt check.
        if scope.get("receipt_only"):
            raise AuthorityUnknown("inspection_authority_unavailable")
        return _bind("bind_interactive", "session", conn, request, scope, "history_read", read_deadline=True)
    try:
        decision = check(conn, request, scope, "history_read")
    except (OSError, sqlite3.Error):
        raise AuthorityUnknown("inspection_authority_unavailable") from None
    enforce(decision)
    return decision.valid_until_us


def scope_for(user_id, conversation_id, spec, *, run_id=None):
    result = {
        "user_id": user_id,
        "conversation_id": conversation_id,
        "windows": spec.get("windows"),
        "allow_listing_proposal": bool(spec.get("publication") and spec.get("allow_listing_proposal", True)),
    }
    if run_id is not None:
        result["run_id"] = run_id
    if "publication" in spec:
        publication = spec["publication"]
        result.update(target=publication["target"], source=publication["snapshot"]["source"])
    elif "candidates" in spec:
        result["candidates"] = tuple(
            {field: candidate[field] for field in ("shop_id", "marketplace_id", "sku")}
            for candidate in spec["candidates"]
        )
    if "subscription_id" in spec:
        result["subscription_id"] = spec["subscription_id"]
    return result


def check_execution(conn, run_id, operation, boundary):
    binding = load(conn, run_id)
    if binding is None:
        return Decision(DENY, "original_authority_unproven")
    if binding.expires_at_us is not None and time_ns() // 1000 >= binding.expires_at_us:
        return Decision(DENY, "session_expired")
    authority = _authority.get()
    if authority is None:
        return Decision(UNKNOWN, "inspection_authority_unavailable")
    row = conn.execute("""SELECT b.user_id,r.conversation_id,b.spec FROM background_inspections b
        JOIN chat_group_runs r USING(run_id) WHERE b.run_id=?""", (run_id,)).fetchone()
    scope = scope_for(row["user_id"], row["conversation_id"], json.loads(row["spec"]), run_id=run_id)
    try:
        decision = _checked_decision(authority.check_execution(conn, binding, scope, operation, boundary))
    except (OSError, sqlite3.Error):
        return Decision(UNKNOWN, "inspection_authority_unavailable")
    if decision.state == ALLOW and binding.expires_at_us is not None:
        deadline = min(binding.expires_at_us, decision.valid_until_us or binding.expires_at_us)
        return _checked_decision(Decision(ALLOW, valid_until_us=deadline))
    return decision


def arm(conn, run_id):
    """Durably distinguish an interrupted check from a never-started check."""
    from backend.database import inspection_worker_health as health

    if load(conn, run_id) is None:
        raise AuthorityDenied("original_authority_unproven")
    domain = health.identity(conn)
    if domain is None:
        raise AuthorityDenied("review_clock_unproven")
    row = conn.execute("""SELECT deadline_mono_ns,clock_domain FROM background_inspection_authority_review
        WHERE run_id=?""", (run_id,)).fetchone()
    if row is None:
        conn.execute("INSERT INTO background_inspection_authority_review VALUES (?,0,?)", (run_id, domain))
        return 0, domain
    deadline, original_domain = row
    if not deadline or domain != original_domain or health.monotonic_ns() >= deadline:
        raise AuthorityDenied("review_closed")
    return deadline, domain


def defer_claim(conn, run_id, spec):
    """Leave an unresolved wait on its original review window without claiming again."""
    from backend.database import inspection_worker_health as health

    row = conn.execute("""SELECT deadline_mono_ns,clock_domain FROM background_inspection_authority_review
        WHERE run_id=?""", (run_id,)).fetchone()
    if row is None or row["clock_domain"] != health.identity(conn) or health.monotonic_ns() >= row["deadline_mono_ns"]:
        return False
    actions = ("inspect", "propose") if "publication" in spec and spec.get("allow_listing_proposal", True) else ("inspect",)
    states = [check_execution(conn, run_id, action, "review_poll").state for action in actions]
    return UNKNOWN in states and DENY not in states


def review(conn, run_id, attempt, operation, boundary):
    """Return a decision or a failure to raise after the review transaction commits."""
    from backend.database import inspection_worker_health as health

    deadline, domain = attempt
    persisted = conn.execute("""SELECT deadline_mono_ns,clock_domain FROM background_inspection_authority_review
        WHERE run_id=?""", (run_id,)).fetchone()
    now = health.monotonic_ns()
    if persisted is None or tuple(persisted) != attempt or health.identity(conn) != domain:
        return None, AuthorityDenied("review_clock_unproven")
    if deadline and now >= deadline:
        return None, AuthorityDenied("review_closed")
    decision = check_execution(conn, run_id, operation, boundary)
    if deadline and health.monotonic_ns() >= deadline:
        return None, AuthorityDenied("review_closed")
    if decision.state == UNKNOWN:
        if not deadline:
            # The first check cannot be extended through retries or restarts.
            conn.execute("""UPDATE background_inspection_authority_review SET deadline_mono_ns=?
                WHERE run_id=? AND deadline_mono_ns=0""", (now + REVIEW_NS, run_id))
        return None, AuthorityUnknown("inspection_authority_unavailable")
    if decision.state == DENY:
        return None, AuthorityDenied("authority_denied")
    conn.execute("DELETE FROM background_inspection_authority_review WHERE run_id=?", (run_id,))
    return decision, None
