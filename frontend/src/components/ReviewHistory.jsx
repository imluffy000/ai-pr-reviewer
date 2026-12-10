import React, { useEffect, useState } from 'react'
import { History, RotateCw } from 'lucide-react'
import { api } from '../api'
import {
  Banner,
  Empty,
  SkeletonRows,
  StatusIcon,
  Tag,
  formatWhen,
  verdictMeta,
} from './primitives'

const VERDICT_STATUS = { blocked: 'fail', caution: 'warn', clear: 'pass' }

// Attempts that ended without a report. "cancelled" is a closed tab, which is
// usually deliberate, so only the two the user did not choose are surfaced.
const UNFINISHED = {
  interrupted: { label: 'interrupted', why: 'the server restarted mid-review' },
  failed: { label: 'failed', why: null },
}

// The newest attempt per pull request, kept only if it did not finish. A
// later successful run of the same PR makes an old failure irrelevant.
function latestUnfinished(attempts) {
  const seen = new Set()
  const result = []
  for (const run of attempts) {
    const key = `${run.repo_id}#${run.pr_number}`
    if (seen.has(key)) continue
    seen.add(key)
    if (UNFINISHED[run.status] && run.repo_id) result.push(run)
  }
  return result
}

// Reviews used to live only in React state, so closing the report destroyed a
// result that cost six model calls and minutes of waiting. They are stored
// server-side now, and this is the way back to them.
export default function ReviewHistory({ onOpen, refreshKey }) {
  const [reviews, setReviews] = useState(null)
  const [unfinished, setUnfinished] = useState([])
  const [error, setError] = useState(null)

  useEffect(() => {
    let cancelled = false
    api('/reviews?limit=15')
      .then((data) => {
        if (cancelled) return
        setReviews(data)
        setError(null)
      })
      .catch((err) => {
        if (!cancelled) setError(err.message)
      })
    api('/reviews/attempts?limit=30')
      .then((runs) => { if (!cancelled) setUnfinished(latestUnfinished(runs)) })
      .catch(() => { /* the history list is still useful without this */ })
    return () => {
      cancelled = true
    }
  }, [refreshKey])

  if (error) return <Banner tone="fail">Could not load your reviews: {error}</Banner>
  if (reviews === null) return <SkeletonRows rows={3} label="Loading reviews" />
  if (reviews.length === 0 && unfinished.length === 0) {
    return <Empty icon={History}>No reviews yet. Run one from a pull request above.</Empty>
  }

  return (
    <div className="rows">
      {unfinished.map((run) => {
        const meta = UNFINISHED[run.status]
        return (
          <button
            key={`run-${run.run_id}`}
            type="button"
            className="history-row"
            data-testid="unfinished-attempt"
            onClick={() =>
              onOpen({
                repoId: run.repo_id,
                repoFullName: run.repo_full_name,
                prNumber: run.pr_number,
                postToGitHub: false,
              })
            }
            title={run.error || undefined}
          >
            <StatusIcon status="failed" size={14} />
            <span className="history-row__title">
              {run.repo_full_name}#{run.pr_number}
              <span style={{ color: 'var(--fg-muted)' }}>
                {' '}did not finish{meta.why ? ` - ${meta.why}` : ''}
              </span>
            </span>
            <span className="history-row__meta">
              <Tag tone="fail">{meta.label}</Tag>
              <span className="cluster" style={{ gap: 3 }}>
                <RotateCw size={11} strokeWidth={2} aria-hidden="true" />
                run again
              </span>
              <span>{formatWhen(run.started_at)}</span>
            </span>
          </button>
        )
      })}

      {reviews.map((review) => {
        const status = VERDICT_STATUS[review.verdict] || 'unknown'
        const { label } = verdictMeta(review.verdict)
        return (
          <button
            key={review.review_id}
            type="button"
            className="history-row"
            onClick={() =>
              onOpen({
                reviewId: review.review_id,
                repoId: review.repo_id ?? null,
                repoFullName: review.repo_full_name,
                prNumber: review.pr_number,
                prTitle: review.pr_title,
                postToGitHub: false,
              })
            }
          >
            <StatusIcon status={status} size={14} />
            <span className="history-row__title">
              {review.repo_full_name}#{review.pr_number}
              {review.pr_title ? (
                <span style={{ color: 'var(--fg-muted)' }}> {review.pr_title}</span>
              ) : null}
            </span>
            <span className="history-row__meta">
              <span className="u-hidden">{label}. </span>
              {review.review_status === 'partial' && <Tag tone="warn">partial</Tag>}
              {review.score != null && <span>score {review.score}</span>}
              <span>
                {review.total_issues} finding{review.total_issues === 1 ? '' : 's'}
              </span>
              {review.posted_to_github && <Tag tone="pass">posted</Tag>}
              <span>{formatWhen(review.created_at)}</span>
            </span>
          </button>
        )
      })}
    </div>
  )
}
