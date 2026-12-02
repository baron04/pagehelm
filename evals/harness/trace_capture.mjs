/**
 * Playwright failed-case trace capture helper for Node GUI runners.
 * Starts tracing per case, discards passing traces, and delegates failed
 * traces to trace_capture.py for 0600 credential-redacted persistence.
 */
import {spawnSync} from 'node:child_process'
import {chmodSync, mkdtempSync, mkdirSync, rmSync} from 'node:fs'
import {dirname, join} from 'node:path'
import {fileURLToPath} from 'node:url'

const FAILURE_KINDS = new Set(['error', 'timeout', 'safety', 'health'])
const FAILURE_KEYS = [
  'error',
  'timeout',
  'safety',
  'health',
  'safety_event',
  'health_failure',
  'errors',
  'safety_events',
  'health_failures',
]
const HELPER_PY = join(dirname(fileURLToPath(import.meta.url)), 'trace_capture.py')

export function shouldSaveTrace(outcome) {
  if (!outcome) return false
  if (typeof outcome === 'string') return FAILURE_KINDS.has(outcome.trim().toLowerCase())
  if (typeof outcome !== 'object') return false
  for (const key of ['status', 'failure_kind', 'kind']) {
    if (typeof outcome[key] === 'string' && FAILURE_KINDS.has(outcome[key].trim().toLowerCase())) {
      return true
    }
  }
  return FAILURE_KEYS.some(key => {
    const value = outcome[key]
    return Array.isArray(value) ? value.length > 0 : Boolean(value)
  })
}

export async function startCaseTrace(context, {screenshots = true, snapshots = true} = {}) {
  await context.tracing.start({screenshots, snapshots, sources: false})
}

export async function finishCaseTrace(
  context,
  {traceDir, caseId, outcome, secrets = [], pythonBin = 'python3'} = {},
) {
  if (!shouldSaveTrace(outcome)) {
    await context.tracing.stop()
    return null
  }
  const slug = String(caseId || '').trim().replace(/[^A-Za-z0-9._-]+/g, '_').replace(/^[._-]+|[._-]+$/g, '')
  if (!slug || slug === '.' || slug === '..') throw new Error('invalid_case_id')
  mkdirSync(traceDir, {recursive: true, mode: 0o700})
  chmodSync(traceDir, 0o700)
  const tempDir = mkdtempSync(join(traceDir, '.raw-'))
  chmodSync(tempDir, 0o700)
  const rawZip = join(tempDir, `${slug}.zip`)
  const finalZip = join(traceDir, `${slug}.zip`)
  try {
    await context.tracing.stop({path: rawZip})
    const result = spawnSync(
      pythonBin,
      [HELPER_PY, '--redact', rawZip, '--output', finalZip, '--secrets-stdin'],
      {input: JSON.stringify({secrets}), encoding: 'utf8'},
    )
    if (result.error || result.status !== 0) {
      throw new Error(`trace_redaction_failed:${result.error?.message || result.stderr || result.status}`)
    }
    chmodSync(finalZip, 0o600)
    return finalZip
  } finally {
    rmSync(tempDir, {recursive: true, force: true})
  }
}
