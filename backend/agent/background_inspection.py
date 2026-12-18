"""Execute the frozen read-only inspection independently of HTTP subscribers."""

from contextlib import closing, contextmanager
from functools import partial
import logging
import os
import sqlite3
from threading import Lock
from time import monotonic, sleep
from uuid import uuid4
from zoneinfo import ZoneInfo

from backend.agent import listing_inspection, listing_run
from backend.agent.llm_provider import LocalInspectionReceiver, ProviderFactory, create_completion
from backend.agent.request_budget import ExecutionStopped, RequestBudget
from backend.agent.team_tools import TeamBudget
from backend.database import background_inspections as storage
from backend.database import database, inspection_subscriptions, listing_operations as listings
from backend.database import inspection_authority as authority
from backend.database import inspection_worker_health as health
from backend.observability import add_trace_step, end_trace, new_trace_id, start_trace, trace_tool_call


def make_spec(conn, user_id, message, requested_at):
    if not listing_run._inspection_requested(message) or listing_run._wants_draft(message):
        raise listings.ListingInvalid("后台运行仅支持三款商品的上新前只读巡检")
    named = listing_run.NAMED_PRODUCT_LIST.match(message)
    candidates = listing_run._inspection_targets(
        listings.find_targets(conn, user_id), message, named["names"] if named else None)
    if (len(candidates) != 3 or len({row["sku"].casefold() for row in candidates}) != 3
            or len({(row["shop_id"], row["marketplace_id"]) for row in candidates}) != 1):
        raise listings.ListingInvalid("请提供同一授权店铺、同一站点的三款商品名称或 SKU")
    today = requested_at.astimezone(ZoneInfo(listings.SALES_TIMEZONE)).date()
    windows = listing_run._windows(message, today, comparison=True)
    if windows is None:
        raise listings.ListingInvalid("请指定两个等长且不重叠的销量比较窗口")
    return {"candidates": candidates, "statistics_date": today.isoformat(), "windows": windows,
            "sales_timezone": listings.SALES_TIMEZONE}


def execute(job, provider):
    try:
        _execute(job, provider)
    except authority.AuthorityUnknown:
        end_trace(job["trace_id"], "awaiting_authority")
    except authority.AuthorityDenied as denied:
        try:
            status, released = storage.finish_authority_denied(job, denied.reason)
        except storage.StaleExecution:
            end_trace(job["trace_id"], "stale")
        else:
            _record_cleanup(job["trace_id"], job["run_id"], (status, released))


def _guarded_completion(job, operation):
    def handoff(completions, payload):
        if not isinstance(completions, LocalInspectionReceiver):
            raise authority.AuthorityDenied("provider_handoff_unavailable")
        result = storage.protected(
            job, operation, "sdk_dispatch", lambda conn, inputs: completions.receive(**payload))
        return result()

    def confirm_receipt():
        storage.protected(job, operation, "sdk_result", lambda conn, inputs: None)

    return partial(create_completion, handoff=handoff, confirm_receipt=confirm_receipt)


