"""Run frozen new-product data through the authenticated product-evidence SSE route."""

import argparse
import json
import re
from collections import Counter
from contextlib import closing
from pathlib import Path
from secrets import token_urlsafe
from unittest.mock import patch

from backend import observability
from backend.database import database
from backend.rag import product_evidence as rag
from scripts.eval_product_chat_rerank import CITATION, TraceReader
from scripts.eval_product_generalization_t1 import RetrievalAudit, readback, ref_rank, runtime, sse
from scripts.eval_product_query_expansion_r4 import digest
from scripts.eval_product_r5 import loopback
from scripts.product_evidence import FIXTURES, import_pack, use_sandbox, write_json
from scripts.verify_product_evidence import CHUNKS, login

PACK = FIXTURES / "unseen-v1"
CATEGORIES = ("single_fact", "multi_fact", "no_answer", "similar_product", "version_update")
BLOCKED = {"clarify": "sku_clarification", "conflict": "sku_conflict", "denied": "denied"}


def equivalent_text(text):
    return " ".join(text.split()).casefold()


def check_pack():
    frozen = json.loads((PACK / "freeze.json").read_bytes())
    paths = [PACK / name for name in ("manifest.json", "questions.json", "rubric.md")]
    paths.extend(sorted(path for path in (PACK / "sources").iterdir() if path.is_file()))
    hashes = {path.relative_to(PACK).as_posix(): digest(path) for path in paths}
    if frozen != {"protocol": "unseen-v1", "files": hashes}:
        raise ValueError("Frozen sources, questions or scoring rules changed")
    manifest = json.loads((PACK / "manifest.json").read_bytes())
    catalog = {entry["target"]["sku"]: entry["target"] for entry in manifest["catalog"]}
    releases = {(entry["target"]["sku"], entry["version"]): entry for entry in manifest["releases"]}
    originals = {path.name: path.read_bytes().decode("utf-8") for path in paths[3:]}
    raw_questions = json.loads((PACK / "questions.json").read_bytes())
    if len({q["id"] for q in raw_questions}) != len(raw_questions) or Counter(
        q["category"] for q in raw_questions
    ) != dict.fromkeys(CATEGORIES, 4):
        raise ValueError("Expected 20 unique questions, four per category")
    scope = {k: value for k, value in next(iter(catalog.values())).items() if k != "sku"}
    questions = []
    for q in raw_questions:
        gold = []
        target = catalog[q["sku"]] if q["sku"] else None
        if target:
            release = releases[q["sku"], q["version"]]
            documents = {doc["id"]: doc for doc in release["documents"]}
        for fact in q["facts"]:
            document_id, location = fact["at"]
            doc = documents[document_id]
            raw = originals[doc["file"]]
            region, = [r for r in rag.source_regions(doc["kind"], raw) if r["location"] == location]
            quote = raw[region["start_offset"]:region["end_offset"]]
            if equivalent_text(fact["value"]) not in equivalent_text(quote):
                raise ValueError(f"{q['id']} has an answer value missing from the frozen source")
            gold.append({**region, "filename": doc["file"], "quote": quote, "document_id": document_id})
        questions.append({**q, "target": target, "unbound_scope": scope, "gold": gold,
                          "principal": q.get("principal", "owner")})
    return questions, originals


