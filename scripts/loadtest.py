"""Step 24: the load-test tenant in production, and tokens for k6
(docs/runbooks/load-test.md has the order and the results).

The tenant gets tenant A's 12 FDA guidances (eval/golden/corpus.json) through the real ingest
path: the deployed API registers each one, the PDF goes to its presigned S3 URL, and the
deployed worker indexes it. Rerunning is safe: the external ids are the corpus ids, so a
document that's already registered is reported, not uploaded again, and one whose upload
never happened gets a fresh upload URL. A `failed` document stays failed: the same bytes
return the same version (UNIQUE (doc_id, sha256)), and a deleted external id can't be
registered again. Fix the cause (its last_error), then use a new LOADTEST_TENANT.

    export PYTHONPATH=services AWS_PROFILE=ragdp AWS_REGION=us-east-2
    uv run python scripts/eval_corpus.py fetch           # the PDFs, hash-checked
    uv run python scripts/loadtest.py ingest --api-url "$API_URL"
    export TOKEN=$(uv run python scripts/loadtest.py token)   # 15 minutes

--api-url can also come from LOAD_API_URL. JWT_ISSUER comes from .env.
Costs: Titan embeddings for 448 pages, about $0.02.

Step 26: after each k6 run (load/*.js), `report` adds what k6 can't see to its results file:
peak Lambda concurrency, cold starts, API Gateway's counts, the step 25 metrics, and the
run's cost. Read-only, a few minutes after the run (CloudWatch lags):

    uv run python scripts/loadtest.py report load/results/<run>.json --api-url "$API_URL"
"""

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import boto3
from deployed_api import TERMINAL, Api, jwt_issuer, mint_token, signing_key, upload, watch
from dotenv import load_dotenv
from issuer import ACCOUNT_ID

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "eval" / "golden" / "corpus.json"
CORPUS_DIR = ROOT / "eval" / "corpus"

# A fixed tenant, so every load run queries the same corpus. Generated once (uuid4); nothing
# else uses it. Every document is level 1, so the tokens are level 1 too (least privilege).
LOADTEST_TENANT = uuid.UUID("c98bf2d7-f2a9-407c-9bbb-6498b96b3767")
ROLE_LEVEL = 1
INGEST_SCOPES = ("documents:read", "documents:write")
QUERY_SCOPES = ("retrieve", "query")


def corpus() -> list[tuple[dict[str, Any], bytes]]:
    """(manifest entry, PDF bytes) for each document. Refuses a missing or changed file, so
    the load tenant always holds exactly the corpus the eval measured, and a document above
    the tokens' level, which the API would refuse halfway through the run."""
    out = []
    for entry in json.loads(MANIFEST.read_text())["documents"]:
        if entry["min_role_level"] > ROLE_LEVEL:
            sys.exit(f"loadtest.py: {entry['external_id']} is above level {ROLE_LEVEL}")
        path = CORPUS_DIR / entry["filename"]
        if not path.exists():
            sys.exit(f"loadtest.py: {path} is missing: run scripts/eval_corpus.py fetch")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            sys.exit(f"loadtest.py: {path} doesn't match the manifest's sha256")
        out.append((entry, data))
    return out


def cmd_ingest(args: argparse.Namespace) -> int:
    api = Api(
        args.api_url,
        LOADTEST_TENANT,
        subject="loadtest",
        scopes=INGEST_SCOPES,
        role_level=ROLE_LEVEL,
    )
    # Upload everything first: the worker takes 2 at a time, so the queue does the pacing.
    pending = []
    results: list[dict[str, Any]] = []
    for entry, data in corpus():
        reg = api.register(data, entry["external_id"], entry["filename"], entry["min_role_level"])
        row = {"external_id": entry["external_id"], "doc_id": reg["doc_id"]}
        if reg["upload"] is not None:
            pending.append((row, reg["version"], upload(reg, data)))
            print(f"{entry['external_id']}: uploaded v{reg['version']}", file=sys.stderr)
        elif reg["status"] in TERMINAL:
            results.append(row | {"status": reg["status"], "already": True})
        else:
            # Uploaded by an earlier run and still being indexed. The upload time isn't
            # known, so seen_at_s counts from now and isn't upload-to-indexed.
            pending.append((row | {"uploaded_earlier": True}, reg["version"], time.time()))
    for row, version, uploaded_at in pending:
        result = watch(api, row["doc_id"], version, uploaded_at, args.limit)
        results.append(row | result)
        print(f"{row['external_id']}: {result['status']} {result['seen_at_s']}", file=sys.stderr)
    print(json.dumps(results, indent=1, default=str))
    not_indexed = [r["external_id"] for r in results if r["status"] != "indexed"]
    if not_indexed:
        print(
            f"loadtest.py: not indexed: {not_indexed}. A failed document stays failed on a"
            " rerun: see this script's docstring.",
            file=sys.stderr,
        )
        return 1
    return 0


