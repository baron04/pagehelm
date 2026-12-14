import {memo, useLayoutEffect, useMemo, useState} from 'react'
import type {Block} from '../markdown/parse'
import {countCharacters, parseMarkdown} from '../markdown/parse'
import type {Labels} from '../contract/panel'
import {useReveal} from '../state/typewriter'
import {CopyButton} from './CopyButton'
import {DataTable} from './DataTable'
import {Budget, isAllowedOrigin, renderInline} from './inline'

function CodeBlock({block, labels}: {block: Extract<Block, {type: 'code'}>; labels: Labels}): React.JSX.Element {
  const lines = block.value.split('\n')
  const [expanded, setExpanded] = useState(lines.length <= 12)
  const shown = expanded ? block.value : lines.slice(0, 12).join('\n')
  return (
    <figure className="woa-md__block">
      <header>
        <span className="woa-md__lang">{block.lang || 'text'}</span>
        <CopyButton text={() => block.value} label={labels.copy} copiedLabel={labels.copied}
                    className="woa-md__copy" showLabel />
      </header>
      <pre>{shown}</pre>
      {!expanded && (
        <button type="button" className="woa-md__more" onClick={() => setExpanded(true)}>
          {labels.expandAll}
        </button>
      )}
    </figure>
  )
}

function renderBlock(block: Block, key: number, budget: Budget, labels: Labels,
                     allow: (href: string) => boolean): React.ReactNode {
  // Tables render immediately and bypass typewriter animation even in live mode.
  if (block.type === 'table') {
    return <DataTable key={key} block={block} labels={labels} allow={allow} pageSize={20} />
  }
  if (budget.exhausted) return null
  switch (block.type) {
    case 'paragraph':
      return <p key={key}>{renderInline(block.children, budget, allow)}</p>
    case 'heading':
      return block.depth === 2
        ? <h2 key={key}>{renderInline(block.children, budget, allow)}</h2>
        : <h3 key={key}>{renderInline(block.children, budget, allow)}</h3>
    case 'quote':
      return <blockquote key={key}>{renderInline(block.children, budget, allow)}</blockquote>
    case 'rule':
      return budget.take(' ') ? <hr key={key} /> : null
    case 'list':
      return block.ordered
        ? (
          <ol key={key} className="woa-md__list">
            {block.items.map((item, index) => <li key={index}>{renderInline(item, budget, allow)}</li>)}
          </ol>
        )
        : (
          <ul key={key} className="woa-md__list">
            {block.items.map((item, index) => <li key={index}>{renderInline(item, budget, allow)}</li>)}
          </ul>
        )
    case 'code':
      return budget.take(block.value).length
        ? <CodeBlock key={key} block={block} labels={labels} /> : null
  }
}

function countRevealCharacters(blocks: Block[]): number {
  return blocks.reduce((total, block) => (
    block.type === 'table' ? total : total + countCharacters([block])
  ), 0)
}

const STREAM_TABLE_ROW = /^\s*\|(.+)\|\s*$/
const STREAM_TABLE_DELIM = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/

/**
 * Hold back incomplete Markdown table headers, delimiters, or half-written rows during
 * streaming so tables appear only after header + delimiter arrive and grow by whole rows.
 */
export function prepareStreamingMarkdown(source: string): string {
  if (!source) return ''
  const endedWithNewline = source.endsWith('\n')
  const lines = source.split('\n')
  if (endedWithNewline) lines.pop()

  // 1. If the last line is still being written (no trailing newline) and begins a table row,
  // hold that unfinished line back so it never flashes as a raw pipe paragraph.
  if (!endedWithNewline && lines.length > 0 && /^\s*\|/.test(lines[lines.length - 1]!)) {
    lines.pop()
  }

  // 2. If the now-trailing line looks like a table header row (`| A | B |`) without a
  // preceding delimiter/table body, hold it back until its delimiter row also completes.
  while (lines.length > 0) {
    const last = lines[lines.length - 1]!
    if (!STREAM_TABLE_ROW.test(last)) break
    const prev = lines.length >= 2 ? lines[lines.length - 2]! : ''
    if (STREAM_TABLE_DELIM.test(prev) || STREAM_TABLE_ROW.test(prev)) break
    lines.pop()
  }

  return lines.join('\n')
}

export interface AnswerProps {
  text: string
  /** Whether the text came from the model or was projected deterministically by the server. */
  authored: 'model' | 'server'
  live: boolean
  /** True while the turn is actively streaming draft text from the server. */
  streaming?: boolean
  /** Optional starting character count when continuing seamlessly from a streamed draft. */
  initialVisible?: number | undefined
  /** Invoked synchronously after layout whenever buffered reveal advances. */
  onRevealProgress?: ((visible: number) => void) | undefined
  labels: Labels
  allowedOrigins: readonly string[]
}

export const Answer = memo(function Answer(props: AnswerProps): React.JSX.Element {
  const {
    text, authored, live, streaming = false, initialVisible, onRevealProgress, labels, allowedOrigins,
  } = props
  const effectiveText = useMemo(
    () => (streaming ? prepareStreamingMarkdown(text) : text),
    [streaming, text],
  )
  // Parsed once per distinct text, never per frame: catch-up reveal moves a character budget.
  const blocks = useMemo(() => parseMarkdown(effectiveText), [effectiveText])
  const total = useMemo(() => countRevealCharacters(blocks), [blocks])
  const reveal = useReveal(total, streaming, initialVisible)
  const allow = useMemo(() => isAllowedOrigin(allowedOrigins), [allowedOrigins])
  const enter = !streaming && live && authored === 'model' ? 'fade' : undefined

  useLayoutEffect(() => {
    if (!onRevealProgress) return
    if (streaming || !reveal.done || reveal.visible > 0) {
      onRevealProgress(reveal.visible)
    }
  }, [onRevealProgress, reveal.done, reveal.visible, streaming])

  const budget = new Budget(reveal.visible)
  return (
    <div className="woa-md" data-authored={authored}
         data-enter={enter}
         data-streaming={streaming ? 'true' : undefined}
         aria-busy={streaming ? 'true' : undefined}
         onClick={!reveal.done ? reveal.skip : undefined}>
      {blocks.map((block, index) => renderBlock(block, index, budget, labels, allow))}
    </div>
  )
})
