# Cross-service changes

Seen from one service, an API change often looks trivial. The callers are what
break. With a [crossdep](https://github.com/vaibhav1805/crossdep) database,
Sarathi makes the goal contract account for every caller before any code is
written.

**On this page:** [Setup](#setup) · [The three steps](#the-three-steps) · [Walkthrough: robot-shop](#walkthrough-robot-shop) · [Protecting one test or function](#protecting-one-test-or-function) · [Limits](#limits)

## Setup

The short way: `sarathi init --workspace <folder of repos>` downloads crossdep
(the release Sarathi pins, 0.2.4, checksum checked), scans every repo and points
Sarathi at the graph ([details](claude-code.md)). By hand:

1. Install crossdep and scan your repos: `crossdep scan ~/src/shop --db crossdep.db`.
2. Make the database and binary visible to Sarathi: pass `--crossdep-db`, set
   `$CROSSDEP_DB`, or put `crossdep.db` in the repo root, and keep `crossdep` on
   `PATH`.

Without crossdep, Sarathi still works; it just has no callers to check.

**Keeping the graph current.** In a workspace set up with `sarathi init`, every
run checks, without fetching, whether a repo has new commits or uncommitted edits, or the folder has new or removed
repos, and rescans first when it does (`--no-refresh` skips that).
`sarathi refresh` also runs `git fetch` in each repo, with your git credentials,
and warns about repos behind their upstream; it never pulls, merges or checks
out. Neither calls a model. See
[keep the graph fresh](claude-code.md#keep-the-graph-fresh).

**crossdep version.** Sarathi pins crossdep 0.2.4: `sarathi init` downloads it
unless you pass `--crossdep-version` or your own binary. CI and the "Real model
demo" workflow install v0.2.4 too.

## The three steps

1. **Before the contract.** Sarathi asks crossdep who calls the services your
   prompt names, up to two hops (`--impact-depth`), and finds the real call
   sites: gateway routes such as `/api/payment/`, `http://payment:` URLs,
   `PAYMENT_HOST` variables. The model writing the contract sees each caller
   with file-and-line evidence, and can use crossdep's MCP tools
   (`get_dependents`, `get_edge_evidence`, `get_edge_code`, ...). Callers are
   looked up when the prompt uses crossdep's name for the service, or when
   ticket discovery finds the service. Callers found also add the `impact`
   reviewer to both [council](council.md) gates.
2. **After the contract.** The contract lists the `services` it changes. Every
   caller of those services needs a blocking check marked
   `"protects": "caller->service"`, or a waiver with a reason. If one is missing,
   the contract goes back to the model once with the gaps and their evidence. If
   it is still missing, the run stops before any code is written. This applies
   to saved contracts too.
3. **After each attempt.** Sarathi adds an `impact-scope` check. It maps the
   changed files to services; a changed service that has direct callers, and
   that the contract neither declares nor protects as a caller, fails the run.

**Same service name in two repos.** crossdep 0.2.3 and later keep them apart.
When two scanned repos both deploy a `user` service, the graph holds
`robot-shop/user` and `sock-shop/user`; a name only one repo uses stays plain
(`web`). Sarathi works with those ids directly. A request or ticket that says
only `user` means the `user` in the repo you run Sarathi in, or every repo's
`user` when yours has none. The contract must name services by their graph id,
and `sarathi init` and `sarathi refresh` list every name found split this way,
including databases, caches and brokers such as a shared `rabbitmq`. Two repos
sharing a name are tested against a fake crossdep only; CI's robot-shop demo is
a single repo.

With crossdep 0.2.2 or earlier (`--crossdep-version` or your own binary), the
graph keeps one node per name, so the second repo's manifests attach their edges
to the first repo's `user`
([crossdep#2](https://github.com/vaibhav1805/crossdep/issues/2)). Sarathi still
guards against that there: a repo whose files list a service's own
dependencies, other than the service's home repo, is taken to deploy a service
of that name. A caller whose evidence comes only from such a repo is set aside
as unverified. The contract model sees it listed apart, it needs no check, and
it does not count in the scope check. Real callers from other repos (a mobile
app calling `payment`) are kept. `sarathi init` warns when it finds such names.

## Walkthrough: robot-shop

[robot-shop](https://github.com/instana/robot-shop) is a microservices demo
shop. The prompt: rename payment's `/pay/<id>` route to `/checkout/<id>`.
Inside the payment service, that is a one-line change.

crossdep shows that `web` calls payment through its nginx `/api/payment/` route,
and that two load generators (`load` and `load-gen`) call `web`. A payment-only
contract would accept an attempt that leaves all three posting to the old route.

In the real-model run that passed, the model's first draft left out web and
load-gen, so Sarathi sent it back. The second draft checked every caller:

<p align="center">
  <img src="images/robot-shop-callers.svg" alt="Who calls payment in robot-shop when its /pay/<id> route is renamed to /checkout/<id>. web calls payment through nginx's /api/payment/ route (1 hop) and is covered by web-calls-checkout and web-nginx-proxy-intact. load, a Kubernetes deployment, and load-gen, the load generator script, call web (2 hops). load is covered by load-k8s-intact; load-gen by loadgen-calls-checkout and loadgen-compose-intact. A note: a caller with no check and no waiver sends the contract back to the model once, and if it is still missing, the run stops before any code is written." width="800">
</p>

The model also wrote its own test for the new route, because robot-shop has
none. The worker passed all 12 checks on its first attempt; the full story,
including the three runs that failed first, is in
[evidence](evidence.md#robot-shop-with-a-real-model).

Try the scripted version (free, needs network access to fetch robot-shop at a
pinned commit, and crossdep: on your `PATH`, or the checksum-checked copy
`sarathi init` downloads to `~/.local/state/sarathi/bin/crossdep`, passed with
`--crossdep`):

```bash
python examples/robot_shop_demo.py              # scripted model
python examples/robot_shop_demo.py --real --contract-only   # real model, contract only
```

In the scripted run, a payment-only contract is sent back for its missing
callers, and the worker is sent back until the web and load-generator call sites
change. CI runs it on every push.

## Protecting one test or function

A protected path can name a single function instead of a whole file, so the
worker can still add tests next to it:

```
tests/test_slugify.py::test_basic            # pytest node id (also Class::method; [params] ignored)
src/app/gate.py::Gate.check                  # a Python method as Class.method
cart/cart_test.go::TestAddItem               # Go
web/cart.spec.js::adds an item               # a JS it()/test() title
src/test/java/CartTest.java::addsItem        # Java or Kotlin method
```

Sarathi fingerprints each one before work and adds a blocking check that it is
still unchanged. An entry it can't find would guard nothing, so the run stops at
the contract, before any work, and names the entry to fix.

A Graphify `graph.json` in `graphify-out/` is mentioned in the context too.

## Limits

- Sarathi enforces that every caller has a check, not that the check is strong.
  In robot-shop the caller checks are text checks on the call sites; a stronger
  check would start the services.
- Call-site detection is pattern-based (routes, URLs, host variables). Callers
  that use a generated client or a message queue are found only through
  crossdep's edges, without line-level call sites.
- crossdep can have two names for one service: v0.2.1 lists robot-shop's
  `load` and `load-gen` apart, and v0.2.3 and later fold them into `load-gen`. When
  both show up, the contract needs a check or waiver for each.
- `impact-scope` looks one hop deep and compares against HEAD, so changes
  already in the working tree count as the worker's.

**Next:** [Evidence](evidence.md)
