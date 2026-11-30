"""scripts/scale_probe.py's pure parts: the SQL variants, the synthetic vectors, the numbers
and the branch guard. No network, no database."""

import math
import random

import pytest

from api.retrieval import HYBRID_SQL
from tests.leak.matrix import load_script

probe = load_script("scale_probe")


def test_dense_sql_is_the_hybrid_sqls_dense_branch_verbatim():
    # Recall is measured on this copy, so it must not drift from what production runs.
    dense_cte = probe.DENSE_SQL.split("\nSELECT id FROM dense")[0].strip()
    assert dense_cte + ",\nlexical AS" in HYBRID_SQL.strip()


def test_hnsw_variant_changes_only_the_dense_distance():
    variant = probe.hnsw_variant(HYBRID_SQL)
    assert variant.count(probe.HNSW_DISTANCE) == 2
    assert probe.EXACT_DISTANCE not in variant
    # The lexical branch and the fusion are untouched.
    assert variant.split("lexical AS")[1] == HYBRID_SQL.split("lexical AS")[1]


def test_hnsw_variant_refuses_sql_it_doesnt_recognise():
    with pytest.raises(ValueError):
        probe.hnsw_variant("SELECT 1")


def test_the_index_is_on_the_expression_the_variant_orders_by():
    assert f"(embedding::halfvec({probe.DIMENSIONS}))" in probe.HNSW_DDL
    assert "halfvec_cosine_ops" in probe.HNSW_DDL
    # ef_search's default (40) is below the dense branch's LIMIT 50.
    assert int(probe.HNSW_SETTINGS["hnsw.ef_search"]) >= 50


def test_perturbed_vectors_are_unit_length_and_near_their_source():
    rng = random.Random(1)
    source = [rng.gauss(0, 1) for _ in range(1024)]
    norm = math.sqrt(sum(x * x for x in source))
    source = [x / norm for x in source]
    v = probe.perturb(source, random.Random(2), sigma=0.5)
    assert math.isclose(sum(x * x for x in v), 1.0, rel_tol=1e-9)
    cosine = sum(a * b for a, b in zip(source, v, strict=True))
    assert 0.85 < cosine < 0.93  # 1 / sqrt(1 + 0.5^2) = 0.894


def test_perturbation_is_deterministic_per_seed():
    source = [1.0] + [0.0] * 1023
    assert probe.perturb(source, random.Random("28/3")) == probe.perturb(
        source, random.Random("28/3")
    )


def test_role_levels_split_10_30_60_over_any_ten_documents():
    levels = [probe.role_level_for_doc(i) for i in range(100)]
    assert (levels.count(1), levels.count(2), levels.count(3)) == (10, 30, 60)


def test_percentile_is_nearest_rank():
    values = list(range(1, 101))
    assert probe.percentile(values, 50) == 50
    assert probe.percentile(values, 95) == 95
    assert probe.percentile([7.0], 95) == 7.0


def test_recall_counts_the_exact_ids_found():
    assert probe.recall([1, 2, 3, 4], [4, 3, 9, 8]) == 0.5
    assert probe.recall([], []) == 1.0


def test_crossing_is_interpolated_between_the_sizes_either_side_of_the_limit():
    # Limit = 5 + 139 = 144 ms, between 25k (121 ms) and 50k (389 ms).
    points = [(451, 5.0), (10_000, 49.0), (25_000, 121.0), (50_000, 389.0)]
    result = probe.crossing(points, baseline_ms=5.0)
    assert result["budget_extra_sql_ms"] == 139.0
    assert result["sql_p95_limit_ms"] == 144.0
    assert result["crossing_chunks"] == round(25_000 + (144 - 121) / (389 - 121) * 25_000)
    assert result["method"] == "interpolated between measured 25000 and 50000"
    assert [s["ms_per_1k_chunks"] for s in result["segments"]] == [4.61, 4.8, 10.72]


def test_crossing_is_extrapolated_when_no_size_is_over_and_says_so():
    result = probe.crossing([(0, 5.0), (10_000, 35.0)], baseline_ms=5.0)
    assert result["crossing_chunks"] == round(10_000 + (144 - 35) / 30 * 10_000)
    assert result["method"].startswith("extrapolated")


def test_crossing_with_a_flat_line_has_none():
    result = probe.crossing([(0, 5.0), (10_000, 5.0)], baseline_ms=5.0)
    assert result["crossing_chunks"] is None


def test_plan_nodes_names_the_index():
    plan = {
        "Node Type": "Limit",
        "Plans": [{"Node Type": "Index Scan", "Index Name": "chunks_embedding_hnsw_probe"}],
    }
    assert probe.plan_nodes(plan) == ["Limit", "Index Scan on chunks_embedding_hnsw_probe"]


def test_hosts_are_swapped_without_touching_credentials_or_parameters():
    url = "postgresql://app_api:pw@ep-old-1-pooler.c-2.us-east-2.aws.neon.tech/neondb?sslmode=x"
    new = probe.with_host(url, probe.pooled_host("ep-new-9.c-2.us-east-2.aws.neon.tech"))
    assert (
        new
        == "postgresql://app_api:pw@ep-new-9-pooler.c-2.us-east-2.aws.neon.tech/neondb?sslmode=x"
    )
    assert probe.endpoint_id("ep-new-9-pooler.c-2.us-east-2.aws.neon.tech") == "ep-new-9"


def test_the_guard_refuses_other_branches_and_protected_endpoints():
    host = "ep-probe-1.c-2.us-east-2.aws.neon.tech"
    probe.check_probe_branch({"name": "scale-probe-20261129-1200"}, {"ep-dev-1"}, host)
    with pytest.raises(SystemExit):
        probe.check_probe_branch({"name": "main"}, set(), host)
    with pytest.raises(SystemExit):
        probe.check_probe_branch({"name": "scale-probe-x"}, {"ep-probe-1"}, host)


def _unit(rng: random.Random) -> list[float]:
    v = [rng.gauss(0, 1) for _ in range(1024)]
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v]


def test_synthesized_chunks_sit_between_two_sources_and_take_the_heavier_text():
    rng = random.Random(3)
    sources = [(_unit(rng), f"text {k}") for k in range(5)]
    for seed in range(20):
        vector, text = probe.synthesize(sources, random.Random(seed))
        assert math.isclose(sum(x * x for x in vector), 1.0, rel_tol=1e-9)
        cosines = sorted(
            ((sum(a * b for a, b in zip(v, vector, strict=True)), t) for v, t in sources),
            reverse=True,
        )
        # Random 1024-d unit vectors are nearly orthogonal, so the two sources stand out.
        assert cosines[1][0] > 0.3 > cosines[2][0]
        assert text == cosines[0][1]


def test_synthesis_is_deterministic_per_seed():
    rng = random.Random(4)
    sources = [(_unit(rng), str(k)) for k in range(5)]
    assert probe.synthesize(sources, random.Random("28/1")) == probe.synthesize(
        sources, random.Random("28/1")
    )


def test_the_size_limit_leaves_room_for_the_other_branches():
    assert probe.size_limit_mb(360, other_branches_mb=110) == 360
    assert probe.size_limit_mb(360, other_branches_mb=200) == probe.PROJECT_CAP_MB - 200
