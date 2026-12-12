"""Repository paths for offline checks. Compute them from the script, not fixture depth."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
PRODUCT_EVIDENCE = FIXTURES / "product_evidence"
PLAN_METRICS = FIXTURES / "plan_metrics"
CRITEO_PROVENANCE = PLAN_METRICS / "criteo-provenance.json"
AD_REVIEW = FIXTURES / "ad_review"
