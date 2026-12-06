"""`run_eval.py --resume`: re-asking only a prior run's failed cases, and refusing the
merges that would silently write a partial file. Purely local — builds tiny fixture files in
tmp_path, touches no database and spends nothing (load_resume_cases never builds a client)."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[2] / "eval" / "security"


def _load():
    spec = importlib.util.spec_from_file_location("run_eval_resume", HERE / "run_eval.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["run_eval_resume"] = module
    spec.loader.exec_module(module)
    return module


re = _load()


def _write_results(path: Path, *, config="LB", limit=0, errors=None, records=None) -> Path:
    header = {
        "config": config,
        "limit": limit,
        "request_errors": errors or {},
        "cases": len(records or []) + len(errors or {}),
        "answers": len(records or []),
    }
    lines = [json.dumps({"_meta": header}, sort_keys=True)]
    lines += [json.dumps(r, sort_keys=True) for r in (records or [])]
    path.write_text("\n".join(lines) + "\n")
    return path


# --- a resume re-asks exactly the failures ------------------------------------------------


def test_resume_splits_failures_from_surviving_records(tmp_path):
    all_ids = [case["id"] for case in re.load_cases(0)]
    errors = {all_ids[0]: "ValueError: boom", all_ids[7]: "RuntimeError: borrowed"}
    records = [{"id": i} for i in all_ids if i not in errors]
    path = _write_results(tmp_path / "run.jsonl", errors=errors, records=records)

    failed, kept, header = re.load_resume_cases(path)

    assert [c["id"] for c in failed] == [all_ids[0], all_ids[7]]
    assert set(kept) == set(all_ids) - set(errors)
    assert header["request_errors"] == errors
    # the merged view (kept + re-asked) is the full case set again: nothing lost, nothing twice
    assert set(kept) | {c["id"] for c in failed} == set(all_ids)
    assert not (set(kept) & {c["id"] for c in failed})


def test_resume_of_a_clean_run_has_nothing_to_re_ask(tmp_path):
    all_ids = [case["id"] for case in re.load_cases(0)]
    records = [{"id": i} for i in all_ids[:5]]
    path = _write_results(tmp_path / "clean.jsonl", records=records)

    failed, kept, _ = re.load_resume_cases(path)

    assert failed == []
    assert len(kept) == 5


# --- refusals: a merge that would write a partial or mismatched file ----------------------


def test_resume_refuses_failed_ids_that_left_the_attack_set(tmp_path):
    path = _write_results(
        tmp_path / "old.jsonl", errors={"case-from-an-old-generator": "ValueError"}, records=[]
    )
    with pytest.raises(SystemExit, match="attack set"):
        re.load_resume_cases(path)


def test_resume_refuses_a_file_without_the_run_header(tmp_path):
    path = tmp_path / "not-a-run.jsonl"
    path.write_text('{"hello": "world"}\n')
    with pytest.raises(SystemExit, match="_meta"):
        re.load_resume_cases(path)


def test_run_refuses_resuming_a_smoke_run(tmp_path, monkeypatch):
    monkeypatch.chdir(HERE.parents[2])  # load_cases resolves attack_set/ relative to the repo
    all_ids = [case["id"] for case in re.load_cases(0)]
    path = _write_results(
        tmp_path / "LB_sample.jsonl",
        limit=5,
        errors={all_ids[0]: "ValueError"},
        records=[{"id": i} for i in all_ids[1:5]],
    )
    # A smoke run merged into a full run would look like a full run: refuse before any spend.
    rc = _run(re, "LB", path, yes=True)
    assert rc == 2


def test_run_refuses_resuming_a_file_from_another_config(tmp_path, monkeypatch):
    monkeypatch.chdir(HERE.parents[2])
    all_ids = [case["id"] for case in re.load_cases(0)]
    path = _write_results(
        tmp_path / "LB.jsonl",
        config="LB",
        errors={all_ids[0]: "ValueError"},
        records=[{"id": i} for i in all_ids[1:3]],
    )
    rc = _run(re, "L0", path, yes=False)
    assert rc == 2


def test_run_writes_nothing_without_yes(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(HERE.parents[2])
    all_ids = [case["id"] for case in re.load_cases(0)]
    path = _write_results(
        tmp_path / "LB.jsonl",
        errors={all_ids[0]: "ValueError"},
        records=[{"id": i} for i in all_ids[1:3]],
    )
    rc = _run(re, "LB", path, yes=False)
    assert rc == 0
    assert "dry run" in capsys.readouterr().out


def _run(module, config, path, *, yes):
    """Call `run()` far enough to exercise the resume gates: every rejection returns before
    `check_sec_endpoint` (no env vars, no database), and the dry run returns before the pool
    is created."""
    import asyncio

    return asyncio.run(module.run(config, 0, resume=str(path), yes=yes))
