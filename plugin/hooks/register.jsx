// Sarathi's Claude Code mod: a status line under the prompt, and toasts when something changes.
//
// It asks the sarathi CLI where things stand for the session's repo (`sarathi status --json`) every
// few seconds, so the work behind it stays in Python and is tested there (see livestatus.py).
// The line reads like: sarathi · verify · try 2 · $14.20/$200 · 31/35 checks
// Toasts: a new warning, council or security alert, and the run or assisted contract finishing.
// Sessions that Sarathi itself starts (SARATHI_HARNESS=1) show nothing.

const EVERY_MS = 5000

// Module state lives for the session: the last line shown, and the time of the last look,
// so a toast is only for what happened after it.
let cwd = ''
let since = null
let shown = ''
let isBusy = false

async function look($) {
  if (isBusy) {
    return
  }
  isBusy = true
  try {
    const args = ['sarathi', 'status', '--repo', cwd, '--json']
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
      await look($)
      $.clock.every(EVERY_MS, () => look($))
    }
    return next(e)
  })

  on('command.run', { command: 'sarathi-status' }, async $ => {
    const ran = await $.process.run(['sarathi', 'status', '--repo', cwd])
    return { text: ran.exitCode === 0 ? ran.stdout.trim() : 'sarathi is not installed here' }
  })

  on('turn.complete', async ($, e, next) => {
    const done = await next(e)
    if (cwd !== '') {
      await look($)
    }
    return done
  })
}
