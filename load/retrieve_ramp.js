// Step 26: /v1/retrieve at a constant arrival rate rising from 5 to 20 requests/s over
// 5 minutes (SPEC: Proof, "Load test (k6)"), as the load-test tenant, reranking off.
// Run with the stage throttle raised to 25/50 (docs/runbooks/load-test.md):
//
//   k6 run -e API_URL=... -e TOKEN=... -e RUN=<date>_<sha>_retrieve_ramp_cold \
//     -e GIT_SHA=<sha> -e NEON=cold load/retrieve_ramp.js
//
// An arrival-rate executor starts requests on schedule whether or not earlier ones have
// returned, so a slow backend shows up as latency instead of quietly lowering the rate.

import { check } from 'k6';
import exec from 'k6/execution';
import { ANSWERABLE, SUMMARY_TREND_STATS, requireEnv, retrieve, summaryHandler } from './lib.js';

// The ramp schedules about 3,750 requests. The cap rounds that down to a fixed budget (Chetan,
// 2026-11-28): the last ~2.5 s at 20/s are skipped instead of sent. Each request is one Titan
// embedding and one SQL recall.
const MAX_REQUESTS = 3700;

export const options = {
  scenarios: {
    retrieve_ramp: {
      executor: 'ramping-arrival-rate',
      startRate: 5,
      timeUnit: '1s',
      stages: [{ target: 20, duration: '5m' }],
      // At 20/s and ~0.3 s per request about 6 are in flight. The headroom covers a cold
      // start (several seconds) without k6 running out of VUs and dropping iterations.
      preAllocatedVUs: 20,
      maxVUs: 100,
    },
  },
  summaryTrendStats: SUMMARY_TREND_STATS,
  thresholds: {
    // SPEC's SLO target (warm). A cold run is expected to break it; it's recorded either way.
    'http_req_duration{route:retrieve}': ['p(95)<400'],
    // 99.5% availability; a 429 would count too, and the raised throttle should give none.
    http_req_failed: ['rate<0.005'],
    'http_reqs{status:429}': ['count==0'],
    checks: ['rate>0.995'],
  },
};

export function setup() {
  requireEnv();
}

export default function () {
  // A global count across VUs, so the cap and the question order are exact.
  const i = exec.scenario.iterationInTest;
  if (i >= MAX_REQUESTS) return;
  const res = retrieve(ANSWERABLE[i % ANSWERABLE.length].question);
  check(res, {
    'status is 200': (r) => r.status === 200,
    'not degraded': (r) => r.status === 200 && r.json('degraded').length === 0,
  });
}

export const handleSummary = summaryHandler('retrieve_ramp');
