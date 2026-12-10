// The main flow, and the ways it must not mislead.
//
// Each test asserts what a person would see, because the failure that matters
// is visual: a timeout, a partial review or a stale one looking like a clean
// pass.
import { expect, test } from '@playwright/test'
import { PULL, REPO, mockApi, reviewPayload, sse } from './mockApi'

async function openPullRequests(page) {
  await page.goto('/')
  await page.getByRole('button', { name: new RegExp(REPO.full_name) }).click()
  await expect(page.getByText(PULL.title)).toBeVisible()
}

async function acceptAndReview(page) {
  await page.getByTestId('accept-disclosure').click()
  await page.getByRole('button', { name: 'Review', exact: true }).click()
}

test.describe('before signing in', () => {
  test('a visitor can read both sample reports without an account', async ({ page }) => {
    const calls = await mockApi(page, { signedIn: false })
    await page.goto('/')

    await page.getByTestId('sample-blocked').click()
    await expect(page.getByText('Not ready to merge').first()).toBeVisible()
    await expect(page.getByText(/sample report on a synthetic pull request/i)).toBeVisible()
    // A finding the verifier could not tie to the diff says so.
    await page.getByRole('tab', { name: /test_users\.py/ }).click()
    await expect(page.getByText(/unverified: file is not part of this pull request/)).toBeVisible()
    // No posting, no trace, no chat in a sample.
    await expect(page.getByRole('button', { name: /Post as comment/ })).toHaveCount(0)
    await expect(page.getByRole('tab', { name: 'Ask' })).toHaveCount(0)

    await page.getByRole('button', { name: 'Close report' }).click()
    await page.getByTestId('sample-clean').click()
    await expect(page.getByText('Nothing blocking').first()).toBeVisible()

    // Only the session check reached the API; the samples are static.
    expect(calls.filter((c) => !c.startsWith('GET /auth/me'))).toEqual([])
  })
})

