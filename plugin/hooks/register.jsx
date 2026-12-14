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

// ---- fitting text to the panel's width: long entries wrap onto more lines, none is cut off ----

// Escape sequences (colours, cursor moves) and other control characters take no columns, and a stray
// one would upset the panel's own drawing, so they are taken out before the text is measured.
const ESCAPES = /\u001b\[[0-?]*[ -/]*[@-~]|\u001b\][^\u0007\u001b]*(?:\u0007|\u001b\\)|\u001b[@-Z\\-_]|[\u0000-\u0008\u000b-\u001f\u007f-\u009f]/g

export function plain(text) {
  return String(text ?? '')
    .replace(ESCAPES, '')
    .replace(/[\t\n\r]+/g, ' ')
}

// Columns a character takes in a terminal: 0 for joiners and combining marks, 2 for wide (East Asian,
// emoji) characters, 1 for the rest.
function columnsOf(ch) {
  const code = ch.codePointAt(0)
  if (code === 0x200b || code === 0x200c || code === 0x200d || code === 0xfeff || (code >= 0xfe00 && code <= 0xfe0f)) {
    return 0
  }
  if (/\p{Mn}|\p{Me}/u.test(ch)) {
    return 0
  }
  if (
    (code >= 0x1100 && code <= 0x115f) ||
    (code >= 0x2e80 && code <= 0xa4cf && code !== 0x303f) ||
    (code >= 0xac00 && code <= 0xd7a3) ||
    (code >= 0xf900 && code <= 0xfaff) ||
    (code >= 0xfe30 && code <= 0xfe4f) ||
    (code >= 0xff00 && code <= 0xff60) ||
    (code >= 0xffe0 && code <= 0xffe6) ||
    (code >= 0x1f300 && code <= 0x1f64f) ||
    (code >= 0x1f900 && code <= 0x1f9ff) ||
    (code >= 0x20000 && code <= 0x3fffd)
  ) {
    return 2
  }
  return 1
}

export function columns(text) {
  let n = 0
  for (const ch of text) {
    n += columnsOf(ch)
  }
  return n
}

// Breaks `text` into lines that fit, at spaces where it can and inside a word only when the word alone is
// wider than a line. The first line may be `wide` columns and the rest `then` (the same unless given).
// Every character but the spaces at a break is kept.
export function wrap(text, wide, then = wide) {
  const roomOf = i => Math.max(1, Math.floor(i === 0 ? wide : then))
  const out = []
  let line = ''
  let used = 0
  const push = () => {
    out.push(line.replace(/ +$/, ''))
    line = ''
    used = 0
  }
  for (const word of plain(text).split(/( +)/)) {
    if (word === '') {
      continue
    }
    const size = columns(word)
    if (word[0] === ' ') {
      if (used > 0 && used + size < roomOf(out.length)) {
        line += word
        used += size
      } else if (used > 0) {
        push()
      }
      continue
    }
    if (used + size <= roomOf(out.length)) {
      line += word
      used += size
      continue
    }
    if (used > 0 && size <= roomOf(out.length + 1)) {
      push()
      line = word
      used = size
      continue
    }
    for (const ch of word) {
      const w = columnsOf(ch)
      if (used > 0 && used + w > roomOf(out.length)) {
        push()
      }
      line += ch
      used += w
    }
  }
  if (line !== '' || out.length === 0) {
    push()
  }
  return out
}

// One entry as the panel's lines: the first starts with `lead` (the time and the mark), and the rest are
// indented to start under the entry's text, so the time column stays clear. On a panel too narrow for
// that, the rest are indented by two columns instead.
export function entryLines(lead, text, wide) {
  const room = Math.max(1, Math.floor(wide))
  const leadSize = columns(lead)
  const indent = room - leadSize >= 12 ? leadSize : Math.max(0, Math.min(2, room - 1))
  const parts = wrap(text, Math.max(1, room - leadSize), Math.max(1, room - indent))
  return parts.map((part, i) => (i === 0 ? lead + part : ' '.repeat(indent) + part))
}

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
    const fit = text => wrap(text, wide)
    const room = Math.max(4, ((e.props.scroll && e.props.scroll.bodyRows) || 24) - 4)
    const count = tally(now.rows)
    const budget =
      now.budgetUsd === null
        ? 'no cost cap (assisted mode)'
        : `spent ${money(now.spentUsd)} of ${money(now.budgetUsd)} · ${money(now.leftUsd)} left`
    const rule = name => {
      const label = plain(name)
      const bar = `── ${label} ${'─'.repeat(Math.max(0, wide - columns(label) - 4))}`
      return columns(bar) <= wide ? bar : wrap(bar, wide)[0]
    }
    // Every entry is drawn in full, wrapped onto as many lines as it needs; when they do not all fit,
    // the newest lines stay and a note counts the lines above them.
    const all = []
    for (const line of lines(now.rows)) {
      if (line.header) {
        all.push({ header: true, text: rule(line.header), start: true })
      } else {
        const look = lookOf(line.row)
        entryLines(`${clock(line.row.ts)} ${look.mark} `, line.row.text, wide).forEach((text, i) =>
          all.push({ look, text, start: i === 0 }),
        )
      }
    }
    let shown = all.slice(-room)
    // Start the shown lines at the top of an entry where that leaves something to show.
    const top = shown.findIndex(line => line.start)
    if (top > 0) {
      shown = shown.slice(top)
    }
    return (
      <Box flexDirection="column">
        {fit(now.line || 'No Sarathi run for this repo yet.').map(text => (
          <Text bold color="claude">
            {text}
          </Text>
        ))}
        {fit(budget).map(text => (
          <Text color="inactive">{text}</Text>
        ))}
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
              {line.text}
            </Text>
          ) : (
            <Text color={line.look.color} bold={Boolean(line.look.bold)}>
              {line.text}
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