def cmd_token(_: argparse.Namespace) -> int:
    issuer_url = jwt_issuer()
    token = mint_token(
        signing_key(),
        issuer_url,
        LOADTEST_TENANT,
        subject="loadtest",
        scopes=QUERY_SCOPES,
        role_level=ROLE_LEVEL,
    )
    print(token)
    return 0


# Step 26: what k6 can't see, read from CloudWatch for one run's window, and the run's cost.
API_FUNCTION = "ragdp-api"
API_STAGE = "$default"
# us-east-2 list prices, 2026-11 (x86_64, which the API runs on).
LAMBDA_USD_PER_GB_S = 0.0000166667
LAMBDA_USD_PER_REQUEST = 0.20 / 1_000_000
HTTP_API_USD_PER_REQUEST = 1.00 / 1_000_000
TITAN_USD_PER_TOKEN = 0.02 / 1_000_000
CHARS_PER_TOKEN = 4  # the API doesn't return Titan's token count, so this is an estimate
# Assumed: Cohere doesn't publish rerank-v5.0-fast's price per search. This is Rerank 3.5's
# list price ($2 per 1,000 searches). Check it against the Cohere bill.
COHERE_USD_PER_SEARCH = 0.002


def window(start_iso: str, end_iso: str) -> tuple[datetime, datetime]:
    """The run's window widened to whole minutes, since CloudWatch's finest standard
    resolution is one minute. Runs are started at least 90 s apart, so windows don't overlap."""
    start = datetime.fromisoformat(start_iso.replace("Z", "+00:00")).replace(
        second=0, microsecond=0
    )
    end = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
    if end.second or end.microsecond:
        end = end.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return start, end


def k6_count(summary: dict[str, Any], metric: str) -> float:
    """A k6 counter's total, 0 if the run never added to it."""
    m = summary["metrics"].get(metric)
    return float(m["values"]["count"]) if m else 0.0


def run_cost(summary: dict[str, Any], cw: dict[str, Any], memory_mb: int) -> dict[str, Any]:
    """The run's cost by part, and per 1,000 successful requests. Neon is on the free plan,
    so the database costs $0 here (its limits are what step 28 and the 100x note are about)."""
    if "http_reqs{status:200}" in summary["metrics"]:
        ok_requests = k6_count(summary, "http_reqs{status:200}")
    else:
        # Not every script tags 200s as a submetric: requests minus failed ones.
        failed = summary["metrics"]["http_req_failed"]["values"]["passes"]
        ok_requests = k6_count(summary, "http_reqs") - failed
    # query_mix counts the searches Cohere actually ran (uncached 200s whose reranker wasn't
    # skipped). Step 26's first run predates that counter; none of its answers had a skipped
    # reranker (DECISIONS 2026-11-28), so its uncached count is the same number.
    searches = "cohere_searches" if "cohere_searches" in summary["metrics"] else "uncached_requests"
    parts = {
        "lambda": cw["lambda_billed_ms"] / 1000 * memory_mb / 1024 * LAMBDA_USD_PER_GB_S
        + cw["lambda_invocations"] * LAMBDA_USD_PER_REQUEST,
        "api_gateway": cw["api_count"] * HTTP_API_USD_PER_REQUEST,
        "titan_estimate": k6_count(summary, "embedded_chars")
        / CHARS_PER_TOKEN
        * TITAN_USD_PER_TOKEN,
        "llm": k6_count(summary, "llm_cost_usd"),
        "cohere_assumed": k6_count(summary, searches) * COHERE_USD_PER_SEARCH,
        "neon": 0.0,
    }
    total = sum(parts.values())
    return {
        "usd": {k: round(v, 6) for k, v in parts.items()},
        "total_usd": round(total, 6),
        "ok_requests": int(ok_requests),
        "usd_per_1000_requests": round(total / ok_requests * 1000, 4) if ok_requests else None,
    }


