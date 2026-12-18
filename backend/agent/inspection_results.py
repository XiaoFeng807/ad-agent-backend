"""Domain evidence checks. No task transitions, database writes or model calls here."""

from fractions import Fraction

from backend.agent import listing_inspection
from backend.agent.listing_run import CURRENT, FACTS, SALES
from backend.database import listing_operations as listings
from backend.database.listing_evidence import complete_sales, missing_report_dates, publication_report_basis


def _sales_issue(sales):
    if sales is None:
        return "evidence_incomplete"
    windows = [sales["baseline"], sales["current"]]
    if any(w.get("unresolved_days") or any(listings.sale_fact_state(day) == "unresolved" for day in w["days"])
           for w in windows):
        return "unresolved_order"
    if not complete_sales(sales):
        return "coverage_missing"
    return None


def _publication(spec, inputs, evidence, proof):
    target = spec["publication"]["target"]
    sku = target["sku"]
    sales, report, listing = (inputs[key] for key in ("sales", "report", "listing"))
    threshold, version = inputs["threshold_pct"], inputs["document_version"]
    may_propose = spec.get("allow_listing_proposal", True)
    if (evidence["target"] != target or listing["target"] != target or sales["target"] != target
            or evidence["metrics"] != sales or evidence["listing"] != listing
            or evidence["publication_report"] != report or evidence["active_document_version"] != version
            or proof["threshold_pct"] != threshold or proof["allow_proposal"] is not may_propose
            or evidence["publication"]["input_sha256"] != spec["input_digest"]):
        return "evidence_incomplete"
    issue = _sales_issue(sales)
    if issue == "unresolved_order":
        return issue
    first, second = sales["baseline"]["units"], sales["current"]["units"]
    if threshold is None or (first == 0 and may_propose):
        return "incomplete_review"
    if issue:
        return issue
    if not publication_report_basis(report, None):
        return "report_missing" if missing_report_dates(report) else "incomplete_review"
    if not may_propose:
        return "inspection_verified"
    if Fraction(100 * (first - second), first) < Fraction(str(threshold)):
        return "no_action_verified"

    facts = inputs["facts"]
    if not facts or facts["target"] != target or not version:
        return "unverified_facts"
    sources = facts.get("original_sources", {})
    grounded = [item for item in facts["facts"] if item["options"]
                and (sources.get(item["fact_id"]) or {}).get("release") == version]
    ids = [item["fact_id"] for item in grounded]
    if len(set(ids)) != len(ids) or len(ids) < 5 or proof.get("grounded") != ids:
        return "unverified_facts"
    expected = listing_inspection.coverage_inputs({
        sku: {CURRENT: {"result": listing}, FACTS: {"result": {**facts, "facts": grounded}}}})
    check = proof.get("check")
    if not check or sku not in expected:
        return "incomplete_review"
    requested = [item["fact_id"] for item in expected[sku]["facts"]]
    if check["requested"] != requested:
        return "unverified_facts"
    omissions = proof["omissions"]
    if check["accepted"] is None or omissions is None:
        return "invalid_model_output" if check["attempts"] else "incomplete_review"
    if (check["accepted"] != check["attempts"] or check["accepted"] not in ((1, 2) if requested else (0,))
            or not isinstance(omissions, list) or len(set(omissions)) != len(omissions)
            or not set(omissions) <= set(requested)):
        return "invalid_model_output"
    if not omissions:
        return "no_action_verified"
    proposal = evidence.get("proposal")
    if (not proposal or proposal["target"] != target or proposal["original_version"] != listing["version"]
            or not set(omissions).intersection(item["fact_id"] for item in proposal["bullets"])
            or not all(item["fact_id"] in ids for item in proposal["bullets"])):
        return "evidence_incomplete"
    return "proposal_saved"


def _ordinary(spec, evidence):
    targets = [{k: item[k] for k in listings._TARGET_KEYS} for item in spec["candidates"]]
    products = evidence["products"]
    if (not targets or evidence["candidates"] != targets or len(products) != len(targets)
            or len({t["sku"] for t in targets}) != len(targets)):
        return "evidence_incomplete"
    issues = set()
    for target, product in zip(targets, products):
        if target["sku"] != product["sku"]:
            return "evidence_incomplete"
        rows = product["receipts"]
        for tool in (CURRENT, FACTS, SALES):
            receipt = rows.get(tool)
            expected = dict(target)
            if tool == SALES:
                expected.update(zip(listings._WINDOW_KEYS, spec["windows"]))
            if (not receipt or receipt["arguments"] != expected or receipt["source"] != tool
                    or receipt["status"] != "succeeded" or not receipt["artifact_id"]
                    or receipt["result"]["target"] != target):
                return "evidence_incomplete"
        if issue := _sales_issue(rows[SALES]["result"]):
            issues.add(issue)
        facts = rows[FACTS]["result"]
        statements = {item["fact_id"]: item["statement"] for item in facts["facts"]}
        findings = product["findings"]
        bullets = rows[CURRENT]["result"]["bullets"]
        if listings.missing_fact_fields(facts) or not statements:
            issues.add("unverified_facts")
        if not findings:
            issues.add("invalid_model_output")
            continue
        if len(bullets) != 5 or {item["bullet"] for item in findings} != set(range(1, 6)):
            return "incomplete_review"
        for item in findings:
            refs = item["fact_ids"]
            if (item["status"] not in ("supported", "conflict") or not refs or not set(refs) <= statements.keys()
                    or item["facts"] != {key: statements[key] for key in refs}
                    or item["page"] != bullets[item["bullet"] - 1]):
                issues.add("unverified_facts")
    priority = listing_inspection._priority(products)
    if priority != evidence["priority"] or priority["status"] in ("incomplete", "incomplete_sales"):
        issues.add("incomplete_review")
    for reason in ("unresolved_order", "invalid_model_output", "unverified_facts", "incomplete_review", "coverage_missing"):
        if reason in issues:
            return reason
    return "inspection_verified"


def verify(job, inputs, evidence):
    """Re-evaluate the structured evidence at the original commit fence, not the assistant's text."""
    spec = job["spec"]
    if not evidence or evidence.get("run_id") != job["run_id"] or evidence.get("windows") != spec["windows"]:
        return "evidence_incomplete"
    try:
        if inputs is None:
            return _ordinary(spec, evidence)
        proof = evidence.get("_inspection_proof") or {}
        if proof.get("v") != 1:
            return "legacy_unproven"
        return _publication(spec, inputs, evidence, proof)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, ArithmeticError):
        return "evidence_incomplete"
