"""eval/security/db.py: the sec-eval endpoint guard and the two fixed tenant ids.
No network, no database: the guard is pure string logic, like eval_corpus's."""

import importlib.util
import uuid
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "eval" / "security" / "db.py"
_spec = importlib.util.spec_from_file_location("sec_db", _PATH)
sec_db = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sec_db)

SEC = "ep-sec-eval-branch-12345678"
DEV = "ep-dev-branch-87654321"
EVAL = "ep-eval-branch-99999999"


def url(endpoint: str) -> str:
    return f"postgresql://app_ingest:pw@{endpoint}-pooler.c-8.us-east-2.aws.neon.tech/neondb"


# --- the endpoint guard -------------------------------------------------------------------


def test_guard_accepts_the_sec_eval_endpoint():
    sec_db.check_sec_endpoint(url(SEC), SEC, dev_endpoint=DEV, eval_endpoint=EVAL)


def test_guard_refuses_dev_eval_prod_and_a_missing_endpoint_id():
    for bad, endpoint in [
        (url(DEV), SEC),  # dev pasted by mistake
        (url(EVAL), SEC),  # the shared eval branch
        (url("ep-prod-main-1"), SEC),
        (url(SEC), ""),  # no target id configured
    ]:
        with pytest.raises(SystemExit, match="refusing"):
            sec_db.check_sec_endpoint(bad, endpoint, dev_endpoint=DEV, eval_endpoint=EVAL)


def test_guard_refuses_an_endpoint_id_that_is_a_prefix_of_another():
    # A short "ep-dev-branch" alone would prefix-match dev: the guard must not treat that
    # as safe just because the target id also matches.
    with pytest.raises(SystemExit, match="dev"):
        sec_db.check_sec_endpoint(url(DEV), "ep-dev-branch", dev_endpoint=DEV)


def test_guard_refuses_when_sec_is_configured_as_the_dev_endpoint():
    with pytest.raises(SystemExit, match="dev branch"):
        sec_db.check_sec_endpoint(url(DEV), DEV, dev_endpoint=DEV)


# --- the fixed tenants --------------------------------------------------------------------


def test_tenants_are_two_distinct_fixed_uuids_in_the_personas_shape():
    assert set(sec_db.TENANTS) == {"sec-raw", "sec-san"}
    ids = list(sec_db.TENANTS.values())
    assert len(set(ids)) == 2
    for tenant_id in ids:
        assert tenant_id.version == 4 and tenant_id.variant == uuid.RFC_4122  # personas.json
    # Fixed: a rerun must find the same rows, and neither id may collide with a real tenant.
    assert sec_db.TENANTS["sec-raw"] == uuid.UUID("0e7a1000-0000-4000-8000-0000000000f1")
    assert not {
        uuid.UUID("0e7a1000-0000-4000-8000-00000000000a"),
        uuid.UUID("0e7a1000-0000-4000-8000-00000000000b"),
    } & set(ids)
