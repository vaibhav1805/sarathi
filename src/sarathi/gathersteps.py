"""Context before the contract: the ticket, discovery, the discovery agent and the relevance review.

Split out of commander.py (issue #42); Commander mixes it in.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from . import discover, explore, relevance
from .ticket import Ticket

if TYPE_CHECKING:
    pass


class GatherSteps:
    """Context before the contract: the ticket, discovery, the discovery agent and the relevance review.

    A mixin of Commander: it uses the commander's store, config, backend and echo."""

    def _ticket(self, run_id: str, after: str, repo: Path, ticket: Ticket, graph) -> tuple[str, discover.Discovery]:
        """Record the ticket and what discovery found in the repo (no model, no cost)."""
        n_t = self.store.add_node(run_id, "ticket", f"Read ticket {ticket.key}", after=after)
        self.store.set_node(n_t, "done", ticket.to_dict())
        n_d = self.store.add_node(run_id, "discover", "Find the code, docs and history the ticket touches", after=n_t)
        found = discover.discover(repo, ticket, graph)
        self.store.set_node(n_d, "done", found.to_dict())
        self.echo(f"discovery: {len(found.items)} items for {', '.join(found.terms) or 'no terms'}")
        return n_d, found

    def _ticket_context(self, run_id: str, after: str, repo: Path, ticket: Ticket, found, ctx, explore_on: bool) -> str:
        """The discovery agent when the plan has it, then relevance; hand both to derivation."""
        request = ticket.as_prompt("")
        n_d = after
        if explore_on:
            before = len(found.items)
            n_d = self._explore(run_id, n_d, repo, request, found)
            if self._explore_error:
                self._fx["explore"] = {"changed": False, "how": f"failed: {self._explore_error}", "failed": True}
            else:
                self._fx["explore"] = {
                    "changed": len(found.items) > before,
                    "how": f"{len(found.items) - before} item(s) added to what the repo search found",
                }
        if self.cfg.relevance and found.items:
            n_d = self._relevance(run_id, n_d, request, found)
        ctx.discovery = found.render()
        ctx.gaps = list(dict.fromkeys([*found.gaps, *ctx.gaps]))
        return n_d

    def _explore_prompt(self, run_id: str, after: str, repo: Path, prompt: str, ctx) -> tuple[str, discover.Discovery | None]:
        """A plain prompt: only the agent's findings (the worker reads the repo itself), pruned the same way."""
        found = discover.Discovery(about="request")
        n = self._explore(run_id, after, repo, prompt, found)
        if n == after:
            return after, None
        if self.cfg.relevance and found.items:
            n = self._relevance(run_id, n, prompt, found)
        if found.items:
            ctx.discovery = found.render()
        return n, found

    def _explore(self, run_id: str, after: str, repo: Path, request: str, found: discover.Discovery) -> str:
        """The discovery agent explores what is set up here, read-only; every call is recorded on the plan graph."""
        cfg = self.cfg
        sources = explore.survey(
            repo,
            mcp=cfg.mcp,
            local_tools=cfg.local_tools,
            files=cfg.workspace,
            mcp_home=cfg.mcp_home,
            mcp_configs=cfg.mcp_configs,
            workspace_repos=cfg.workspace_repos,
        )
        self._explore_error = ""
        if not sources.outside_repo():
            return after  # nothing beyond the repo itself, which the worker reads anyway
        n = self.store.add_node(run_id, "explore", "Explore connected tools, local tools and workspace repos", after=after)
        self.store.set_node(n, "running")
        res = explore.ExploreResult(sources=sources)
        budget, cap_info = self._stage_cap(run_id, "explore")
        if self._too_little(budget):
            self._skip_for_money(self._out, run_id, n, "explore", budget, cap_info)
            return n
        box = explore.Toolbox(sources, res.calls)
        try:
            raw, res.cost_usd, res.error = self.backend.explore(
                explore.ask_for(request, found.render() if found.items else ""),
                box,
                max_items=cfg.explore_items,
                max_turns=cfg.explore_turns,
                budget_usd=budget,
            )
            res.items = explore.clean_items(raw, sources, cfg.explore_items)
        except Exception as e:  # a broken server or tool must not stop the run
            res.error = str(e)[:300]
        self.store.add_cost(run_id, n, res.cost_usd)
        for it in res.items:
            found.items.append(
                discover.Item(
                    explore.kind_of(it["source"]),
                    f"{it['source']}: {it['ref']}",
                    f"{it['why']} (via {it['via']})",
                    0.0,
                    [it["summary"]],
                )
            )
        failed = bool(res.error) and not res.items
        self.store.set_node(
            n, "failed" if failed else "done", {**res.to_dict(), "budget": self._budget_used(cap_info, res.cost_usd)}
        )
        self._explore_error = res.error if failed else ""
        if failed:  # optional, so the run goes on; but say so, or "0 items" reads like "nothing to find"
            msg = f"the explore stage failed, so the run goes on without it: {res.error}"
            if self._out is not None:
                self._out.warnings.append(msg)
            self.store.log(run_id, "warning", msg, n)
            self.echo("warning: " + msg)
        denied = sum(1 for c in res.calls if not c.get("allowed"))
        self.echo(
            f"explore: {len(res.items)} items from {len(res.calls)} calls"
            + (f" ({denied} refused)" if denied else "")
            + (f"; error: {res.error}" if res.error else "")
        )
        return n

    def _relevance(self, run_id: str, after: str, request: str, found: discover.Discovery) -> str:
        """Separate reviewers drop what the request does not need; the dropped items stay on the plan graph."""
        n = self.store.add_node(run_id, "relevance", "Drop context the request does not need", after=after)
        res = relevance.review(self.backend, request, found, self.cfg.relevance_threshold)
        self.store.add_cost(run_id, n, res.cost_usd)
        relevance.apply(found, res)
        self.store.set_node(n, "done", res.to_dict())
        self.echo(f"relevance: kept {len(res.kept)}, dropped {len(res.dropped)}")
        return n
