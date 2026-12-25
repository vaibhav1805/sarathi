// Tests for how the side panel fits text to its width (the helpers in register.jsx). The mod's own
// tests (register.test.tsx) need Claude Code to run; these need only Node: `node --test plugin/hooks/fit.test.mjs`.
// They take the helpers out of register.jsx as written, so they test the code the panel runs.

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'

const source = readFileSync(new URL('./register.jsx', import.meta.url), 'utf8')
const from = source.indexOf('// ---- fitting text')
const to = source.indexOf('function clock(')
assert.ok(from > 0 && to > from, 'the fitting helpers are between their marker and clock() in register.jsx')
const { plain, columns, wrap, entryLines } = new Function(
  source.slice(from, to).replace(/^export /gm, '') + '\nreturn { plain, columns, wrap, entryLines }',
)()

const LEAD = '12:34:59 ✎ '
const LONG =
  "research: For casual players on desktop+phone. Novelty can't be proven: claim only 'no prior art found' and " +
  'list the mechanics that were checked against the ten most played browser fighting games.'

test('a short entry stays on one line', () => {
  assert.deepEqual(entryLines('12:33:13 · ', 'expert: finished', 60), ['12:33:13 · expert: finished'])
})

test('a long entry wraps onto more lines and loses nothing', () => {
  for (const wide of [20, 33, 40, 60, 80, 141]) {
    const got = entryLines(LEAD, LONG, wide)
    assert.ok(got.length > 1 || columns(LEAD + LONG) <= wide, `wraps at ${wide}`)
    for (const line of got) {
      assert.ok(columns(line) <= wide, `"${line}" fits in ${wide} columns`)
      assert.ok(!line.endsWith('…'), 'nothing is cut off')
    }
    const words = got.map((line, i) => (i === 0 ? line.slice(LEAD.length) : line.trim())).join(' ')
    assert.equal(words, LONG, `every word is kept at ${wide}`)
  }
})

test('continuation lines start under the text, after the time and the mark', () => {
  const got = entryLines(LEAD, LONG, 60)
  assert.ok(got[0].startsWith(LEAD))
  for (const line of got.slice(1)) {
    assert.ok(line.startsWith(' '.repeat(LEAD.length)) && line[LEAD.length] !== ' ', line)
  }
})

test('on a very narrow panel continuation lines are indented by two columns', () => {
  const got = entryLines(LEAD, LONG, 20)
  for (const line of got.slice(1)) {
    assert.ok(line.startsWith('  ') && line[2] !== ' ', line)
  }
})

test('a word longer than a line is split rather than cut', () => {
  const url = 'https://example.com/' + 'a'.repeat(70)
  const got = entryLines(LEAD, `see ${url} now`, 40)
  assert.ok(got.every(line => columns(line) <= 40))
  assert.equal(got.map(line => line.trim()).join('').replace(LEAD.trim(), '').replace(/\s/g, ''), `see${url}now`)
})

test('colour codes and control characters take no room and are not drawn', () => {
  assert.equal(plain('\u001b[31mred\u001b[0m and\tplain\u0007'), 'red and plain')
  assert.equal(plain('\u001b]8;;https://x.io\u0007link\u001b]8;;\u0007'), 'link')
  const got = wrap('\u001b[1m' + 'word '.repeat(12) + '\u001b[0m', 20)
  assert.ok(got.every(line => !line.includes('\u001b') && columns(line) <= 20))
  assert.equal(got.join(' '), ('word '.repeat(12)).trim())
})

test('wide characters count as two columns', () => {
  assert.equal(columns('日本語'), 6)
  assert.equal(columns('é'), 1)
  assert.equal(columns('é'), 1)
  const got = wrap('日本語のテキストがとても長い場合でも切れません', 10)
  assert.ok(got.every(line => columns(line) <= 10), got.join('|'))
  assert.equal(got.join(''), '日本語のテキストがとても長い場合でも切れません')
})

test('empty text gives one empty line', () => {
  assert.deepEqual(wrap('', 20), [''])
  assert.deepEqual(entryLines(LEAD, '', 40), [LEAD])
})
