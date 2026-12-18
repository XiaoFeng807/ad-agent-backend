"""Read-only proof of the inputs consumed by the inspection adapter.

Use the admitted scope, never a target or date supplied by a checkpoint.
All queries use the executor's current guarded transaction.
"""

import json

from backend.database import listing_operations as listing, order_sales, orders, product_documents


class Unavailable(Exception):
    """The selected input cannot be established under the current read grants."""


def _facts(conn, user_id, target):
    row = listing._source(conn, user_id, target, kind="facts")
    if row is None:
        return None
    facts = json.loads(row["facts"])
    references = {}
    for fact in facts:
        if "original" in fact:
            reference = product_documents.fact_source(conn, user_id, listing._key(target), fact["original"])
            if reference is None or fact["fact_id"] in references:
                raise Unavailable
            references[fact["fact_id"]] = reference
    result = dict(source=listing.SOURCE, target=target, version=row["version"], facts=facts)
    if references:
        result["original_sources"] = references
    if required := listing._source(conn, user_id, target, kind="required_facts"):
        result["required_fields"] = json.loads(required["fields"])
    return result


def _sales(conn, user_id, target, windows):
    key = listing._key(target)
    if conn.execute("SELECT 1 FROM order_sales_pending WHERE shop_id=? AND marketplace_id=? AND sku=?", key).fetchone():
        raise Unavailable
    # Check the actual order source before loading either its series or saved quantities.
    head = conn.execute("""SELECT source FROM listing_order_sales_snapshots
        WHERE shop_id=? AND marketplace_id=? AND sku=? ORDER BY version DESC LIMIT 1""", key).fetchone()
    source = head["source"] if head else None
    if head and not orders.has_access(conn, user_id, source, key[0]):
        raise Unavailable
    snapshot = listing._current_order_sales(conn, target) if head else None
    result = dict(source=listing.SOURCE, target=target)
    if head:
        if snapshot is None or snapshot["source"] != source:
            raise Unavailable
        series = listing._order_series(target, snapshot)
        if series is None:
            raise Unavailable
        result.update(order_snapshot=listing._order_snapshot(snapshot), version=snapshot["version"])
    else:
        row = listing._source(conn, user_id, target, kind="sales")
        series = json.loads(row["series"]) if row is not None else {}
        result["version"] = row["version"] if row is not None else None
    unresolved = order_sales.unresolved_days(conn, user_id, target, source, snapshot=snapshot)
    a, b, c, d = map(listing._date, windows)
    baseline = listing._window(series, a, b, unresolved)
    current = listing._window(series, c, d, unresolved)
    first, last = baseline["units"], current["units"]
    delta = last - first if first is not None and last is not None else None
    change = round(delta * 100 / first, 6) if first and delta is not None else None
    return dict(result, baseline=baseline, current=current, units_delta=delta,
                units_change_pct=change, conversion_rate=None)


def expected_digest(conn, job, step, tool):
    """None means the step is not a domain input (e.g. an opaque storage checkpoint)."""
    spec = job["spec"]
    if "publication" in spec:
        # validate() just matched the complete authoritative projection to this same digest.
        return spec["input_digest"] if step == "publication_inputs" else None
    if tool is None:
        return None
    targets = [{k: row[k] for k in listing._TARGET_KEYS} for row in spec["candidates"]
               if step == f"{row['sku']}/{tool}"]
    if len(targets) != 1:
        raise Unavailable
    target, user_id = targets[0], job["user_id"]
    if tool == "get_listing_sales":
        expected = _sales(conn, user_id, target, spec["windows"])
    elif tool == "get_listing_facts":
        expected = _facts(conn, user_id, target)
    elif tool == "get_listing_current":
        row = listing._source(conn, user_id, target, kind="listing")
        if row is None:
            raise Unavailable
        expected = dict(source=listing.SOURCE, target=target, version=row["version"], title=row["title"],
                        bullets=json.loads(row["bullets"]), price_cents=row["price_cents"],
                        inventory_units=row["inventory_units"])
    else:
        raise Unavailable
    return listing._digest(expected)
