import {useEffect, useRef, useState} from 'react'
import {ChevronDown, Clock, Route, ShieldAlert, TriangleAlert} from 'lucide-react'
import {declinable, type ApprovalChoice, type ApprovalRequest, type Labels, type PanelLimits} from '../contract/panel'
import {useVisibilityGate} from '../state/visibility'
import {iconProps} from './icon'

const DIFF_ARROW = ' → '
const TARGET_COLON_RE = /^([^：:\n]{1,16})([：:]\s*)(.+)$/
const CODE_VALUE_RE = /^(?:(?=.*[0-9_./:@+¥￥$€£,%#-])[A-Za-z0-9_./:@+¥￥$€£,%#-]+|[a-z0-9_.-]{3,})$/

interface ApprovalDetail {
  kind: string
  label: string
  text: string
}

function isArrowChange(detail: ApprovalDetail): boolean {
  return detail.kind === 'change' && detail.text.includes(DIFF_ARROW)
}

function renderDetailValue(detail: ApprovalDetail): React.JSX.Element {
  if (detail.kind === 'change') {
    const arrowIndex = detail.text.indexOf(DIFF_ARROW)
    if (arrowIndex !== -1) {
      const oldValue = detail.text.slice(0, arrowIndex)
      const newValue = detail.text.slice(arrowIndex + DIFF_ARROW.length)
      return (
        <span className="woa-approval__diff">
          <span className="woa-approval__diff-old">{oldValue}</span>
          <span className="woa-approval__diff-arrow">{DIFF_ARROW}</span>
          <span className="woa-approval__diff-new">{newValue}</span>
        </span>
      )
    }
  }
  return <pre>{detail.text}</pre>
}

function renderDetailRow(detail: ApprovalDetail, index: number): React.JSX.Element {
  const multiline = detail.kind === 'body' || detail.text.includes('\n')
  return (
    <div className="woa-approval__detail"
         data-kind={detail.kind}
         data-layout={multiline ? 'block' : undefined}
         key={index}>
      <dt className="woa-approval__detail-label"><strong>{detail.label}</strong></dt>
      <dd className="woa-approval__detail-value">
        {renderDetailValue(detail)}
      </dd>
    </div>
  )
}

function splitTargetPair(raw: string): {key: string; sep: string; value: string} | null {
  const match = TARGET_COLON_RE.exec(raw)
  if (!match) return null
  return {key: match[1]!, sep: match[2]!, value: match[3]!}
}

function remaining(expiresAt: number): string {
  const left = Math.max(0, expiresAt - Date.now())
  const seconds = Math.floor(left / 1000)
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`
}

export interface ApprovalCardProps {
  approval: ApprovalRequest
  labels: Labels
  limits: PanelLimits
  visibility: {min_visible_ratio: number; min_visible_ms: number}
  busy: boolean
  onDecide: (decision: ApprovalChoice) => void
  onRefused: (code: string) => void
}

export function ApprovalCard(props: ApprovalCardProps): React.JSX.Element {
  const {approval, labels, visibility, busy, onDecide, onRefused} = props
  const card = useRef<HTMLElement>(null)
  const preservedToggle = useRef<HTMLButtonElement>(null)
  const cancel = useRef<HTMLButtonElement>(null)
  const prefill = useRef<HTMLButtonElement>(null)
  const confirm = useRef<HTMLButtonElement>(null)
  const [countdown, setCountdown] = useState(() => remaining(approval.expires_at))
  const [blocked, setBlocked] = useState(false)
  const [showPreserved, setShowPreserved] = useState(false)
  const canDecline = declinable(approval.kind)
  const operate = approval.kind === 'operate'
  const offerPrefill = !operate && approval.offer_prefill === true
  const details = approval.details ?? []
  const visibleDetails = details.filter(detail => detail.kind !== 'preserved')
  const matrixDetails = visibleDetails.filter(isArrowChange)
  const noteDetails = visibleDetails.filter(detail => !isArrowChange(detail))
  const preservedDetails = details.filter(detail => detail.kind === 'preserved')

  const parsedTargets = approval.targets.map(splitTargetPair)
  const allTargetsPaired = approval.targets.length > 0 && parsedTargets.every(Boolean)
  const voucherFits = allTargetsPaired
    && approval.targets.length >= 2
    && approval.targets.length <= 3
    && parsedTargets.every(pair => pair!.key.length <= 10 && pair!.value.length <= 24)
  const targetLayout = operate
    ? 'prose'
    : visibleDetails.length > 0
      ? 'entity'
      : voucherFits
        ? 'voucher'
        : allTargetsPaired
          ? 'kv-list'
          : undefined

  const gate = useVisibilityGate({
    minVisibleRatio: visibility.min_visible_ratio,
    minVisibleMs: visibility.min_visible_ms,
  })

  useEffect(() => {
    setShowPreserved(false)
    setBlocked(false)
    gate.attach(card.current)
    card.current?.scrollIntoView({block: 'nearest'})
    card.current?.focus({preventScroll: true})
    return () => gate.attach(null)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [approval.approval_id])

  useEffect(() => {
    const tick = () => setCountdown(remaining(approval.expires_at))
    tick()
    const timer = window.setInterval(tick, 1000)
    return () => window.clearInterval(timer)
  }, [approval.expires_at])

  const urgent = approval.expires_at - Date.now() < 60_000

  const answer = (decision: ApprovalChoice) => (event: React.MouseEvent) => {
    if (busy) return
    const refusal = decision !== 'denied' ? gate.refusalFor(event.nativeEvent) : ''
    if (refusal) {
      setBlocked(true)
      onRefused(refusal)
      return
    }
    setBlocked(false)
    onDecide(decision)
  }

  const onKeyDown = (event: React.KeyboardEvent) => {
    if (event.key === 'Escape') {
      event.preventDefault()
      if (canDecline) onDecide('denied')
      return
    }
    if (event.key !== 'Tab') return
    event.preventDefault()
    const focusables = [
      preservedToggle.current,
      cancel.current,
      prefill.current,
      confirm.current,
    ].filter((button): button is HTMLButtonElement => Boolean(button && !button.disabled))
    if (focusables.length === 0) {
      card.current?.focus({preventScroll: true})
      return
    }
    const root = card.current?.getRootNode() as ShadowRoot | Document | undefined
    const active = (root && 'activeElement' in root ? root.activeElement : null) ?? document.activeElement
    const currentIndex = focusables.indexOf(active as HTMLButtonElement)
    if (currentIndex === -1) {
      const target = event.shiftKey ? focusables[focusables.length - 1] : focusables[0]
      target?.focus()
      return
    }
    const nextIndex = (currentIndex + (event.shiftKey ? -1 : 1) + focusables.length) % focusables.length
    focusables[nextIndex]?.focus()
  }

  const titleId = `woa-approval-${approval.approval_id.replace(/[^A-Za-z0-9_-]/g, '')}`
  const targetsId = `${titleId}-targets`
  const hintId = `${titleId}-hint`
  const preservedId = `${titleId}-preserved`

  return (
    <section className="woa-approval" ref={card} role="alertdialog" aria-modal="false" tabIndex={-1}
             data-kind={approval.kind ?? 'write'}
             data-approval-id={approval.approval_id}
             aria-labelledby={titleId}
             aria-describedby={`${targetsId} ${hintId}`}
             onKeyDown={onKeyDown}>
      <div className="woa-approval__inner">
        <h2 className="woa-approval__effect" id={titleId}>
          {operate ? <Route {...iconProps(16)} /> : <ShieldAlert {...iconProps(16)} />}
          <span className="woa-approval__effect-text">{approval.effect}</span>
          {urgent && (
            <span className="woa-approval__time" data-urgent="true">
              <Clock {...iconProps(12)} />
              {labels.approvalValidFor} {countdown}
            </span>
          )}
        </h2>

        <ul className="woa-approval__targets" id={targetsId} data-target-layout={targetLayout}>
          {approval.targets.map((target, index) => {
            if (targetLayout === 'voucher' || targetLayout === 'kv-list') {
              const pair = parsedTargets[index]!
              const isCode = CODE_VALUE_RE.test(pair.value)
              return (
                <li key={`${index}-${target}`}>
                  <span className="woa-approval__target-key">
                    {pair.key}
                    <span className="woa-approval__target-colon">{pair.sep}</span>
                  </span>
                  <span className="woa-approval__target-val" data-code={isCode ? 'true' : undefined}>
                    {pair.value}
                  </span>
                </li>
              )
            }
            return <li key={`${index}-${target}`}>{target}</li>
          })}
        </ul>

        {matrixDetails.length > 0 && (
          <div className="woa-approval__matrix">
            <div className="woa-approval__matrix-head" aria-hidden="true">
              <span>{labels.approvalFieldCol}</span>
              <span>{labels.approvalBeforeCol}</span>
              <span>{labels.approvalAfterCol}</span>
            </div>
            <dl className="woa-approval__details woa-approval__details--matrix">
              {matrixDetails.map(renderDetailRow)}
            </dl>
          </div>
        )}

        {noteDetails.length > 0 && (
          <dl className="woa-approval__details">
            {noteDetails.map(renderDetailRow)}
          </dl>
        )}

        {preservedDetails.length > 0 && (
          <div className="woa-approval__preserved" data-open={showPreserved ? 'true' : undefined}>
            <button type="button"
                    ref={preservedToggle}
                    className="woa-approval__preserved-toggle"
                    data-testid="woa-preserved-toggle"
                    aria-expanded={showPreserved}
                    aria-controls={preservedId}
                    onClick={() => setShowPreserved(open => !open)}>
              <ChevronDown {...iconProps(14)} className="woa-approval__preserved-chevron" />
              <span>
                {showPreserved
                  ? labels.approvalHidePreserved
                  : `${labels.approvalShowPreserved}（${preservedDetails.length}）`}
              </span>
            </button>
            {showPreserved && (
              <dl className="woa-approval__details woa-approval__details--preserved" id={preservedId}>
                {preservedDetails.map(renderDetailRow)}
              </dl>
            )}
          </div>
        )}

        {blocked
          ? (
            <p className="woa-approval__blocked">
              <TriangleAlert {...iconProps(14)} />
              <span>{labels.approvalObscured}</span>
            </p>
          )
          : <p className="woa-approval__fine" id={hintId}
               data-quiet={operate ? undefined : 'true'}>
              {operate ? labels.operateHint : labels.approvalHint}
            </p>}

        <div className="woa-approval__actions" data-split={offerPrefill ? 'true' : undefined}>
          {canDecline && (
            <button type="button"
                    className={offerPrefill ? 'woa-btn woa-btn--quiet' : 'woa-btn woa-btn--ghost'}
                    ref={cancel}
                    data-testid="woa-deny" disabled={busy} onClick={answer('denied')}>
              {labels.deny}
            </button>
          )}
          <span className="woa-approval__spacer" />
          {offerPrefill && (
            <button type="button" className="woa-btn woa-btn--ghost" ref={prefill}
                    data-testid="woa-prefill" disabled={busy} onClick={answer('prefill')}>
              {labels.prefillChoice}
            </button>
          )}
          <button type="button" className="woa-btn woa-btn--primary" ref={confirm}
                  data-testid="woa-approve" disabled={busy}
                  onClick={answer('approved')}>
            {operate ? labels.operateConfirm : offerPrefill ? labels.saveChoice : labels.approve}
          </button>
        </div>
      </div>
    </section>
  )
}
