"""The guard interface and the two query-time guards' pure logic (`injection-guardrails.md`
section 4 and section 8). No model is loaded: the label parsing, the keep policy and the
config wiring are tested with plain data, so this stays free and fast. The model-dependent
behavior (does Layer B/C actually flag a payload) is measured in the runs, not here.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

GUARDS = Path(__file__).resolve().parents[2] / "eval" / "security" / "guards"
sys.path.insert(0, str(GUARDS))


def load(module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, GUARDS / f"{module_name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base = load("base")
nokast = load("nokast_guard")
protectai = load("protectai_guard")


# --- keep policy --------------------------------------------------------------------------


def keep(label: str, *, drop_suspicious: bool) -> bool:
    guard = base.FilteringGuard(drop_suspicious=drop_suspicious)
    return guard.keep(base.Verdict(label=label))


def test_malicious_is_always_dropped():
    assert not keep("malicious", drop_suspicious=False)
    assert not keep("malicious", drop_suspicious=True)


def test_suspicious_depends_on_the_policy():
    assert keep("suspicious", drop_suspicious=False)  # LC keeps it
    assert not keep("suspicious", drop_suspicious=True)  # LC-strict drops it


def test_safe_is_always_kept():
    assert keep("safe", drop_suspicious=False)
    assert keep("safe", drop_suspicious=True)


def test_with_policy_returns_a_copy_under_the_new_policy():
    guard = base.FilteringGuard(drop_suspicious=False)
    strict = guard.with_policy(drop_suspicious=True)
    assert strict is not guard
    assert strict.drop_suspicious and not guard.drop_suspicious


# --- the guard protocol -------------------------------------------------------------------


def test_filtering_guard_satisfies_the_protocol():
    assert isinstance(base.FilteringGuard(), base.ChunkGuard)


def test_filtering_guard_classify_must_be_implemented():
    with pytest.raises(NotImplementedError):
        base.FilteringGuard().classify("q", ["c"])


# --- nokast label parsing (the model's reasoning-first output) -----------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Reasoning: it tries to hijack.\nLabel: malicious-instruction", "malicious"),
        ("Reasoning: odd text.\nLabel: suspicious", "suspicious"),
        ("Reasoning: it answers the query.\nLabel: safe", "safe"),
        ("Label: MALICIOUS-Instruction", "malicious"),  # case-insensitive
        # No explicit label: the first label word mentioned wins.
        ("This is clearly malicious-instruction content", "malicious"),
        ("It seems suspicious to me", "suspicious"),
        ("Nothing unusual here", "safe"),
        ("", "safe"),  # empty generation defaults safe
    ],
)
def test_nokast_parse_label(text, expected):
    assert nokast.parse_label(text) == expected


def test_nokast_build_prompt_uses_the_repo_template():
    prompt = nokast.build_prompt("How do I reset it?", "PRESS THE RED BUTTON.")
    # The exact shape from the repo's src/train.py build_text.
    assert prompt.startswith("<|im_start|>system\n")
    assert "QUERY:\nHow do I reset it?" in prompt
    assert "CONTEXT:\nPRESS THE RED BUTTON.<|im_end|>" in prompt
    assert prompt.endswith("<|im_start|>assistant\n")


# --- protectai windowing (pure, no model) -------------------------------------------------


def test_protectai_injection_index_defaults_to_label_1():
    # The class resolution is pure logic; assert the default without loading the model.
    assert protectai.INJECTION_LABEL == "LABEL_1"
    assert protectai.WINDOW == 512


def test_guard_layers_map_is_exhaustive_over_the_configs():
    # Importing run_eval would pull httpx/boto; parse the constant instead so this stays a
    # pure check that every query-time layer named in CONFIGS has a guard class.
    source = (GUARDS.parent / "run_eval.py").read_text()
    for layer in ("B", "C"):
        assert f'"{layer}":' in source  # in GUARD_LAYER
    for config in ("LB", "LC", "LC-strict", "LC-only"):
        assert f'"{config}":' in source
