import { expect, test } from 'claude-code/testing'

const STATUS = {
  source: 'run',
  status: 'running',
  spent_usd: 2.5,
  budget_usd: 10,
  line: 'sarathi · verify · try 1 · $2.50/$10 · 1/2 checks',
  notices: ['sarathi council: scope seat blocks'],
  now: 100,
  audit: {
    left_usd: 7.5,
    rows: [
      { ts: 1, kind: 'stage', stage: 'implement', text: 'implement (try 1) started: Worker', tone: 'head' },
      { ts: 2, kind: 'cost', stage: 'implement', text: 'model call $2.5000', tone: 'money' },
      { ts: 3, kind: 'check', stage: 'verify', text: 'PASS a', tone: 'ok' },
      { ts: 4, kind: 'check', stage: 'verify', text: 'FAIL b: exit 1', tone: 'bad' },
      { ts: 5, kind: 'warning', stage: 'verify', text: 'the budget is nearly spent', tone: 'warn' },
    ],
  },
}

const PANE = {
  plugin: 'sarathi',
  component: 'Pane',
  requestId: 'sarathi-audit',
  props: {
    title: 'Sarathi audit',
    isFocused: false,
    bodyColumns: 60,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 20 },
    view: {},
  },
}

// Each hook here stands for the engine: a call on `$` is answered `{ value }`.
function engine(on, said) {
  on('env.get', () => ({ value: undefined }))
  on('command.register', (_, e) => ({ value: { command: e.name } }))
  on('clock.every', () => ({ value: undefined }))
  on('process.run', () => ({ value: { exitCode: 0, stdout: JSON.stringify(STATUS), stderr: '' } }))
  on('ui.status', (_, e) => {
    said.push(['status', e.text])
    return { value: undefined }
  })
  on('ui.toast', (_, e) => {
    said.push(['toast', e.text])
    return { value: undefined }
  })
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
}

test('a run shows as a line, a toast and audit rows in the panel', async ($, on) => {
  const said = []
  engine(on, said)
  await $.session.start({ cwd: '/repo', surface: 'terminal', isInteractive: true })

  expect(said.some(([kind, text]) => kind === 'status' && text === STATUS.line)).toBe(true)
  expect(said.some(([kind, text]) => kind === 'toast' && text === STATUS.notices[0])).toBe(true)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /left/ }))?.text).toBe('spent $2.50 of $10.00 · $7.50 left')
  expect(await ui.find({ type: 'Text', text: /model call \$2\.5000/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /✗ FAIL b: exit 1/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /✓ PASS a/ })).toBeTruthy()
  // rows are grouped under a header per stage, and the tally reads at a glance
  expect(await ui.find({ type: 'Text', text: /── implement ─/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /── verify ─/ })).toBeTruthy()
  expect((await ui.find({ type: 'Text', text: /pass/ }))?.text).toBe('✓ 1 pass  ')
  expect((await ui.find({ type: 'Text', text: /fail/ }))?.text).toBe('✗ 1 fail  ')
  expect((await ui.find({ type: 'Text', text: /to read/ }))?.text).toBe('! 1 to read  ')
  await ui.unmount()
})

test('with no run the panel says so', async ($, on) => {
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await ui.find({ type: 'Text', text: /No Sarathi run/ }))?.text).toBe('No Sarathi run for this repo yet.')
  await ui.unmount()
})

const LONG_TEXT =
  "research: For casual players on desktop+phone. Novelty can't be proven: claim only 'no prior art found' and " +
  'list the mechanics that were checked against the ten most played browser fighting games.'

test('a long entry wraps onto more lines in the panel instead of being cut off', async ($, on) => {
  const said = []
  engine(on, said)
  on('process.run', () => ({
    value: {
      exitCode: 0,
      stdout: JSON.stringify({
        ...STATUS,
        audit: { left_usd: 7.5, rows: [{ ts: 1, kind: 'note', stage: 'research', text: LONG_TEXT, tone: 'note' }] },
      }),
      stderr: '',
    },
  }))
  await $.session.start({ cwd: '/repo', surface: 'terminal', isInteractive: true })

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  // the first line holds the time, the mark and the start of the entry
  const first = await ui.find({ type: 'Text', text: /✎ research: For casual/ })
  expect(first).toBeTruthy()
  expect(first?.text.length).toBeLessThanOrEqual(60)
  // the end of the entry is on a later line, indented under the text after the time and the mark
  const last = await ui.find({ type: 'Text', text: /fighting games\.$/ })
  expect(last).toBeTruthy()
  expect(last?.text.startsWith(' '.repeat(11))).toBe(true)
  expect(last?.text.length).toBeLessThanOrEqual(60)
  // and no line is cut off with an ellipsis
  expect(await ui.find({ type: 'Text', text: /…$/ })).toBeFalsy()
  await ui.unmount()
})