def _metric(name: str, namespace: str, stat: str, dims: dict[str, str], period: int) -> dict:
    query_id = "m" + hashlib.sha256(f"{namespace}{name}{stat}{dims}".encode()).hexdigest()[:12]
    return {
        "Id": query_id,
        "Label": f"{name}{dims}:{stat}",
        "MetricStat": {
            "Metric": {
                "Namespace": namespace,
                "MetricName": name,
                "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()],
            },
            "Period": period,
            "Stat": stat,
        },
    }


def cloudwatch_numbers(api_id: str, start: datetime, end: datetime) -> dict[str, Any]:
    """Lambda, API Gateway and the step 25 EMF metrics for the window, plus cold starts and
    billed time from the Lambda REPORT lines (Logs Insights). Read-only."""
    whole = int((end - start).total_seconds())  # one datapoint for the whole window
    fn = {"FunctionName": API_FUNCTION}
    api = {"ApiId": api_id, "Stage": API_STAGE}
    queries = {
        "lambda_peak_concurrency": _metric("ConcurrentExecutions", "AWS/Lambda", "Maximum", fn, 60),
        "lambda_throttles": _metric("Throttles", "AWS/Lambda", "Sum", fn, whole),
        "lambda_errors": _metric("Errors", "AWS/Lambda", "Sum", fn, whole),
        "lambda_duration_p95_ms": _metric("Duration", "AWS/Lambda", "p95", fn, whole),
        "api_count": _metric("Count", "AWS/ApiGateway", "Sum", api, whole),
        "api_4xx": _metric("4xx", "AWS/ApiGateway", "Sum", api, whole),
        "api_5xx": _metric("5xx", "AWS/ApiGateway", "Sum", api, whole),
        "api_latency_p95_ms": _metric("Latency", "AWS/ApiGateway", "p95", api, whole),
        "cache_hit_rate": _metric("CacheHit", "ragdp", "Average", {"Route": "query"}, whole),
    }
    for route in ("retrieve", "query"):
        for stat in ("p50", "p95", "p99", "SampleCount"):
            queries[f"emf_latency_{route}_{stat}"] = _metric(
                "Latency", "ragdp", stat, {"Route": route}, whole
            )
        queries[f"emf_fault_rate_{route}"] = _metric(
            "Fault", "ragdp", "Average", {"Route": route}, whole
        )
    cw = boto3.client("cloudwatch")
    by_id = {q["Id"]: key for key, q in queries.items()}
    out: dict[str, Any] = {}
    resp = cw.get_metric_data(
        MetricDataQueries=list(queries.values()), StartTime=start, EndTime=end
    )
    if resp.get("NextToken"):
        sys.exit("loadtest.py: GetMetricData returned more than one page")
    for r in resp["MetricDataResults"]:
        key = by_id[r["Id"]]
        if r["StatusCode"] != "Complete":
            sys.exit(f"loadtest.py: CloudWatch returned {r['StatusCode']} for {key}")
        values = r["Values"]
        if key == "lambda_peak_concurrency":
            out[key] = max(values) if values else None  # the highest per-minute maximum
        elif len(values) > 1:
            # CloudWatch rounds an older StartTime down (to 5 minutes after 3 hours), so the
            # window splits and a slice may belong to the next run. Refuse instead of guessing.
            sys.exit(f"loadtest.py: {key} came back as {len(values)} datapoints, not one")
        else:
            out[key] = values[0] if values else None

    logs = boto3.client("logs")
    query_id = logs.start_query(
        logGroupName=f"/aws/lambda/{API_FUNCTION}",
        startTime=int(start.timestamp()),
        endTime=int(end.timestamp()),
        queryString='filter @type = "REPORT" | stats count(*) as invocations,'
        " count(@initDuration) as cold_starts, max(@initDuration) as max_init_ms,"
        " sum(@billedDuration) as billed_ms",
    )["queryId"]
    while True:
        res = logs.get_query_results(queryId=query_id)
        if res["status"] in ("Complete", "Failed", "Cancelled", "Timeout"):
            break
        time.sleep(1)
    if res["status"] != "Complete":
        sys.exit(f"loadtest.py: Logs Insights query ended {res['status']}")
    # No REPORT lines in the window gives no rows at all, not a row of zeros.
    row = {f["field"]: float(f["value"]) for f in res["results"][0]} if res["results"] else {}
    out["lambda_invocations"] = row.get("invocations", 0.0)
    out["lambda_cold_starts"] = row.get("cold_starts", 0.0)
    out["lambda_max_init_ms"] = row.get("max_init_ms")
    out["lambda_billed_ms"] = row.get("billed_ms", 0.0)
    return out


