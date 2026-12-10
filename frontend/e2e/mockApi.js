// A scripted stand-in for the CodeArmor API, installed per test with
// page.route. Each test overrides only the endpoints it cares about.

export const API_URL = 'http://127.0.0.1:8765'
const APP_ORIGIN = 'http://127.0.0.1:4173'

export const USER = {
  id: 1,
  login: 'pilot-user',
  name: 'Pilot User',
  avatar_url: null,
  csrf_token: 'csrf-e2e',
}

export const REPO = {
  id: 7,
  full_name: 'codearmor-demo/sample-api',
  owner: 'codearmor-demo',
  name: 'sample-api',
  private: false,
  default_branch: 'main',
  html_url: 'https://github.com/codearmor-demo/sample-api',
  description: 'Sample repository',
  language: 'Python',
  stars: 0,
  open_prs: 1,
  sync_status: 'synced',
  synced_at: '2026-12-01T10:00:00Z',
  created_at: '2026-12-01T10:00:00Z',
}

export const PULL = {
  number: 2,
  title: 'Add user search endpoint',
  state: 'open',
  draft: false,
  html_url: 'https://github.com/codearmor-demo/sample-api/pull/2',
  user: 'contributor',
  user_avatar: null,
  head: 'feature/search',
  head_sha: 'f'.repeat(40),
  base: 'main',
  created_at: '2026-12-01T10:00:00Z',
  updated_at: '2026-12-01T10:00:00Z',
}

const BUDGET = {
  paused: false,
  user_spent_usd: 0,
  user_limit_usd: 1,
  user_remaining_usd: 1,
  posting_enabled: false,
}

const CORS = {
  'Access-Control-Allow-Origin': APP_ORIGIN,
  'Access-Control-Allow-Credentials': 'true',
  'Access-Control-Allow-Headers': 'Content-Type, X-CSRF-Token',
  'Access-Control-Allow-Methods': 'GET, POST, DELETE, OPTIONS',
  'Access-Control-Expose-Headers': 'X-Request-ID',
}

export function sse(events) {
  return events.map(([event, data]) => `event: ${event}\ndata: ${data}\n\n`).join('')
}

/**
 * Install the mock. `overrides` maps "METHOD /path" (path without query) to
 * either a JSON body, or a function (url, request) => {status, body, sse}.
 * Requests to anything unmapped fail loudly with a 599, so a test never passes
 * by accident against a missing mock.
 */
export async function mockApi(page, { signedIn = true, overrides = {} } = {}) {
  const calls = []
  const routes = {
    'GET /auth/me': signedIn ? USER : { status: 401, body: { detail: 'Not signed in' } },
    'GET /repos': { repos: [REPO] },
    [`GET /repos/${REPO.id}/pulls`]: { pulls: [PULL], has_more: false, page: 1 },
    'GET /repos/available': { repos: [], has_more: false, page: 1, per_page: 30, total: 0 },
    'GET /reviews': [],
    'GET /reviews/attempts': [],
    'GET /reviews/budget': BUDGET,
    ...overrides,
  }

  await page.route(`${API_URL}/**`, async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const method = request.method()

    if (method === 'OPTIONS') {
      await route.fulfill({ status: 204, headers: CORS })
      return
    }

    const key = `${method} ${url.pathname}`
    calls.push(key + url.search)
    let spec = routes[key]
    if (typeof spec === 'function') spec = await spec(url, request)

    if (spec === undefined) {
      await route.fulfill({
        status: 599,
        headers: { ...CORS, 'Content-Type': 'application/json' },
        body: JSON.stringify({ detail: `unmocked ${key}` }),
      })
      return
    }

    if (spec && spec.sse !== undefined) {
      await route.fulfill({
        status: 200,
        headers: { ...CORS, 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' },
        body: spec.sse,
      })
      return
    }

    const isEnvelope = spec && typeof spec === 'object' && 'status' in spec && 'body' in spec
    await route.fulfill({
      status: isEnvelope ? spec.status : 200,
      headers: { ...CORS, 'Content-Type': 'application/json' },
      body: JSON.stringify(isEnvelope ? spec.body : spec),
    })
  })

  return calls
}

// A finished review payload in the shape the API returns.
export function reviewPayload(overrides = {}) {
  return {
    review_id: 41,
    repo_full_name: REPO.full_name,
    pr_number: PULL.number,
    head_sha: PULL.head_sha,
    created_at: '2026-12-01T10:05:00Z',
    cached: false,
    posted_to_github: false,
    duration_ms: 42000,
    cost_usd: 0.012,
    review_status: 'complete',
    summary: 'Not ready to merge.\n- SQL injection in search.\nRecommendation: parameterise the query.',
    stats: {
      total_issues: 1, files_affected: 1,
      by_severity: { CRITICAL: 1, HIGH: 0, MEDIUM: 0, LOW: 0 },
      by_category: { SECURITY: 1 }, blocking_issues: 1, score: 60, score_label: 'Needs work',
    },
    files_with_issues: [{
      path: 'app/routes/users.py',
      issue_count: 1,
      issues: [{
        severity: 'CRITICAL', category: 'SECURITY',
        problem: 'SQL injection: name is interpolated into the query.',
        recommendation: 'Use a bound parameter.',
        code_snippet: "query = f\"...'%{name}%'\"",
        suggestion_snippet: 'db.fetch_all(query, (f"%{name}%",))',
        line: 11, agreement: 1, also_reported_as: [],
        location_status: 'verified', snippet_in_diff: true, suggestion_verified: false,
      }],
    }],
    folder_tree: {},
    folder_view: '',
    issues: [],
    merge_readiness: {
      verdict: 'blocked',
      headline: 'Not ready to merge: 1 blocking issue(s).',
      blockers: ['1 critical finding(s) - see app/routes/users.py.'],
      warnings: [],
      gates: { findings: { status: 'fail', detail: '1 critical finding(s).' } },
      highest_severity: 'CRITICAL',
    },
    coverage: { reviewed_percent: 100, truncated: false, files_reviewed: [], files_not_reviewed: [] },
    agent_errors: [],
    dropped_findings: 0,
    verification: { verified: 1 },
    github_error: null,
    ...overrides,
  }
}
