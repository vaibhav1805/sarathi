// Sarathi's Claude Code mod: a status line under the prompt, toasts when something changes,
// and a side panel that is an audit of what Sarathi did.
//
// It asks the sarathi CLI where things stand for the session's repo (`sarathi status --json --audit`)
// every few seconds, so the work behind it stays in Python and is tested there (see livestatus.py).
// The line reads like: sarathi · verify · try 2 · $14.20/$200 · 31/35 checks
// Toasts: a new warning, council or security alert, and the run or assisted contract finishing.
// The panel (`/sarathi-audit`, or by itself once a run shows): each stage starting and ending, every
// paid model call with its cost, check results, council and security verdicts, gate decisions and
// what is left of the budget, read from Sarathi's run store. It only reads.
// Sessions that Sarathi itself starts (SARATHI_HARNESS=1) show nothing.

import { atom, read, update } from 'claude-code'

const EVERY_MS = 5000
const PANE = 'sarathi-audit'
const TITLE = 'Sarathi audit'
const NOTHING = { line: '', status: '', spentUsd: null, budgetUsd: null, leftUsd: null, rows: [] }

// Change the tag when the fields change: it declines what an earlier version stored.
const audit = atom({ plugin: 'sarathi', key: 'audit' }, NOTHING, { shape: 'audit-2' })

// A row's tone (set in livestatus.py) picks its colour and its mark. The colours are theme keys,
// so they follow the person's theme.
const LOOK = {
  head: { color: 'claude', mark: '▸', bold: true },
  ok: { color: 'success', mark: '✓' },
  bad: { color: 'error', mark: '✗', bold: true },
  warn: { color: 'warning', mark: '!' },
  money: { color: 'inactive', mark: '$' },
  note: { color: 'suggestion', mark: '✎' },
  gate: { color: 'permission', mark: '◆', bold: true },
  info: { color: 'text', mark: '·' },
  dim: { color: 'inactive', mark: '·' },
}

function lookOf(row) {
  return LOOK[row.tone] || LOOK.info
}

// What the header counts, so the state of a run reads at a glance.
function tally(rows) {
  const count = { pass: 0, fail: 0, warn: 0, files: 0 }
  const last = new Map() // a check's latest result is the one that counts
  for (const row of rows) {
    if (row.kind === 'check' && /^(PASS|FAIL) /.test(row.text)) {
      last.set(row.text.split(' ')[1], row.text.startsWith('PASS'))
    } else if (row.tone === 'warn') {
      count.warn += 1
    } else if (row.kind === 'file') {
      count.files += 1
    }
  }
  for (const ok of last.values()) {
    count[ok ? 'pass' : 'fail'] += 1
  }
  return count
}

// The rows as the panel draws them: a header line each time the stage changes, then that stage's rows.
function lines(rows) {
  const out = []
  let stage = null
  for (const row of rows) {
    const group = row.stage || 'run'
    if (group !== stage) {
      stage = group
      out.push({ header: group })
    }
    out.push({ row })
  }
  return out
}

// Module state lives for the session: the last line shown, the time of the last look
// (so a toast is only for what happened after it), and what the panel last drew from.
let cwd = ''
let since = null
let shown = ''
let drawn = ''
let isBusy = false
let isOpened = false

function clock(ts) {
  return ts ? new Date(ts * 1000).toTimeString().slice(0, 8) : '        '
}

function money(usd) {
  return usd === null || usd === undefined ? '?' : '$' + Number(usd).toFixed(2)
}

