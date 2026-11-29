import test from 'node:test'
import assert from 'node:assert/strict'
import { splitSearchSources } from '../src/searchSources.ts'

test('separates the spoken response from safe reference links', () => {
  const content = '回答です。\n\n[NORN_SEARCH_SOURCES]\n[{"title":"参考","url":"https://example.com"},{"title":"危険","url":"javascript:alert(1)"}]'
  assert.deepEqual(splitSearchSources(content), {
    text: '回答です。',
    sources: [{ title: '参考', url: 'https://example.com' }],
  })
})

test('preserves ordinary and malformed messages', () => {
  assert.deepEqual(splitSearchSources('通常の会話'), { text: '通常の会話', sources: [] })
  const content = '回答\n\n[NORN_SEARCH_SOURCES]\nnot-json'
  assert.deepEqual(splitSearchSources(content), { text: content, sources: [] })
})
