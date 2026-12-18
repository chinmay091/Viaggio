// Load test of GET /api/v1/places/near/, or of GET /api/v1/recommendations/next/ with
// ENDPOINT=next (no application cache on either).
//
//   docker compose --profile k6 run --rm -e STRATEGY=gist -e AREA=dense -e VUS=10 k6
//   docker compose --profile k6 run --rm -e ENDPOINT=next -e RADIUS=2000 -e AREA=dense -e VUS=10 k6
//
// STRATEGY (near/ only): gist | h3. AREA: dense | sparse (centers from bench/results/nearby_centers.json,
// written by `nearby_latency.py centers`). WARMUP + REQUESTS iterations are shared by VUS
// virtual users; iteration i queries center i mod 200. The first WARMUP requests are tagged
// phase=warmup and left out of the results. Logs in once in setup() (login is throttled).
import http from 'k6/http';
import { check } from 'k6';
import exec from 'k6/execution';

const BASE = __ENV.BASE_URL || 'http://bench-api:8000';
const ENDPOINT = __ENV.ENDPOINT || 'near';
const STRATEGY = ENDPOINT === 'next' ? 'next' : (__ENV.STRATEGY || 'gist');
const AREA = __ENV.AREA || 'dense';
const RADIUS = parseInt(__ENV.RADIUS || '1000');
const VUS = parseInt(__ENV.VUS || '10');
const WARMUP = parseInt(__ENV.WARMUP || '100');
const REQUESTS = parseInt(__ENV.REQUESTS || '2000');

const centers = JSON.parse(open('/bench/results/nearby_centers.json')).areas[AREA];

export const options = {
  scenarios: {
    nearby: { executor: 'shared-iterations', vus: VUS, iterations: WARMUP + REQUESTS, maxDuration: '20m' },
  },
  // Thresholds that always pass, declared only so the summary reports the measured phase alone
  thresholds: {
    'http_req_duration{phase:measured}': ['p(99)>=0'],
    'http_req_failed{phase:measured}': ['rate>=0'],
  },
  summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max', 'count'],
};

export function setup() {
  const login = http.post(`${BASE}/api/v1/auth/login/`, JSON.stringify({
    email: 'bench@example.com', password: __ENV.BENCH_PASSWORD || 'bench-local-only',
  }), { headers: { 'Content-Type': 'application/json' } });
  if (login.status !== 200) throw new Error(`login failed: HTTP ${login.status}`);
  return { token: login.json('access') };
}

export default function (data) {
  const i = exec.scenario.iterationInTest;
  const c = centers[i % centers.length];
  const url = ENDPOINT === 'next'
    ? `${BASE}/api/v1/recommendations/next/?lat=${c.lat}&lng=${c.lng}&radius_m=${RADIUS}`
    : `${BASE}/api/v1/places/near/?lat=${c.lat}&lng=${c.lng}&radius_m=${RADIUS}&strategy=${STRATEGY}`;
  const res = http.get(url, {
    headers: { Authorization: `Bearer ${data.token}` },
    tags: { phase: i < WARMUP ? 'warmup' : 'measured', strategy: STRATEGY, area: AREA, name: ENDPOINT },
  });
  check(res, { 'status 200': (r) => r.status === 200 });
}

export function handleSummary(data) {
  const d = data.metrics['http_req_duration{phase:measured}'].values;
  const failed = data.metrics['http_req_failed{phase:measured}'].values.rate;
  const seconds = data.state.testRunDurationMs / 1000;
  const tag = `${STRATEGY}_${AREA}_r${RADIUS}_vus${VUS}`;
  const line = `${tag} measured=${d.count} p50=${d['p(50)'].toFixed(1)}ms p95=${d['p(95)'].toFixed(1)}ms ` +
    `p99=${d['p(99)'].toFixed(1)}ms failed=${(failed * 100).toFixed(2)}% run=${seconds.toFixed(1)}s\n`;
  return {
    stdout: line,
    [`/bench/results/k6/${tag}.json`]: JSON.stringify({
      endpoint: ENDPOINT, strategy: STRATEGY, area: AREA, radius_m: RADIUS, vus: VUS, warmup: WARMUP, requests: REQUESTS,
      centers: centers.length, http_req_duration_ms: d, failed_rate: failed, run_s: seconds,
      metrics: data.metrics,
    }, null, 2),
  };
}