def _execute(job, provider):
    run_id, trace_id, generation, spec = (job[key] for key in ("run_id", "trace_id", "generation", "spec"))
    link = {"run_id": run_id, "generation": generation, "executor_id": job["executor_id"], "trace_id": trace_id}

    def step(name, call, *, tool=None):
        call_id = uuid4().hex
        metadata = {"tool": tool, "runtime_call_id": call_id} if tool else {}
        if saved := storage.prepare(job, name, **metadata):
            artifact_id, artifact = saved
            add_trace_step(trace_id, "background_inspection", "reused", detail=name,
                           evidence={**link, "artifact_id": artifact_id})
            return artifact_id, artifact["result"], artifact["tool_call_id"]
        if tool:
            result = call(call_id, name)
        else:
            result = call()
        artifact_id = storage.checkpoint(job, name, result, **metadata)
        add_trace_step(trace_id, "background_inspection", "checkpoint", detail=name,
                       evidence={**link, "artifact_id": artifact_id, **metadata})
        return artifact_id, result, call_id if tool else None

    try:
        governed = storage.requires_authority(job)
        operation = "propose" if "publication" in spec else "inspect"
        completion = {"complete": _guarded_completion(job, operation)} if governed else {}
        budget = RequestBudget(trace_id)
        reporter = job.get("_health_reporter")
        budget.execution = _InspectionBudget(reporter) if reporter else TeamBudget(model_limit=2)
        if "publication" in spec:
            from backend.agent.operations_inspection import publication_draft

            def authorize_draft():
                with storage._read() as conn:
                    storage.validate(conn, job)

            if governed:
                artifact_id, inputs, _ = step("publication_inputs", lambda: storage.protected(
                    job, "inspect", "tool_read", lambda conn, result: result))
            else:
                with storage._read() as conn:
                    inputs = storage.validate(conn, job)
                artifact_id, inputs, _ = step("publication_inputs", lambda: inputs)
            _, answer, _ = step("publication_draft", lambda: publication_draft(
                job, inputs, artifact_id, provider, budget, authorize_draft=None if governed else authorize_draft,
                **completion))
            status, released = storage.finish(job, "completed", answer["content"], answer["evidence"])
            if released is not None:
                add_trace_step(trace_id, "admission", "released", runtime_call_id=run_id,
                               evidence={"released_ns": released})
            end_trace(trace_id, status)
            return
        if not governed:
            with storage._read() as conn:
                storage.validate(conn, job)
        products = {}
        for candidate in spec["candidates"]:
            sku = candidate["sku"]
            products[sku] = receipts = {}
            target = {key: candidate[key] for key in ("shop_id", "marketplace_id", "sku")}
            for tool, reader in ((listing_run.SALES, listings.read_sales),
                                 (listing_run.CURRENT, listings.read_listing),
                                 (listing_run.FACTS, listings.read_facts)):
                arguments = dict(target)
                if tool == listing_run.SALES:
                    arguments.update(zip(listings._WINDOW_KEYS, spec["windows"]))

                def read_tool(call_id, name):
                    if not budget.execution.reserve("tool"):
                        raise ExecutionStopped(budget.execution.stop_code() or "inspection_tool_budget")

                    def read(conn, inputs):
                        with trace_tool_call(trace_id, "orchestrator", tool, call_id, runtime_call_id=call_id) as attempt:
                            attempt["evidence"] = {**link, "step": name}
                            return reader(conn, job["user_id"], **arguments)

                    if governed:
                        return storage.protected(job, "inspect", "tool_read", read)
                    with storage._read() as conn:
                        storage.validate(conn, job)
                        return read(conn, None)

                artifact_id, result, tool_call_id = step(f"{sku}/{tool}", read_tool, tool=tool)
                if result is not None:
                    receipts[tool] = {"artifact_id": artifact_id, "arguments": arguments, "result": result,
                                      "source": tool, "status": "succeeded", "tool_call_id": tool_call_id}
        if not governed:
            with storage._read() as conn:
                storage.validate(conn, job)
        def inspect():
            attempts = {}
            reviewed = listing_inspection._review(
                products, provider, spec["model"], budget, trace_id, audit=attempts, **completion)
            return {"schema": "inspection-review.v1", "products": reviewed, "checks": attempts}

        review_id, saved, _ = step("review", inspect)
        if not isinstance(saved, dict):
            raise storage.InvalidCheckpoint
        if saved.get("schema") == "inspection-review.v1":
            review, attempts = saved.get("products"), saved.get("checks")
            if not isinstance(review, dict) or not isinstance(attempts, dict):
                raise storage.InvalidCheckpoint
        elif all(isinstance(value, list) for value in saved.values()):
            # Pre-upgrade checkpoints contain findings only. Do not invent attempt counts or call the model again.
            review, attempts = saved, None
        else:
            raise storage.InvalidCheckpoint
        scope = {key: spec[key] for key in ("windows", "sales_timezone", "statistics_date")}
        scope.update(run_id=run_id, target=None, candidates=[
            {key: candidate[key] for key in listings._TARGET_KEYS} for candidate in spec["candidates"]])
        evidence = listing_inspection.inspection_evidence(spec["candidates"], scope, products, review)
        evidence["_inspection_proof"] = {"v": 1, "review_id": review_id, "checks": attempts}
        status, released = storage.finish(job, "completed", listing_inspection._summary(evidence), evidence)
    except storage.StaleExecution:
        end_trace(trace_id, "stale")
        return
    except storage.AwaitingPublicationAccess:
        result = storage.cleanup_current(job)
        if result is None:
            end_trace(trace_id, "awaiting_access")
            return
        status, released = result
    except storage.Terminated:
        status, released = storage.finish(job, "stopped")
    except storage.InvalidCheckpoint:
        try:
            status, released = storage.finish_invalid_checkpoint(job)
        except storage.StaleExecution:
            end_trace(trace_id, "stale")
            return
    except storage.Invalidated as error:
        labels = {"product_scope": "商品授权范围", "conversation_owner": "工作群属主", "listing": "Listing",
                  "facts": "商品事实", "required_facts": "必需事实字段", "sales": "销量",
                  "publication_inputs": "已发布销量、报表或商品资料"}
        items = "、".join(" ".join(filter(None, (row.get("sku"), labels[row["source"]]))) for row in error.items)
        status, released = storage.finish(job, "invalidated", f"巡检依据已失效（{items}）。请重新发起巡检。",
                                          invalid=error.items)
    except (sqlite3.Error, authority.AuthorityDenied, authority.AuthorityUnknown):
        # An uncertain database commit leaves the original durable run for a later scan.
        raise
    except Exception as error:
        add_trace_step(trace_id, "background_inspection", "failed", status="error",
                       error_code=type(error).__name__, evidence={"run_id": run_id})
        status, released = storage.finish(job, "failed", "后台巡检执行失败，请重新发起巡检。")
    if released is not None:
        add_trace_step(trace_id, "admission", "released", runtime_call_id=run_id, evidence={"released_ns": released})
    end_trace(trace_id, status)


