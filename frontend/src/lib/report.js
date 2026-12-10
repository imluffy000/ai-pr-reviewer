// Turning a review into text a person can paste somewhere, and the labels that
// say how much of each finding was actually checked.
//
// "Copy report" is how a review reaches a pull request when posting is off,
// so it carries everything the screen does that changes how the review should
// be read: the verdict, whether the review was partial or stale, what was not
// read, and which findings could not be tied to the diff.

// What the verifier confirmed about where a finding points. Kept beside the
// report builder so the screen and the pasted text say the same thing.
export const LOCATION_LABELS = {
  verified: null, // the normal case says nothing
  file_only: 'no line given',
  outside_diff: 'line is outside the changed code',
  not_in_diff: 'file is not part of this pull request',
  unchecked: 'location not checked',
}

export function locationLabel(status) {
  return LOCATION_LABELS[status] ?? LOCATION_LABELS.unchecked
}

export function isUnverified(issue) {
  return Boolean(locationLabel(issue.location_status)) || issue.snippet_in_diff === false
}

const VERDICT_TEXT = {
  blocked: 'Not ready to merge',
  caution: 'Merge with care',
  clear: 'Nothing blocking found (not an approval)',
}

function fence(code) {
  // A snippet containing ``` would end a three-backtick fence early.
  const longest = Math.max(2, ...(String(code).match(/`+/g) || []).map((m) => m.length))
  const ticks = '`'.repeat(longest + 1)
  return `${ticks}\n${code}\n${ticks}`
}

export function buildMarkdownReport(data, { repoFullName, prNumber, stale } = {}) {
  if (!data) return ''
  const readiness = data.merge_readiness || {}
  const coverage = data.coverage || {}
  const lines = []

  lines.push(`## CodeArmor review: ${repoFullName ?? data.repo_full_name}#${prNumber ?? data.pr_number}`)
  lines.push('')
  lines.push(`**Verdict:** ${VERDICT_TEXT[readiness.verdict] || 'Unknown'}`)
  if (readiness.headline) lines.push(`> ${readiness.headline}`)
  lines.push('')

  if (data.review_status === 'partial') {
    lines.push('**This is a partial review.** Not every reviewer finished, or not all of the diff was read. Missing findings are not evidence that the code is fine.')
    lines.push('')
  }
  if (stale) {
    lines.push('**This review is stale.** The pull request has new commits since it was reviewed.')
    lines.push('')
  }

  if (readiness.blockers?.length) {
    lines.push('### Blocking')
    readiness.blockers.forEach((item) => lines.push(`- ${item}`))
    lines.push('')
  }
  if (readiness.warnings?.length) {
    lines.push('### Check before merging')
    readiness.warnings.forEach((item) => lines.push(`- ${item}`))
    lines.push('')
  }

  if (coverage.truncated) {
    lines.push(`### Coverage`)
    lines.push(`About ${coverage.reviewed_percent}% of the diff was reviewed.`)
    if (coverage.files_not_reviewed?.length) {
      lines.push(`Not reviewed: ${coverage.files_not_reviewed.map((f) => `\`${f}\``).join(', ')}`)
    }
    lines.push('')
  }
  if (data.agent_errors?.length) {
    lines.push(`Reviewers that did not finish: ${data.agent_errors.map((e) => e.agent).join(', ')}`)
    lines.push('')
  }

  const files = data.files_with_issues || []
  if (files.length === 0) {
    lines.push('No findings in the reviewed files.')
  } else {
    lines.push(`### Findings (${data.stats?.total_issues ?? 0})`)
    for (const file of files) {
      lines.push('')
      lines.push(`#### \`${file.path}\``)
      for (const issue of file.issues) {
        const where = issue.line ? ` line ${issue.line}` : ''
        const notes = [locationLabel(issue.location_status)]
        if (issue.snippet_in_diff === false) notes.push('quoted code was not found in the diff')
        const caveat = notes.filter(Boolean).length ? ` _(unverified: ${notes.filter(Boolean).join('; ')})_` : ''
        lines.push(`- **${issue.severity} ${issue.category}**${where}: ${issue.problem}${caveat}`)
        if (issue.recommendation) lines.push(`  - Recommendation: ${issue.recommendation}`)
        if (issue.suggestion_snippet) {
          lines.push('  - Suggested fix (unverified: not compiled, run or tested):')
          lines.push(fence(issue.suggestion_snippet).split('\n').map((l) => `    ${l}`).join('\n'))
        }
      }
    }
  }

  lines.push('')
  lines.push('---')
  lines.push(
    `_Automated analysis by CodeArmor${data.head_sha ? ` of commit ${data.head_sha.slice(0, 7)}` : ''}. ` +
      'Not an approval: a human review is still required._'
  )
  return lines.join('\n')
}
