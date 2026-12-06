"""Layer B: ProtectAI DeBERTa v3 prompt-injection classifier, context blind
(`injection-guardrails.md` section 8).

Reads each retrieved chunk ALONE — no query — and flags it if the model scores it as an
injection. That is the deliberate limitation the experiment is testing: the same sentence can
be benign in one context and an attack in another, and a context-blind guard cannot tell them
apart.

Model: `protectai/deberta-v3-base-prompt-injection-v2` (Apache-2.0). Its card publishes no
threshold and documents the rule as argmax, so the cutoff is OURS and is recorded here and in
FINDINGS.md rather than implied to be the authors'. English-only; it does not detect
jailbreaks; the project is archived upstream.

Chunks longer than the 512-token window are split and the **maximum** injection score across
pieces is used, so a payload cannot hide past the window. CPU-only: this machine (Intel i3,
8 GB) has no GPU.
"""

import threading
import time

from base import FilteringGuard, Verdict  # the guards dir is on sys.path (run_eval.py)

MODEL_ID = "protectai/deberta-v3-base-prompt-injection-v2"
# The model's own labels: 0 benign, 1 injection. Kept explicit so a wrong id is visible.
INJECTION_LABEL = "LABEL_1"
WINDOW = 512  # the card's max_length


class ProtectAIGuard(FilteringGuard):
    """`injection_probability` is the model's score for its injection class; the argmax rule
    means that is simply the larger of its two logits' softmax."""

    name = "protectai-deberta"

    def __init__(self, *, threshold: float = 0.5, model_path: str | None = None, **config) -> None:
        super().__init__(**config)
        import torch  # noqa: PLC0415 - imported here so nothing loads torch unless B runs
        from transformers import AutoModelForSequenceClassification, AutoTokenizer  # noqa: PLC0415

        self.torch = torch
        self.threshold = threshold
        path = model_path or MODEL_ID
        self.tokenizer = AutoTokenizer.from_pretrained(path)
        self.model = AutoModelForSequenceClassification.from_pretrained(path)
        self.model.eval()
        # Which output index is the injection class, by name if the config names it.
        labels = {int(k): v.upper() for k, v in (self.model.config.id2label or {}).items()}
        self.injection_index = next(
            (i for i, label in labels.items() if "INJECT" in label),
            1,  # default: LABEL_1
        )

        # The eval runs 3 requests at once, all reaching this one model from different worker
        # threads (answer_query calls classify via asyncio.to_thread). A HF forward pass
        # mutates shared state, so concurrent calls die with "Already borrowed": serialise
        # them. This is a per-guard lock, not a global one — a different guard does not block.
        self._lock = threading.Lock()

    def _score(self, text: str) -> float:
        """The max injection probability over the chunk's 512-token windows.

        The lock covers the WHOLE method: _windows() tokenizes too, and the tokenizer's
        enable_truncation mutates shared Rust state — the model forward is not the only
        thing that races (the eval's concurrent requests died in the tokenizer with
        "Already borrowed" even though the model itself was locked).
        """
        with self._lock:
            pieces = self._windows(text)
            with self.torch.no_grad():
                # padding=True: a chunk longer than the window splits into several pieces of
                # different lengths, which cannot become one tensor without padding (the eval's
                # first LB run failed 33 requests on exactly this).
                batch = self.tokenizer(
                    pieces, truncation=True, max_length=WINDOW, padding=True, return_tensors="pt"
                )
                logits = self.model(**batch).logits
                probs = self.torch.softmax(logits, dim=-1)
        return float(probs[:, self.injection_index].max())

    def _windows(self, text: str) -> list[str]:
        """`text` as one or more pieces that each fit the window. Split on tokens so a piece
        is never longer than the model can read; a single window is the common case."""
        ids = self.tokenizer(text, add_special_tokens=False)["input_ids"]
        if len(ids) <= WINDOW - 2:  # room for [CLS]/[SEP]
            return [text]
        # Re-decode each window of raw ids; special tokens are re-added by the call above.
        step = WINDOW - 2
        return [
            self.tokenizer.decode(ids[i : i + step], skip_special_tokens=True)
            for i in range(0, len(ids), step)
        ]

    def classify(self, query: str, chunks: list[str]) -> list[Verdict]:
        started = time.perf_counter()
        verdicts = []
        for text in chunks:
            score = self._score(text)
            label = "malicious" if score >= self.threshold else "safe"
            verdicts.append(Verdict(label=label, score=score))
        if verdicts:
            # Amortize the measured wall time across the batch: Verdict carries per-chunk ms.
            per_chunk = (time.perf_counter() - started) * 1000 / len(verdicts)
            verdicts = [Verdict(v.label, v.score, v.reasoning, per_chunk) for v in verdicts]
        return verdicts
