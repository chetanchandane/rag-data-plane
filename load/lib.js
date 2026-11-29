// Shared by the step 26 load tests (retrieve_ramp.js, query_mix.js, throttle_check.js):
// the questions, the request helpers and the results file. Commands and results:
// docs/runbooks/load-test.md.

import http from 'k6/http';
import { Counter } from 'k6/metrics';

export const API_URL = __ENV.API_URL;
const TOKEN = __ENV.TOKEN;

function readJsonl(path) {
  return open(path)
    .split('\n')
    .filter((line) => line.trim() !== '')
    .map((line) => JSON.parse(line));
}

// The golden set is about the same 12 guidances the load tenant holds, so recall finds real
// chunks. open() only works at init, so these load once per VU. Paths are relative to this file.
export const ANSWERABLE = readJsonl('../eval/golden/questions.jsonl');
export const UNANSWERABLE = readJsonl('../eval/golden/unanswerable.jsonl');

// Titan bills input tokens. The API doesn't return them, so the cost estimate uses characters
// sent to Titan (about 4 per token for English).
export const embeddedChars = new Counter('embedded_chars');

// Every summary shows these stats. p(99) isn't in k6's default list.
export const SUMMARY_TREND_STATS = ['avg', 'min', 'med', 'p(95)', 'p(99)', 'max', 'count'];

export function requireEnv() {
  if (!API_URL || !TOKEN) {
    throw new Error('set API_URL (-e API_URL=...) and TOKEN (scripts/loadtest.py token)');
  }
}

export function post(path, body, route) {
  return http.post(`${API_URL}${path}`, JSON.stringify(body), {
    headers: { Authorization: `Bearer ${TOKEN}`, 'Content-Type': 'application/json' },
    tags: { route },
  });
}

export function retrieve(question) {
  // Reranking off: this measures retrieval alone (Titan + the RRF SQL), and spends no Cohere
  // searches. /v1/query reranks, so query_mix covers Cohere (DECISIONS, "Step 26").
  const res = post('/v1/retrieve', { query: question, top_k: 10, rerank: false }, 'retrieve');
  // A 429 never reaches the Lambda. Anything else did, and embedding runs before the SQL, so
  // a 503 from the statement timeout has already called Titan.
  if (res.status !== 429) embeddedChars.add(question.length);
  return res;
}

// Writes the k6 summary to load/results/<RUN>.json (RUN from -e RUN=..., for example
// 2026-11-28_a5a5d4d_retrieve_ramp_cold), with the run's window for `loadtest.py report`.
// The paths are relative to where k6 runs: the repo root.
export function summaryHandler(scenario) {
  return function handleSummary(data) {
    const end = new Date();
    const start = new Date(end.getTime() - data.state.testRunDurationMs);
    const run = __ENV.RUN || `${scenario}_unnamed`;
    const out = {
      meta: {
        scenario,
        run,
        git_sha: __ENV.GIT_SHA || null,
        neon: __ENV.NEON || null, // "cold" or "warm", as checked before the run
        start: start.toISOString(),
        end: end.toISOString(),
      },
      metrics: data.metrics,
      // Thresholds that failed (k6 exits non-zero when any did).
      thresholds_failed: Object.entries(data.metrics)
        .filter(([, m]) => m.thresholds && Object.values(m.thresholds).some((t) => !t.ok))
        .map(([name]) => name),
    };
    return {
      [`load/results/${run}.json`]: JSON.stringify(out, null, 2),
      stdout: textLines(data) + '\n',
    };
  };
}

// A short text summary: with handleSummary defined, k6 prints none of its own.
function textLines(data) {
  const lines = [];
  for (const [name, m] of Object.entries(data.metrics).sort()) {
    const v = m.values;
    let text;
    if (m.type === 'trend') {
      text = `p50 ${fmt(v.med)} p95 ${fmt(v['p(95)'])} p99 ${fmt(v['p(99)'])} max ${fmt(v.max)} n ${v.count}`;
    } else if (m.type === 'rate') {
      text = `${(v.rate * 100).toFixed(2)}% (${v.passes} of ${v.passes + v.fails})`;
    } else if (m.type === 'counter') {
      text = `${+v.count.toFixed(6)}`;
    } else {
      text = JSON.stringify(v);
    }
    const failed = m.thresholds && Object.values(m.thresholds).some((t) => !t.ok);
    lines.push(`${failed ? 'FAIL ' : '     '}${name}: ${text}`);
  }
  return lines.join('\n');
}

function fmt(ms) {
  return ms === undefined ? '-' : `${ms.toFixed(0)}ms`;
}
