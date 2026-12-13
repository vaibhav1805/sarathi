// The values Sarathi's mod keeps for its drawing. `claude plugin validate` holds the module to this.

export type AuditRow = { ts: number; kind: string; stage: string; text: string; tone?: string }

export type Audit = {
  line: string
  status: string
  spentUsd: number | null
  budgetUsd: number | null
  leftUsd: number | null
  rows: AuditRow[]
}

declare module 'claude-code' {
  interface PluginState {
    sarathi: { audit: Shaped<Audit> }
  }
}
