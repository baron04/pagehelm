import {afterEach, describe, expect, it, vi} from 'vitest'
import {examplesFromPage, parseExamples, watchForExamples} from '../src/runtime/examples'

const LIMIT = 40

function whileLoading(run: () => void): void {
  const real = Object.getOwnPropertyDescriptor(Document.prototype, 'readyState')
  Object.defineProperty(document, 'readyState', {configurable: true, get: () => 'loading'})
  try {
    run()
  } finally {
    if (real) Object.defineProperty(Document.prototype, 'readyState', real)
  }
}

describe('page examples parsing and watching', () => {
  afterEach(() => { document.body.innerHTML = '' })

  it('parses trimmed examples in order and rejects malformed lists wholesale', () => {
    expect(parseExamples(JSON.stringify([
      {kind: 'edit', text: ' 把报价单 S00002 确认成销售订单 '},
      {kind: 'query', text: '列出所有待开票的销售订单'},
    ]), LIMIT)).toEqual([
      {kind: 'edit', text: '把报价单 S00002 确认成销售订单'},
      {kind: 'query', text: '列出所有待开票的销售订单'},
    ])
    for (const bad of [
      undefined, '  ', '[]', '{', '{"kind":"query","text":"x"}',
      JSON.stringify([{kind: 'write', text: 'x'}]),
      JSON.stringify([{kind: 'query', text: 'a'}, {kind: 'query', text: 'b'}]),
      JSON.stringify([{kind: 'query', text: 'x'.repeat(LIMIT + 1)}]),
      JSON.stringify([{kind: 'query', text: 'a\nb'}]),
    ]) {
      expect(parseExamples(bad, LIMIT)).toEqual([])
    }
    document.body.innerHTML = `<script type="module" data-woa-bootstrap="/assistant/bootstrap"
      data-woa-examples='[{"kind": "operate", "text": "打开订单列表"}]'></script>`
    expect(examplesFromPage(document, LIMIT)).toEqual([{kind: 'operate', text: '打开订单列表'}])
  })

  it('catches late-inserted bootstrap script while loading and stops when cancelled', async () => {
    const found: unknown[] = []
    whileLoading(() => watchForExamples(document, LIMIT, examples => found.push(examples)))
    expect(found).toEqual([])
    document.body.innerHTML = `<script data-woa-bootstrap="/b"
      data-woa-examples='[{"kind": "edit", "text": "确认销售订单"}]'></script>`
    await vi.waitFor(() => expect(found).toEqual([[{kind: 'edit', text: '确认销售订单'}]]))

    document.body.innerHTML = ''
    const afterStop: unknown[] = []
    let stop = () => {}
    whileLoading(() => { stop = watchForExamples(document, LIMIT, examples => afterStop.push(examples)) })
    stop()
    document.body.innerHTML = `<script data-woa-bootstrap="/b"
      data-woa-examples='[{"kind": "query", "text": "列出订单"}]'></script>`
    expect(afterStop).toEqual([])
  })
})