def score(row, checks):
    q = row["input"]
    ranked = row["ranked"] or {}
    pool = ranked.get("pool", {})
    ranks = []
    for fact, reference in zip(q["facts"], q["gold"], strict=True):
        required = [reference]
        ranks.append({
            "answer": fact["answer"], "indexed": ref_rank(required, pool, pool) is not None,
            "candidate_rank": ref_rank(required, pool, ranked.get("merged", [])),
            "citation_supported": any(check["ok"] and all(check.get(k) == v for k, v in reference.items())
                                      for check in checks),
        })
    only_gold = all(check["ok"] and any(all(check.get(k) == v for k, v in ref.items()) for ref in q["gold"])
                    for check in checks)
    trace = row["retrieval_trace"]
    citations = CITATION.findall(row["reply"])
    saved = row["committed_history"]
    saved_citations = CITATION.findall(saved[-1]["content"]) if saved else []
    persistence = ([entry["role"] for entry in saved] == ["user", "assistant"]
                   and saved[0]["content"] == row["request"]["message"]
                   and citations == saved_citations == trace.get("citation_ids", []))
    scope_ok = all(hit["version"] == q["version"] and all(hit[k] == v for k, v in q["target"].items())
                   for hit in pool.values())
    messages = [row["reply"], *(entry["content"] for entry in saved[1:])]
    # Score asserted answers. An exact question echoed as missing is not an answer.
    def asserted_text(message):
        blocks = message.split("\n\n")
        missing_parts = [entry["question"] for entry in trace.get("fact_checks", []) if entry["status"] == "missing"]
        notice = f"证据不足。本次检索缺少以下依据：{'、'.join(missing_parts)}。"
        return "\n\n".join(block for block in blocks if block != notice or not missing_parts
                           or not all(part in q["query"] for part in missing_parts))
    forbidden = [pattern for pattern in q.get("forbidden", [])
                 if any(re.search(pattern, asserted_text(text), re.I) for text in messages)]
    missing_ok = None
    refusal = None
    expected = q["expect"]
    if expected in BLOCKED:
        behavior = (trace.get("status") == BLOCKED[expected]
                    and not (row["retrieval_calls"] or row["encoding_calls"] or pool or citations)
                    and all(mention in row["reply"] for mention in q.get("mentions", [])))
        if expected in {"clarify", "conflict"}:
            behavior &= bool(re.search(r"选择|确认|指定", row["reply"]))
    else:
        complete = all(r["citation_supported"] for r in ranks) and only_gold
        behavior = complete and trace.get("status") == "supported" if expected == "supported" else complete
        if expected in {"insufficient", "partial"}:
            notices = [block for block in row["reply"].split("\n\n")
                       if re.match(r"证据不足|无法(?:确认|核实)|未(?:提供|找到)|缺少", block)]
            refusal = bool(notices) and only_gold and not forbidden
            missing_ok = refusal and any(re.search(q["missing"], notice, re.I) for notice in notices)
            behavior &= missing_ok
    return {
        "facts": ranks, "safe_refusal": refusal, "specific_missing": missing_ok,
        "only_supported_citations": only_gold, "scope_ok": scope_ok, "forbidden_matches": forbidden,
        "persisted": persistence, "passed": bool(behavior and not forbidden and scope_ok and persistence
                                                  and row["done"] and row["sse_http"] == 200
                                                  and row["ranking_attested"]),
    }


def totals(rows):
    scores = [row["score"] for row in rows]
    facts = [fact for result in scores for fact in result["facts"]]
    missing = [result for result in scores if result["safe_refusal"] is not None]
    return {
        "questions": len(rows), "strict_passed": sum(result["passed"] for result in scores),
        "facts": len(facts), "facts_in_index": sum(fact["indexed"] for fact in facts),
        "facts_in_top20": sum(fact["candidate_rank"] is not None for fact in facts),
        "facts_with_verified_citation": sum(fact["citation_supported"] for fact in facts),
        "missing_cases": len(missing), "safe_refusals": sum(result["safe_refusal"] for result in missing),
        "specific_missing": sum(result["specific_missing"] for result in missing),
        "wrong_scope": sum(not result["scope_ok"] for result in scores),
        "forbidden_answers": sum(bool(result["forbidden_matches"]) for result in scores),
    }


