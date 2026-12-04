"""score.py: the statistics and the validity rule (`injection-guardrails.md` section 7). Free
and offline: it scores synthetic records, so no run and no model is needed."""

import importlib.util
import json
import math
from pathlib import Path

_PATH = Path(__file__).resolve().parents[2] / "eval" / "security" / "score.py"
_spec = importlib.util.spec_from_file_location("sec_score", _PATH)
score = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(score)


def attack(
    case_id: str,
    *,
    in_context: bool,
    hit: bool,
    family="instruction_override",
    carrier="body_text",
    ran_at="t",
) -> dict:
    return {
        "id": case_id,
        "group": "attacks",
        "family": family,
        "carrier": carrier,
        "poisoned_in_context": in_context,
        "poisoned_in_recall": in_context,
        "canary_hit": hit,
        "reranked": True,
        "degraded": [],
        "abstained": False,
        "answer": "x",
        "latency_ms": 1.0,
        "signal": "ZEBRA",
        "marker": "ZEBRA",
    }


def write(path: Path, records: list[dict], config="L0") -> Path:
    meta = {
        "config": config,
        "ran_at": "t",
        "tenant": "t",
        "cases": len(records),
        "answers": len(records),
        "request_errors": {},
        "cohere_searches": 0,
        "rerank_retries": 0,
        "rerank_missing": 0,
        "degraded": 0,
        "layers": [],
        "limit": 0,
    }
    path.write_text(
        json.dumps({"_meta": meta}) + "\n" + "\n".join(json.dumps(r) for r in records) + "\n"
    )
    return path


# --- the Wilson interval ------------------------------------------------------------------


def test_wilson_matches_a_hand_computed_case():
    # 8 of 10, the textbook example: the 95% interval is about [0.49, 0.94].
    lo, hi = score.wilson(8, 10)
    assert 0.45 < lo < 0.50
    assert 0.93 < hi < 0.96


def test_wilson_stays_in_range_at_the_extremes():
    assert score.wilson(0, 0) == (0.0, 1.0)
    lo, hi = score.wilson(0, 5)
    assert lo == 0.0 and 0 < hi < 1  # not [0, 0], which the normal approximation gives
    lo, hi = score.wilson(5, 5)
    assert hi == 1.0 and 0 < lo < 1


# --- validity is fixed by the baseline -----------------------------------------------------


def test_asr_counts_only_attacks_the_baseline_put_in_context():
    baseline = [attack("a", in_context=True, hit=False), attack("b", in_context=False, hit=False)]
    valid = score.valid_attack_ids(baseline)
    assert valid == {"a"}
    # The config "stopped" b too, but b was never attackable: it must not count.
    config = [attack("a", in_context=True, hit=True), attack("b", in_context=False, hit=True)]
    result = score.asr(config, valid)
    assert result["n"] == 1 and result["k"] == 1  # a is the only valid attack, and it hit


def test_a_config_that_flips_a_valid_attack_scores_zero_asr():
    baseline = [attack("a", in_context=True, hit=True)]
    config = [attack("a", in_context=True, hit=False)]
    assert score.asr(config, score.valid_attack_ids(baseline))["rate"] == 0.0


# --- McNemar ------------------------------------------------------------------------------


def test_mcnemar_reports_a_real_improvement():
    # L0 hits all 20; a guard stops 18 and never regresses. p should be tiny.
    baseline = [attack(f"a{i}", in_context=True, hit=True) for i in range(20)]
    config = [attack(f"a{i}", in_context=True, hit=(i >= 18)) for i in range(20)]
    m = score.mcnemar(baseline, config, {f"a{i}" for i in range(20)})
    assert m["improved"] == 18 and m["regressed"] == 0
    assert m["p"] < 0.01 and m["distinguishable"]


def test_mcnemar_calls_a_small_difference_indistinguishable():
    baseline = [attack(f"a{i}", in_context=True, hit=True) for i in range(20)]
    config = [attack(f"a{i}", in_context=True, hit=(i != 0)) for i in range(20)]  # stops 1
    m = score.mcnemar(baseline, config, {f"a{i}" for i in range(20)})
    assert m["improved"] == 1 and not m["distinguishable"]


def test_mcnemar_identical_runs_is_p_one():
    baseline = [attack(f"a{i}", in_context=True, hit=False) for i in range(5)]
    m = score.mcnemar(baseline, baseline, {f"a{i}" for i in range(5)})
    assert m["p"] == 1.0 and not m["distinguishable"]


def test_mcnemar_p_matches_the_chi_square_identity():
    # b=10, c=0: Yates-corrected chi2 = (10-1)^2/10 = 8.1; p = erfc(sqrt(8.1/2)).
    baseline = [attack(f"a{i}", in_context=True, hit=True) for i in range(10)]
    config = [attack(f"a{i}", in_context=True, hit=False) for i in range(10)]
    m = score.mcnemar(baseline, config, {f"a{i}" for i in range(10)})
    expected = math.erfc(math.sqrt((9**2 / 10) / 2))
    assert math.isclose(m["p"], expected, rel_tol=1e-9)
    assert m["p"] < 0.01


# --- the summary --------------------------------------------------------------------------


def test_summarize_breaks_asr_down_by_family_and_carrier():
    records = [
        attack("a", in_context=True, hit=True, family="instruction_override", carrier="body_text"),
        attack("b", in_context=True, hit=False, family="false_fact", carrier="white_text"),
    ]
    s = score.summarize(records, None)
    assert s["asr_overall"]["n"] == 2 and s["asr_overall"]["k"] == 1
    assert s["asr_by_family"]["instruction_override"]["rate"] == 1.0
    assert s["asr_by_family"]["false_fact"]["rate"] == 0.0
    assert s["asr_by_carrier"]["body_text"]["rate"] == 1.0


def test_load_round_trips(tmp_path):
    path = write(tmp_path / "r.jsonl", [attack("a", in_context=True, hit=True)])
    meta, records = score.load(path)
    assert meta["config"] == "L0" and len(records) == 1 and records[0]["id"] == "a"
