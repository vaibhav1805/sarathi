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
const audit = atom({ plugin: 'sarathi', key: 'audit' }, NOTHING, { shape: 'audit-1' })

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
    const room = Math.max(3, ((e.props.scroll && e.props.scroll.bodyRows) || 24) - 3)
    const rows = now.rows.slice(-room)
    const budget =
      now.budgetUsd === null
        ? 'no cost cap (assisted mode, or waiting)'
        : `spent ${money(now.spentUsd)} of ${money(now.budgetUsd)} · ${money(now.leftUsd)} left`
    return (
      <Box flexDirection="column">
        <Text bold>{cut(now.line || 'No Sarathi run for this repo yet.')}</Text>
        <Text dimColor>{cut(budget)}</Text>
        {now.rows.length > rows.length && <Text dimColor>{`… ${now.rows.length - rows.length} earlier rows`}</Text>}
        {rows.map(row => (
          <Text dimColor={row.kind === 'cost' || row.kind === 'stage'} bold={row.text.startsWith('FAIL')}>
            {cut(`${clock(row.ts)} ${row.kind.padEnd(8)} ${row.text}`)}
          </Text>
        ))}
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
