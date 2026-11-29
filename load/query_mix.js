// Step 26: /v1/query at 2 requests/s, 70% repeated questions (SPEC: Proof, "Load test (k6)"),
// as the load-test tenant. 500 requests (4 min 10 s): 350 repeats, 150 new questions.
//
//   k6 run -e API_URL=... -e TOKEN=... -e RUN=<date>_<sha>_query_mix_warm \
//     -e GIT_SHA=<sha> -e NEON=warm load/query_mix.js
//
// Every uncached answer costs one Titan embedding, one Cohere search and (unless it abstains)
// one or two LLM calls. Cache hits cost none of those.

import { check } from 'k6';
import exec from 'k6/execution';
import { Counter, Rate, Trend } from 'k6/metrics';
import { ANSWERABLE, SUMMARY_TREND_STATS, UNANSWERABLE, embeddedChars, post, requireEnv, summaryHandler } from './lib.js';

const RATE = 2; // requests/s
const TOTAL = 500;

// The repeats: the first 10 answerable questions the baseline (eval/results/
// 2026-11-25_ce7f4b49934f.json) answered cleanly: not abstained, not degraded, primary
// citation OK. Only validated, non-degraded answers are cached, so a hot question that
// abstained would never hit. The LLM isn't deterministic, so a hot question can still miss
// again if its first answer needed a citation retry: that's counted, not hidden.
const HOT_IDS = ['q001', 'q003', 'q004', 'q005', 'q006', 'q007', 'q008', 'q010', 'q011', 'q012'];
const HOT = HOT_IDS.map((id) => ANSWERABLE.find((q) => q.id === id).question);

// The new questions: the other 140 answerable and the 30 unanswerable, in one fixed shuffled
// order, so unanswerable ones are spread through the run and every run asks the same ones.
// 150 of the 170 are used; none repeats, so none can be a cache hit within the run.
const REST = shuffled(
  ANSWERABLE.filter((q) => !HOT_IDS.includes(q.id))
    .concat(UNANSWERABLE)
    .map((q) => q.question),
  26,
);

// Spend guards (Chetan, 2026-11-28). The run aborts if either is reached, instead of spending
// past the budget. Expected: about $0.35 of LLM and about 165 uncached requests.
const MAX_LLM_USD = 0.5;
const MAX_UNCACHED = 200;

const llmCost = new Counter('llm_cost_usd');
const uncached = new Counter('uncached_requests'); // the guard: at most one Cohere search each
const cohereSearches = new Counter('cohere_searches'); // uncached 200s whose reranker ran
// A model without a price in api/llm.py reports cost_usd null, which the $ guard can't add up.
const llmCostUnknown = new Counter('llm_cost_unknown');
const cacheHit = new Rate('cache_hit');
const degraded = new Rate('degraded');
const abstained = new Rate('abstained');
// End to end, split: hits take milliseconds and would hide slow answers in one p95.
const uncachedMs = new Trend('query_uncached_ms', true);
const cachedMs = new Trend('query_cached_ms', true);

export const options = {
  scenarios: {
    query_mix: {
      executor: 'constant-arrival-rate',
      rate: RATE,
      timeUnit: '1s',
      duration: `${TOTAL / RATE}s`,
      // At 2/s and up to ~10 s per uncached answer, up to ~20 are in flight.
      preAllocatedVUs: 20,
      maxVUs: 60,
    },
  },
  summaryTrendStats: SUMMARY_TREND_STATS,
  thresholds: {
    query_uncached_ms: ['p(95)<8000'], // SPEC's /v1/query target
    http_req_failed: ['rate<0.005'],
    'http_reqs{status:429}': ['count==0'],
    checks: ['rate>0.995'],
    llm_cost_usd: [{ threshold: `count<${MAX_LLM_USD}`, abortOnFail: true }],
    uncached_requests: [{ threshold: `count<${MAX_UNCACHED}`, abortOnFail: true }],
    llm_cost_unknown: [{ threshold: 'count==0', abortOnFail: true }],
    cache_hit: ['rate>0'], // no hits at all would mean the cache is broken
  },
};

export function setup() {
  requireEnv();
}

// In each block of 10 requests, 7 repeat a hot question (cycling through all 10) and 3 ask
// the next new one. Deterministic, so every run sends the same sequence.
export function questionFor(i) {
  const block = Math.floor(i / 10);
  const slot = i % 10;
  if (slot < 7) return HOT[(block * 7 + slot) % HOT.length];
  return REST[block * 3 + (slot - 7)];
}

export default function () {
  const i = exec.scenario.iterationInTest;
  if (i >= TOTAL) return;
  const question = questionFor(i);
  const res = post('/v1/query', { query: question }, 'query');
  const ok = check(res, { 'status is 200': (r) => r.status === 200 });
  if (!ok) return;
  const body = res.json();
  cacheHit.add(body.cached);
  if (body.cached) {
    cachedMs.add(res.timings.duration);
    return;
  }
  uncached.add(1);
  embeddedChars.add(question.length);
  uncachedMs.add(res.timings.duration);
  degraded.add(body.degraded.length > 0);
  abstained.add(body.abstained);
  // Recall and the rerank run before the abstain gate, so an abstained answer was reranked too.
  if (!body.degraded.includes('reranker')) cohereSearches.add(1);
  if (body.usage.cost_usd === null) llmCostUnknown.add(1);
  else llmCost.add(body.usage.cost_usd);
}

// A small seeded shuffle (mulberry32 + Fisher-Yates): k6 has no seedable Math.random.
function shuffled(items, seed) {
  let a = seed >>> 0;
  const rand = () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const out = items.slice();
  for (let k = out.length - 1; k > 0; k--) {
    const j = Math.floor(rand() * (k + 1));
    [out[k], out[j]] = [out[j], out[k]];
  }
  return out;
}

export const handleSummary = summaryHandler('query_mix');
