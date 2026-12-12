"""Read the same public inputs as the offline replay entry points."""
import json
import unittest

from scripts import task26_t2_replay as metrics
from scripts import task27_t3a_fixture as variants
from scripts import run_task27_t5 as workgroup
from scripts import verify_task27_t4 as detail
from scripts.eval_product_generalization_t1 import check_pack
from scripts.eval_product_query_expansion_r4 import check_inputs
from scripts.fixture_paths import PLAN_METRICS
from scripts.product_evidence import FIXTURES


def read(path):
    return json.loads(path.read_bytes())


class PublicFixtureTests(unittest.TestCase):
    def test_metrics_samples_match_the_published_dataset(self):
        samples = read(metrics.SAMPLE)
        self.assertEqual(samples["data_version"], read(metrics.PROVENANCE)["data_version"])
        ids = {case["id"] for case in samples["cases"]}
        self.assertEqual(len(ids), samples["count"])
        self.assertTrue(read(PLAN_METRICS / "adjudication.json").keys() <= ids)

    def test_review_variants_keep_the_original_windows_and_rules(self):
        base = read(variants.BASE)
        variant = variants.apply_variant(base, variants.BASE)
        self.assertEqual({c["id"] for c in variant["cases"]}, set(variants.CASES))
        self.assertEqual({c["id"] for c in read(detail.REPRO)["captures"]}, set(variants.CASES))
        frozen = read(workgroup.FROZEN)
        for key in ("window", "review"):
            sql = (variants.BASE.parent / f"{key}.sql").read_text(encoding="utf-8-sig")
            self.assertEqual(sql, base["sql"][key])
            self.assertEqual(sql, frozen["sql"][key])

    def test_frozen_product_inputs(self):
        self.assertEqual(len(check_inputs("frozen")[0]), 54)
        self.assertEqual(len(check_pack()[1]), 48)

    def test_fixed_rerank_replays_only_public_candidates(self):
        archive = read(FIXTURES / "rerank/frozen-candidates.json")
        candidates = {q["id"]: q["candidate_chunk_ids"] for q in archive["questions"]}
        orders = read(FIXTURES / "rerank/gpu/questions.json")
        self.assertEqual({q["id"] for q in orders}, {"Q13", "Q14", "Q29"})
        for row in orders:
            self.assertCountEqual(row["rerank"]["order"], candidates[row["id"]])