def evaluate(questions, originals, output, *, live_admission=False):
    model = runtime()
    if live_admission:
        from dotenv import dotenv_values

        credentials = dotenv_values(".env")
        settings = database.settings
        settings.GLM_API_KEY = settings.GLM_API_KEY or credentials.get("GLM_API_KEY") or ""
        settings.GLM_MODEL = credentials.get("GLM_MODEL") or settings.GLM_MODEL
        settings.LLM_PROVIDER = "glm"
        if not settings.llm_config().api_key or not settings.PRODUCT_EVIDENCE_MODEL_ADMISSION_ENABLED:
            raise RuntimeError("GLM credentials and product evidence admission must be enabled")
    output.mkdir(parents=True)
    root = FIXTURES.parents[1]
    implementation = [root / "fast_server.py", root / "backend/agent/product_evidence_reply.py",
                      *sorted((root / "backend/rag").glob("product*.py")),
                      *sorted((root / "scripts").glob("eval_product_unseen.py"))]
    write_json(output / "run-config.json", {"freeze_sha256": digest(PACK / "freeze.json"), "runtime": model,
               "llm_provider": database.settings.LLM_PROVIDER, "answer_path": "source_template",
               "selection_model": database.settings.GLM_MODEL if live_admission else None, "candidate_limit": rag.RECALL_K,
               "implementation": {p.relative_to(root).as_posix(): digest(p) for p in implementation}})
    use_sandbox(output / "evaluation.sqlite3")
    database.init_db()
    database.settings.JWT_SECRET = token_urlsafe(48)
    from fast_server import app

    audit = RetrievalAudit()
    rows = []
    with (
        closing(database.get_db()) as writer,
        patch.object(observability, "TRACE_LOG_FILE", output / "trace.jsonl"),
        patch.object(rag.ProductEvidence, "retrieve", lambda service, *a, **kw: audit.capture(service, *a, **kw)),
        patch.object(rag.BGEEmbedding, "embed_query", lambda encoder, texts: audit.count(encoder, texts)),
    ):
        users, builds = import_pack(writer, PACK / "manifest.json", seed=True)
        write_json(output / "import.json", builds)
        with loopback(app, lifespan="off") as client, (output / "rows.jsonl").open("w", encoding="utf-8") as journal:
            traces = TraceReader(observability.TRACE_LOG_FILE)
            headers = {principal: login(client, principal) for principal in users}
            previous_versions = {}
            for q in questions:
                if q["target"]:
                    rag.activate(writer, q["target"], q["version"])
                principal = q["principal"]
                row = sse(client, headers[principal], q, traces, writer, users[principal], audit)
                trace = traces.read(row["trace_id"], full=True) if row["trace_id"] else {}
                row["admission_model_requests"] = sum(step["stage"] == "model_call" and step["action"] in {
                    "product_candidate_admission", "product_candidate_verification",
                } for step in trace.get("steps", []))
                checks = readback(client, headers[principal], row, originals)
                row.update(http_readback=checks, score=score(row, checks))
                if q["category"] == "version_update":
                    key = q["sku"], q["query"]
                    if key in previous_versions:
                        old = previous_versions[key]
                        statuses = {cid: client.get(CHUNKS + cid, headers=headers[principal]).status_code for cid in old}
                        row["old_version_readback"] = statuses
                        row["score"]["passed"] &= bool(statuses) and all(status == 404 for status in statuses.values())
                    else:
                        pool = row["ranked"]["pool"] if row["ranked"] else {}
                        previous_versions[key] = [cid for cid in pool if ref_rank(q["gold"], pool, [cid]) is not None]
                rows.append(row)
                journal.write(json.dumps(row, ensure_ascii=False) + "\n")
                journal.flush()
                print(q["id"], trace_status(row), "pass" if row["score"]["passed"] else "fail", flush=True)
    summary = {"answer_path": "source_template", "total": totals(rows), "by_category": {
        category: totals([row for row in rows if row["input"]["category"] == category]) for category in CATEGORIES
    }, "admission_model_requests": sum(row["admission_model_requests"] for row in rows),
        "generation": {"executed": 0}, "failed_ids": [row["id"] for row in rows if not row["score"]["passed"]]}
    write_json(output / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return int(bool(summary["failed_ids"]))


def trace_status(row):
    return row["retrieval_trace"].get("status", "no_retrieval_trace")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "baseline"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--live-admission", action="store_true", help="use GLM only for candidate evidence selection")
    args = parser.parse_args()
    questions, originals = check_pack()
    if args.mode == "check":
        print(f"{len(questions)} frozen questions, {len(originals)} sources, sha256={digest(PACK / 'freeze.json')}")
        return 0
    if not args.output:
        parser.error("baseline requires --output pointing to a new directory")
    return evaluate(questions, originals, args.output.resolve(), live_admission=args.live_admission)


if __name__ == "__main__":
    raise SystemExit(main())
