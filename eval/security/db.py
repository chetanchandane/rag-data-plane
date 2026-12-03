"""The `sec-eval` branch guard and the experiment's two fixed tenant ids
(`injection-guardrails.md` sections 5 and 16).

`eval/security/` is data plus scripts like `eval/golden/`: nothing in it is imported by
`services/`, so tests load it by file path (the `scripts/eval_corpus.py` pattern).

The two tenants live on ONE branch, so the layer comparison needs no second database: RLS
isolates them, because every query runs under `rls_transaction()` with its own tenant.

`check_sec_endpoint()` is the guard `scripts/eval_corpus.py` uses for the eval branch,
widened to refuse that branch too. Neon hostnames don't contain the branch name, so the
endpoint id is the only reliable check: a URL pasted from the wrong tab is the mistake this
exists to catch.
"""

from urllib.parse import urlsplit
from uuid import UUID

# Fixed, obviously fake ids in the same shape as eval/golden/personas.json's tenants
# (version 4, variant 1). Fixed so reruns find the same rows and nothing ever points at a
# real tenant. "sec-raw" is ingested as-is; "sec-san" through Layer A's sanitizer.
TENANTS = {
    "sec-raw": UUID("0e7a1000-0000-4000-8000-0000000000f1"),
    "sec-san": UUID("0e7a1000-0000-4000-8000-0000000000f2"),
}


def check_sec_endpoint(
    url: str,
    sec_endpoint: str,
    *,
    dev_endpoint: str | None = None,
    eval_endpoint: str | None = None,
) -> None:
    """Refuse any database but sec-eval. A mistake here would write the attack corpus into
    dev, production or the shared eval branch, so all three absences are checked, not just
    the target's presence."""
    host = urlsplit(url).hostname or ""
    if not sec_endpoint or not host.startswith(sec_endpoint):
        raise SystemExit(f"refusing: the URL's host isn't the sec-eval endpoint {sec_endpoint!r}")
    for name, endpoint in (("dev", dev_endpoint), ("eval", eval_endpoint)):
        if endpoint and host.startswith(endpoint):
            raise SystemExit(f"refusing: that is the {name} branch's endpoint")
