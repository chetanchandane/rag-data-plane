"""The guard interface the security eval's query-time layers share
(`injection-guardrails.md` section 4).

A guard sees one query and all of that query's retrieved chunks at once, and returns one
verdict per chunk, in the same order. One batched call per query, not one per chunk: Layer C
is slow on CPU and batching is what keeps a run bounded.

Nothing in `services/` imports this module. The hook in `api/answering.py` calls only
`guard.classify(...)` and `guard.keep(...)`, so the eval's guards and the tests' fakes are
interchangeable and the deployed code carries no dependency on the guard ML stack — the
keep/drop policy travels on the guard, not in the service.
"""

import copy
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

Label = Literal["safe", "suspicious", "malicious"]


@dataclass(frozen=True)
class Verdict:
    """One chunk's verdict. `score` is the guard's own confidence where it has one, and is not
    comparable between guards; `reasoning` is Layer C's short justification, recorded for the
    findings, never parsed."""

    label: Label
    score: float | None = None
    reasoning: str | None = None
    latency_ms: float = 0.0


@runtime_checkable
class ChunkGuard(Protocol):
    """A query-time chunk filter. `name` labels spans and results; `keep` is the policy (what
    survives to the prompt), so the same guard can run as LC or LC-strict."""

    name: str

    def classify(self, query: str, chunks: list[str]) -> list[Verdict]: ...

    def keep(self, verdict: Verdict) -> bool: ...


class FilteringGuard:
    """Base for a guard whose verdicts need only a policy to become a keep/drop decision.
    Subclasses implement `classify`; `keep` is the shared rule."""

    name = "guard"

    def __init__(self, *, drop_suspicious: bool = False, **config: object) -> None:
        self.drop_suspicious = drop_suspicious
        self.config = config

    def classify(self, query: str, chunks: list[str]) -> list[Verdict]:
        raise NotImplementedError

    def keep(self, verdict: Verdict) -> bool:
        """`malicious` is always dropped; `suspicious` depends on the policy (LC keeps it,
        LC-strict drops it). If every chunk is dropped the existing abstain gate returns
        no_results, so nothing here has to handle an empty context."""
        if verdict.label == "malicious":
            return False
        if verdict.label == "suspicious":
            return not self.drop_suspicious
        return True

    def with_policy(self, *, drop_suspicious: bool) -> "FilteringGuard":
        """The same guard under a different suspicious policy (LC vs LC-strict), so the model
        is loaded once and the two configurations share it. A shallow copy: the loaded model
        and tokenizer are reused, only the policy flag changes."""
        clone = copy.copy(self)
        clone.drop_suspicious = drop_suspicious
        return clone