test.describe('signed in', () => {
  test('connect, review a pull request, read the verdict, copy the report', async ({ page, context }) => {
    await context.grantPermissions(['clipboard-read', 'clipboard-write'])
    const calls = await mockApi(page, {
      overrides: {
        'GET /reviews/stream': {
          sse: sse([
            ['step', 'fetch_diff_start'],
            ['step', 'fetch_diff_done'],
            ...['security', 'quality', 'performance', 'testing', 'architecture', 'integration'].map(
              (agent) => ['agent_done', agent]
            ),
            ['step', 'summary_done'],
            ['complete', JSON.stringify(reviewPayload())],
          ]),
        },
      },
    })

    await openPullRequests(page)
    // The data notice comes first, and Review waits for it.
    await expect(page.getByText(/through OpenRouter/)).toBeVisible()
    await expect(page.getByRole('button', { name: 'Review', exact: true })).toBeDisabled()
    await acceptAndReview(page)

    await expect(page.getByText('Not ready to merge').first()).toBeVisible()
    await expect(page.getByText('SQL injection: name is interpolated into the query.')).toBeVisible()
    await expect(page.getByText(/unverified: not compiled, run or tested/)).toBeVisible()
    // Posting is off on this deployment, so the only way out is Copy report.
    await expect(page.getByRole('button', { name: /Post as comment/ })).toHaveCount(0)
    await page.getByRole('button', { name: 'Copy report' }).click()
    const copied = await page.evaluate(() => navigator.clipboard.readText())
    expect(copied).toContain('**Verdict:** Not ready to merge')
    expect(copied).toContain('Not an approval')

    expect(calls.some((c) => c.startsWith(`GET /reviews/stream?repo_id=${REPO.id}&pr_number=${PULL.number}`))).toBe(true)
  })

  test('the disclosure is remembered after it is accepted', async ({ page }) => {
    await mockApi(page)
    await openPullRequests(page)
    await page.getByTestId('accept-disclosure').click()
    await page.reload()
    await page.getByRole('button', { name: new RegExp(REPO.full_name) }).click()
    await expect(page.getByRole('button', { name: 'Review', exact: true })).toBeEnabled()
    await expect(page.getByTestId('accept-disclosure')).toHaveCount(0)
  })

  test('a stream that drops mid-review is shown as interrupted, never as a result', async ({ page }) => {
    await mockApi(page, {
      overrides: {
        // Two agents finish, then the server goes away without `complete`.
        'GET /reviews/stream': {
          sse: sse([
            ['step', 'fetch_diff_start'],
            ['step', 'fetch_diff_done'],
            ['agent_done', 'security'],
            ['agent_done', 'quality'],
          ]),
        },
      },
    })

    await openPullRequests(page)
    await acceptAndReview(page)

    await expect(page.getByTestId('failure-title')).toHaveText('The review was interrupted')
    await expect(page.getByText(/Nothing was saved and nothing was posted/)).toBeVisible()
    await expect(page.getByRole('button', { name: 'Run it again' })).toBeVisible()
    await expect(page.getByText('Nothing blocking')).toHaveCount(0)
  })

  test('a paused deployment refuses to start instead of looking like a network error', async ({ page }) => {
    const calls = await mockApi(page, {
      overrides: {
        'GET /reviews/budget': {
          paused: true, user_spent_usd: 0, user_limit_usd: 1, user_remaining_usd: 1, posting_enabled: false,
        },
      },
    })

    await openPullRequests(page)
    await acceptAndReview(page)

    await expect(page.getByTestId('failure-title')).toHaveText('The review could not start')
    await expect(page.getByText(/New reviews are paused/)).toBeVisible()
    expect(calls.some((c) => c.startsWith('GET /reviews/stream'))).toBe(false)
  })

  test('a partial review is labelled partial and never reads as clear', async ({ page }) => {
    const partial = reviewPayload({
      review_status: 'partial',
      agent_errors: [{ agent: 'security', error: 'timeout' }],
      coverage: { reviewed_percent: 40, truncated: true, files_reviewed: [], files_not_reviewed: ['big.py'] },
      files_with_issues: [],
      stats: { total_issues: 0, files_affected: 0, by_severity: {}, by_category: {}, blocking_issues: 0, score: 90, score_label: 'Partial' },
      merge_readiness: {
        verdict: 'caution',
        headline: 'Merge with care: 2 thing(s) to check first.',
        blockers: [],
        warnings: ['This review covered about 40% of the diff - treat it as partial.'],
        gates: {},
      },
    })
    await mockApi(page, {
      overrides: {
        'GET /reviews/stream': { sse: sse([['complete', JSON.stringify(partial)]]) },
      },
    })

    await openPullRequests(page)
    await acceptAndReview(page)

    await expect(page.getByText('Partial review')).toBeVisible()
    await expect(page.getByText(/These reviewers did not finish: security/)).toBeVisible()
    await expect(page.getByText(/Only about 40% of the diff was read/)).toBeVisible()
    await expect(page.getByText('Nothing blocking')).toHaveCount(0)
  })

  test('a saved review of an older commit is marked stale', async ({ page }) => {
    const saved = reviewPayload({ cached: true, head_sha: 'a'.repeat(40) })
    await mockApi(page, {
      overrides: {
        'GET /reviews': [{
          review_id: 41, repo_id: REPO.id, repo_full_name: REPO.full_name, pr_number: PULL.number,
          pr_title: PULL.title, head_sha: 'a'.repeat(40), total_issues: 1, critical_issues: 1,
          score: 60, verdict: 'blocked', review_status: 'complete', posted_to_github: false,
          created_at: '2026-12-01T10:05:00Z',
        }],
        'GET /reviews/41': saved,
        'GET /reviews/41/freshness': {
          stale: true, reviewed_head_sha: 'a'.repeat(40), current_head_sha: 'b'.repeat(40), pr_state: 'open',
        },
      },
    })

    await page.goto('/')
    await page.getByRole('button', { name: new RegExp(`${REPO.full_name}#${PULL.number}`) }).click()

    await expect(page.getByText('Stale review')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Review the latest commit' })).toBeVisible()
  })

  test('an interrupted attempt appears in history with a way to run it again', async ({ page }) => {
    await mockApi(page, {
      overrides: {
        'GET /reviews/attempts': [{
          run_id: 9, repo_id: REPO.id, repo_full_name: REPO.full_name, pr_number: PULL.number,
          head_sha: null, status: 'interrupted',
          error: 'The server restarted before this review finished. Run it again.',
          review_id: null, started_at: '2026-12-01T10:00:00Z', finished_at: '2026-12-01T10:01:00Z',
        }],
      },
    })

    await page.goto('/')
    const row = page.getByTestId('unfinished-attempt')
    await expect(row).toContainText('did not finish')
    await expect(row).toContainText('interrupted')
  })
})