def check_caught_up(summary: dict[str, Any], cw: dict[str, Any]) -> None:
    """Refuses numbers CloudWatch is still filling in. API Gateway's Count lagged by minutes
    in step 26 (339, then 575, then 600), and a short count would understate the cost."""
    sent = k6_count(summary, "http_reqs")
    if (cw["api_count"] or 0) < sent:
        sys.exit(
            f"loadtest.py: API Gateway counts {cw['api_count']} of k6's {sent:.0f} requests:"
            " CloudWatch hasn't caught up. Run report again in a few minutes."
        )
    if sent and not cw["lambda_invocations"]:
        sys.exit("loadtest.py: no Lambda REPORT lines in the window yet; try again later")


def api_id_from_url(api_url: str) -> str:
    """The HTTP API's id from its default endpoint, https://<id>.execute-api.<region>..."""
    host = urlparse(api_url).hostname or ""
    if ".execute-api." not in host:
        sys.exit(f"loadtest.py: {api_url!r} isn't an https://<id>.execute-api... URL")
    return host.split(".")[0]


def cmd_report(args: argparse.Namespace) -> int:
    path = Path(args.results)
    summary = json.loads(path.read_text())
    start, end = window(summary["meta"]["start"], summary["meta"]["end"])
    api_id = api_id_from_url(args.api_url)
    # Like issuer.py: an empty CloudWatch in the wrong account would read as a free run.
    account = boto3.client("sts").get_caller_identity()["Account"]
    if account != ACCOUNT_ID:
        sys.exit(f"loadtest.py: signed in to account {account}, not {ACCOUNT_ID}")
    memory_mb = boto3.client("lambda").get_function_configuration(FunctionName=API_FUNCTION)[
        "MemorySize"
    ]
    cw = cloudwatch_numbers(api_id, start, end)
    check_caught_up(summary, cw)
    summary["cloudwatch"] = {
        "window": [start.isoformat(), end.isoformat()],
        "api_memory_mb": memory_mb,
    } | cw
    summary["cost"] = run_cost(summary, cw, memory_mb)
    path.write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps({"cloudwatch": summary["cloudwatch"], "cost": summary["cost"]}, indent=1))
    return 0


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("ingest", help="register, upload and index the corpus as the tenant")
    p.add_argument("--api-url", default=os.environ.get("LOAD_API_URL"))
    p.add_argument("--limit", type=float, default=1800, help="seconds to watch each document")
    sub.add_parser("token", help="print a 15-minute retrieve/query token for the tenant")
    p = sub.add_parser("report", help="add CloudWatch numbers and cost to a k6 results file")
    p.add_argument("results", help="load/results/<run>.json, written by the k6 script")
    p.add_argument("--api-url", default=os.environ.get("LOAD_API_URL"))
    args = parser.parse_args()
    if args.command == "report":
        if not args.api_url:
            sys.exit("loadtest.py: --api-url (or LOAD_API_URL) is required")
        return cmd_report(args)
    if args.command == "ingest":
        if not args.api_url:
            sys.exit("loadtest.py: --api-url (or LOAD_API_URL) is required")
        return cmd_ingest(args)
    return cmd_token(args)


if __name__ == "__main__":
    sys.exit(main())