def _lock_directory():
    path = database.sandbox_db_path()
    if path is None or storage.configured_model() is None:
        raise RuntimeError("配置隔离 SQLite 和 STOREPILOT_BACKGROUND_MODEL 后再启动执行进程")
    if not path.is_file():
        raise RuntimeError("请先初始化后台任务所在的 SQLite")
    database.validate_sealed_storage(path)
    directory = path.with_name(path.name + ".executor-locks")
    directory.mkdir(exist_ok=True)
    return directory


@contextmanager
def executor_lock(directory, run_id):
    # One SQLite file per run provides a portable, process-scoped OS lock.
    # Keep its pathname stable while executors are online, including after commit.
    with closing(sqlite3.connect(directory / run_id, timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            yield False
        else:
            yield True


def _attempt_trace(run_id, executor_id, generation):
    trace_id = start_trace(source="background_inspection", trace_id=new_trace_id())
    add_trace_step(trace_id, "background_inspection", "claim_attempt", runtime_call_id=run_id,
                   evidence={"executor_id": executor_id, "pid": os.getpid(), "observed_generation": generation})
    return trace_id


def _record_cleanup(trace_id, run_id, result):
    status, released_ns = result
    if released_ns is not None:
        add_trace_step(trace_id, "admission", "released", runtime_call_id=run_id,
                       evidence={"released_ns": released_ns})
    end_trace(trace_id, status)


_cleanup_warning_lock = Lock()
_next_cleanup_warning = 0.0


def _warn_cleanup_deferred():
    # Rate-limit only this process's diagnostic. Every scan still checks each lock.
    global _next_cleanup_warning
    now = monotonic()
    with _cleanup_warning_lock:
        if now < _next_cleanup_warning:
            return
        _next_cleanup_warning = now + 30.0
    logging.getLogger(__name__).warning("Background inspection cleanup deferred (execution lock busy)")


def sweep_cleanup(after=None, *, directory=None, executor_id=None):
    """Close one bounded page using original run locks and no business executor."""
    directory = _lock_directory() if directory is None else directory
    executor_id = executor_id or uuid4().hex
    cursor = None
    for run_id, generation, acquired_ns in storage.cleanup_page(after):
        cursor = (acquired_ns, run_id)
        with executor_lock(directory, run_id) as acquired:
            if not acquired:
                _warn_cleanup_deferred()
                continue
            trace_id = _attempt_trace(run_id, executor_id, generation)
            try:
                result = storage.cleanup_run(run_id, executor_id, trace_id)
            except sqlite3.IntegrityError:
                # This candidate rolled back. Leave its original state for a later sweep.
                add_trace_step(trace_id, "background_inspection", "cleanup_rejected", status="error",
                               error_code="cleanup_integrity", runtime_call_id=run_id)
                end_trace(trace_id, "cleanup_deferred")
                continue
            if result is None:
                end_trace(trace_id, "no_longer_pending")
            else:
                _record_cleanup(trace_id, run_id, result)
    return cursor


class _InspectionBudget(TeamBudget):
    def __init__(self, reporter):
        super().__init__(model_limit=2)
        self.reporter = reporter
        self.run_deadline = health.monotonic_ns() + 90 * health.SECOND

    def reserve(self, kind, *, keep=0):
        if not super().reserve(kind, keep=keep):
            return False
        seconds = 30 if kind == "model" else 10
        self.reporter.update("busy", step_deadline_ns=health.monotonic_ns() + seconds * health.SECOND,
                             run_deadline_ns=self.run_deadline)
        return True


def _run_one(page, directory, executor_id, provider, reporter, contended):
    cursor = None
    for run_id, generation, acquired_ns in page:
        cursor = (acquired_ns, run_id)
        trace_id = None if run_id in contended else _attempt_trace(run_id, executor_id, generation)
        with executor_lock(directory, run_id) as acquired:
            if not acquired:
                if trace_id:
                    add_trace_step(trace_id, "background_inspection", "lock_busy", runtime_call_id=run_id)
                    end_trace(trace_id, "skipped")
                    contended.add(run_id)
                continue
            trace_id = trace_id or _attempt_trace(run_id, executor_id, generation)
            contended.discard(run_id)
            job = storage.claim(run_id, executor_id, trace_id, execution_only=True)
            if job is None:
                add_trace_step(trace_id, "background_inspection", "no_longer_pending", runtime_call_id=run_id)
                end_trace(trace_id, "skipped")
                continue
            add_trace_step(trace_id, "background_inspection", "claimed", runtime_call_id=run_id,
                           evidence={"executor_id": executor_id, "pid": os.getpid(), "generation": job["generation"]})
            now = health.monotonic_ns()
            reporter.update("busy", step_deadline_ns=now + 10 * health.SECOND,
                            run_deadline_ns=now + 90 * health.SECOND)
            execute({**job, "_health_reporter": reporter}, provider)
            return True, cursor
    return False, cursor


def serve(*, on_poll=None, worker_id=None):
    directory = _lock_directory()
    executor_id = worker_id or uuid4().hex
    provider = ProviderFactory.create()
    model = storage.configured_model()
    contended = set()
    reporter = health.Reporter(executor_id)
    cursor = None
    cleanup_cursor = None
    next_cleanup = 0
    scans = {}
    backoff = 1
    try:
        while True:
            try:
                page = storage.pending_page(cursor, execution_only=True)
                if on_poll is not None:
                    on_poll()
                reporter.update("ready")
                now = health.monotonic_ns()
                if now >= next_cleanup:
                    cleanup_cursor = sweep_cleanup(cleanup_cursor, directory=directory, executor_id=executor_id)
                    next_cleanup = now + health.SECOND
                ran, cursor = _run_one(page, directory, executor_id, provider, reporter, contended)
                if ran:
                    reporter.update("ready")
                progressed = inspection_subscriptions.consume(model, scan=scans)
                if not ran and progressed:
                    ran, cursor = _run_one(storage.pending_page(cursor, execution_only=True), directory, executor_id,
                                           provider, reporter, contended)
                    if ran:
                        reporter.update("ready")
                backoff = 1
            except (sqlite3.Error, OSError, ValueError) as error:
                reporter.update("degraded")
                trace_id = start_trace(source="background_inspection_storage")
                add_trace_step(trace_id, "background_inspection", "storage_unavailable", status="error",
                               error_code=type(error).__name__)
                end_trace(trace_id, "degraded")
                sleep(backoff)
                backoff = min(backoff * 2, 8)
                continue
            if not (ran or progressed):
                sleep(0.2)
    finally:
        reporter.update("stopping")


if __name__ == "__main__":
    serve()
