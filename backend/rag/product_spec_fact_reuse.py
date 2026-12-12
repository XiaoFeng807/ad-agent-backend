"""Reuse a committed, unambiguous numeric specification after checking its original row."""

import json
import re
import unicodedata

from backend.database import product_documents as store
from backend.rag import product_evidence as rag


_LIMIT = 64
_MAX_DOCUMENTS = 128
_MAX_BYTES = 256 * 1024
_LOCATOR = ("chunk_id", "document_id", "location", "start_offset", "end_offset")
_UNITS = {
    "mm": "mm", "毫米": "mm", "cm": "cm", "厘米": "cm", "m": "m", "米": "m",
    "g": "g", "克": "g", "kg": "kg", "千克": "kg", "ml": "ml", "毫升": "ml",
    "l": "l", "升": "l", "°": "°", "度": "°",
}
_LABEL = re.compile(r"[\u4e00-\u9fff]{1,32}(?:宽度|厚度|深度|长度|高度|直径|重量|容量|容积|角度)")
_QUESTION = re.compile(r"(?P<label>[\u4e00-\u9fff]{2,36}?)(?:(?:是|为|有)?多少(?P<unit>[a-z°\u4e00-\u9fff]*)|呢)")
_NUMBER = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,8})?")


def bucket(group_id, view_id):
    if group_id is not None:
        return "group:" + group_id
    if isinstance(view_id, str) and 0 < len(view_id) <= 64:
        return "view:" + view_id
    return None


def _fold(text):
    return unicodedata.normalize("NFKC", text).strip().lower()


def _label(text):
    text = re.sub(r"的(?=(?:横向)?宽度|厚度|深度|长度|高度|直径|重量|容量|容积|角度)", "", _fold(text))
    return text.replace("横向宽度", "宽度")


def _question(query):
    text = re.sub(r"^换(?:个|一种)问法[,，]\s*", "", _fold(query)).rstrip("?")
    match = _QUESTION.fullmatch(text)
    if not match:
        return None
    key = _label(match["label"])
    unit = match["unit"]
    if _LABEL.fullmatch(key) and (not unit or unit in _UNITS):
        return key, _UNITS.get(unit)
    return None


def _row(quote):
    fields = tuple(_fold(column) for column in quote.split("\t"))
    return fields if len(fields) == 5 and all(fields) else None


def _eligible(row, unit):
    name, value, source_unit, condition, description = row
    # The note must only restate the label. Do not drop a qualifier from a free-text note.
    note = _label(description.replace("边缘", "缘"))
    if condition != "通用":
        return "spec_is_conditional"
    if note != _label(name.replace("边缘", "缘")) or not _NUMBER.fullmatch(value):
        return "spec_is_not_literal"
    if source_unit not in _UNITS or (unit and _UNITS[source_unit] != unit):
        return "unit_mismatch"
    return None


def _rules_empty(release):
    if not release:
        return False
    rules = json.loads(release["evidence_rules"])
    return rules == [] or rules == {"legacy": [], "facts": []}


def proposal(result, query):
    """Only a fully supported, single-source committed answer seeds a receipt."""
    asked = _question(query)
    checks = result.get("fact_checks", [])
    sources = result["evidence"]
    if (asked is None or result["status"] != "supported" or result.get("admission") != "candidate_selection"
            or len(checks) != 1 or checks[0]["status"] != "verified" or len(sources) != 1):
        return None
    citation = sources[0]
    locator = {key: citation[key] for key in _LOCATOR}
    if checks[0]["claims"] != [{"source": locator, "requires": []}] or not citation["location"].startswith("row:"):
        return None
    row = _row(citation["quote"])
    if row and _label(row[0]) == asked[0] and not _eligible(row, asked[1]):
        return {**locator, "topic": asked[0], "version": result["version"], "quote": citation["quote"]}
    return None


