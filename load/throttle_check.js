// Step 26: 30 s at 20 requests/s against the real stage throttle (10 requests/s, burst 20),
// to show API Gateway rejecting the excess with 429s before any Lambda runs (DECISIONS
// 2026-11-25, "Slice 4 step list"). Run it after the throttle is put back: its 429s also
// prove the restore worked. 600 requests sent; about 320 should get through (the burst of 20,
// then about 10/s).
//
//   k6 run -e API_URL=... -e TOKEN=... -e RUN=<date>_<sha>_throttle_check \
//     -e GIT_SHA=<sha> -e NEON=warm load/throttle_check.js

import http from 'k6/http';
import { check } from 'k6';
import exec from 'k6/execution';
import { ANSWERABLE, SUMMARY_TREND_STATS, requireEnv, retrieve, summaryHandler } from './lib.js';

const TOTAL = 600;

// A 429 is the expected answer here, so it doesn't count as a failed request.
http.setResponseCallback(http.expectedStatuses(200, 429));

export const options = {
  scenarios: {
    throttle_check: {
      executor: 'constant-arrival-rate',
      rate: 20,
      timeUnit: '1s',
      duration: '30s',
      preAllocatedVUs: 20,
      maxVUs: 100,
    },
  },
  summaryTrendStats: SUMMARY_TREND_STATS,
  thresholds: {
    'http_reqs{status:429}': ['count>0'], // the throttle is on
    'http_reqs{status:200}': ['count>0'], // and lets the allowed rate through
    http_req_failed: ['rate==0'], // nothing but 200s and 429s
    checks: ['rate==1'],
  },
};

export function setup() {
  requireEnv();
}

export default function () {
  const i = exec.scenario.iterationInTest;
  if (i >= TOTAL) return;
  const res = retrieve(ANSWERABLE[i % ANSWERABLE.length].question);
  check(res, { 'status is 200 or 429': (r) => r.status === 200 || r.status === 429 });
}

export const handleSummary = summaryHandler('throttle_check');