async function look($) {
  if (isBusy) {
    return
  }
  isBusy = true
  try {
    const args = ['sarathi', 'status', '--repo', cwd, '--json', '--audit']
    if (since !== null) {
      args.push('--since', String(since))
    }
    const ran = await $.process.run(args)
    if (ran.exitCode !== 0) {
      return
    }
    const body = JSON.parse(ran.stdout)
    since = body.now
    const line = body.line || ''
    if (line !== shown) {
      $.ui.status(line === '' ? undefined : line)
      shown = line
    }
    for (const notice of body.notices || []) {
      $.ui.toast(notice)
    }
    const rows = (body.audit && body.audit.rows) || []
    const next = {
      line,
      status: body.status || '',
      spentUsd: body.spent_usd ?? null,
      budgetUsd: body.budget_usd ?? null,
      leftUsd: (body.audit && body.audit.left_usd) ?? null,
      rows,
    }
    const key = JSON.stringify(next)
    if (key !== drawn) {
      drawn = key
      await update($, audit, () => next)
    }
    if (line !== '' && !isOpened) {
      isOpened = true
      void $.ui.open({ id: PANE, title: TITLE })
    }
  } catch {
    // No sarathi on PATH, or output it could not read: show nothing rather than an error.
  } finally {
    isBusy = false
  }
}

export function register(on) {
  on('session.start', async ($, e, next) => {
    const isHarness = await $.env.get('SARATHI_HARNESS')
    if (!isHarness) {
      cwd = e.cwd
      await $.command.register({
        name: 'sarathi-status',
        description: 'Show where Sarathi stands for this repo',
      })
      await $.command.register({
        name: 'sarathi-audit',
        description: "Open the panel that lists Sarathi's activity for this repo",
      })
      await look($)
      $.clock.every(EVERY_MS, () => look($))
    }
    return next(e)
  })

  on('command.run', { command: 'sarathi-status' }, async $ => {
    const ran = await $.process.run(['sarathi', 'status', '--repo', cwd])
    return { text: ran.exitCode === 0 ? ran.stdout.trim() : 'sarathi is not installed here' }
  })

  on('command.run', { command: 'sarathi-audit' }, async $ => {
    isOpened = true
    await look($)
    const opened = await $.ui.open({ id: PANE, title: TITLE })
    return { text: opened.isPlaced ? 'Sarathi audit panel opened.' : 'Sarathi audit panel is waiting for room to draw.' }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const now = await read($, audit)
    const wide = Math.max(20, e.props.bodyColumns || 40)
    if (e.props.placement === 'widget') {
      return <Text>{now.line || 'sarathi: no run'}</Text>
    }
    const cut = text => (text.length > wide ? text.slice(0, wide - 1) + '…' : text)
    const room = Math.max(4, ((e.props.scroll && e.props.scroll.bodyRows) || 24) - 4)
    const all = lines(now.rows)
    const shown = all.slice(-room)
    const count = tally(now.rows)
    const budget =
      now.budgetUsd === null
        ? 'no cost cap (assisted mode)'
        : `spent ${money(now.spentUsd)} of ${money(now.budgetUsd)} · ${money(now.leftUsd)} left`
    const rule = name => cut(`── ${name} ${'─'.repeat(Math.max(0, wide - name.length - 4))}`)
    return (
      <Box flexDirection="column">
        <Text bold color="claude">
          {cut(now.line || 'No Sarathi run for this repo yet.')}
        </Text>
        <Text color="inactive">{cut(budget)}</Text>
        {now.rows.length > 0 && (
          <Box flexDirection="row">
            <Text color="success">{`✓ ${count.pass} pass  `}</Text>
            <Text color={count.fail > 0 ? 'error' : 'inactive'}>{`✗ ${count.fail} fail  `}</Text>
            <Text color={count.warn > 0 ? 'warning' : 'inactive'}>{`! ${count.warn} to read  `}</Text>
            <Text color="inactive">{`${count.files} file(s)`}</Text>
          </Box>
        )}
        {all.length > shown.length && <Text color="inactive">{`… ${all.length - shown.length} earlier lines`}</Text>}
        {shown.map(line =>
          line.header ? (
            <Text bold color="claude">
              {rule(line.header)}
            </Text>
          ) : (
            <Text color={lookOf(line.row).color} bold={Boolean(lookOf(line.row).bold)}>
              {cut(`${clock(line.row.ts)} ${lookOf(line.row).mark} ${line.row.text}`)}
            </Text>
          ),
        )}
      </Box>
    )
  })

  on('turn.complete', async ($, e, next) => {
    const done = await next(e)
    if (cwd !== '') {
      await look($)
    }
    return done
  })
}