def remember(conn, user_id, bucket_id, scope, receipt):
    if not _rules_empty(store.active_spec_release(conn, user_id, scope)):
        return
    conn.execute(
        """INSERT OR REPLACE INTO product_spec_fact_receipts
           (user_id, bucket, shop_id, marketplace_id, sku, topic, version, chunk_id, document_id,
            location, start_offset, end_offset, quote) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (user_id, bucket_id, *scope, receipt["topic"], receipt["version"],
         *(receipt[key] for key in _LOCATOR), receipt["quote"]),
    )
    conn.execute(
        """DELETE FROM product_spec_fact_receipts WHERE user_id=? AND id<=COALESCE((
           SELECT id FROM product_spec_fact_receipts WHERE user_id=? ORDER BY id DESC LIMIT 1 OFFSET ?), 0)""",
        (user_id, user_id, _LIMIT),
    )


def _source(conn, user_id, scope, receipt):
    row = store.scoped_chunk(conn, user_id, receipt["chunk_id"])
    if (not row or tuple(row[key] for key in store.SCOPE_KEYS) != scope
            or row["kind"] != "specs" or row["strategy"] != "structured"
            or row["version"] != receipt["version"] or row["document_id"] != receipt["document_id"]):
        return None
    start, end = receipt["start_offset"], receipt["end_offset"]
    if (not 0 <= start < end <= len(row["original"]) or (row["start_offset"], row["end_offset"]) != (start, end)
            or row["original"][start:end] != row["content"] or row["content"] != receipt["quote"]):
        return None
    for region in json.loads(row["regions"]):
        if (region["location"], region["start_offset"], region["end_offset"]) == (receipt["location"], start, end):
            ref = (row["document_id"], region["location"])
            return rag._citation({ref: (row, {**region, "complete": True})}, ref)
    return None


def still_valid(conn, user_id, scope, receipt):
    release = store.active_spec_release(conn, user_id, scope)
    return (_rules_empty(release) and release["fingerprint"] == receipt["fingerprint"]
            and _source(conn, user_id, scope, receipt) is not None)


def _uniqueness(conn, release, topic, locator):
    inventory = conn.execute(
        """SELECT id, kind, length(CAST(original AS BLOB)) AS bytes FROM product_documents
           WHERE release_id=? LIMIT ?""", (release["id"], _MAX_DOCUMENTS + 1),
    ).fetchall()
    if len(inventory) > _MAX_DOCUMENTS or sum(doc["bytes"] for doc in inventory) > _MAX_BYTES:
        return "release_too_large"
    if any(doc["kind"] != "specs" for doc in inventory):
        return "release_contains_prose"
    matching = []
    neutral_topic = topic.replace("边缘", "缘")
    for doc in conn.execute("SELECT document_id, original FROM product_documents WHERE release_id=?", (release["id"],)):
        for region in rag.source_regions("specs", doc["original"]):
            row = _row(doc["original"][region["start_offset"]:region["end_offset"]])
            if not row:
                return "unreadable_release_row"
            if any(neutral_topic in _label(text.replace("边缘", "缘")) for text in (row[0], row[4])):
                matching.append((doc["document_id"], region["location"]))
    if matching == [(locator["document_id"], locator["location"])]:
        return None
    return "competing_rows"


def lookup(conn, user_id, bucket_id, scope, query):
    asked = _question(query)
    if asked is None:
        return None, "outside_literal_question"
    topic, unit = asked
    receipt = conn.execute(
        """SELECT * FROM product_spec_fact_receipts
           WHERE user_id=? AND bucket=? AND shop_id=? AND marketplace_id=? AND sku=? AND topic=?""",
        (user_id, bucket_id, *scope, topic),
    ).fetchone()
    if receipt is None:
        return None, "no_committed_receipt"
    release = store.active_spec_release(conn, user_id, scope)
    if not release or release["version"] != receipt["version"]:
        return None, "release_changed"
    try:
        if not _rules_empty(release):
            return None, "configured_admission"
        citation = _source(conn, user_id, scope, receipt)
        row = _row(citation["quote"]) if citation else None
        if not row or _label(row[0]) != topic:
            return None, "receipt_source_mismatch"
        reason = _uniqueness(conn, release, topic, receipt) or _eligible(row, unit)
        if reason:
            return None, reason
    except ValueError:
        return None, "unreadable_release_row"
    source = {key: citation[key] for key in _LOCATOR}
    result = {"status": "supported", "reason": None, "version": receipt["version"],
              "evidence": [citation], "admission": "candidate_selection",
              "fact_checks": [{"id": 1, "clauses": [1], "question": query.rstrip("？?"),
                               "status": "verified", "reason": None, "chunk_ids": [receipt["chunk_id"]],
                               "proposed_chunk_ids": [], "claims": [{"source": source, "requires": []}]}],
              "reused_spec_fact": {**dict(receipt), "fingerprint": release["fingerprint"]}}
    return result, "verified_current_literal"
