# Agent Recovery

**When an automation fails halfway, retrying it can do the same work twice.**
Agent Recovery finds those duplicates before they happen, notices failures as they happen, and re-runs only the work that was really left undone, after a human approves it.

The first target is [n8n](https://n8n.io). The same idea is also tested on an AI assistant that pays for things on the user's behalf.

## What I found (self-hosted n8n, November 2026)

Most tests used a local fake shop / mail API so I could count exactly what happened on the other side; one used a real Google Sheet.

| Situation | n8n built-in behavior | With Agent Recovery |
|---|---|---|
| API returns 503 once, nothing processed | Retry resumes from the failed node, **no duplicates** ✅ | (not needed) |
| 50 emails, request #33 fails with 503 | Retry re-runs the whole node: **99 sent, 49 people get it twice** | 50 sent, **0 duplicates** (only the 1 missing email re-sent) |
| Same, with node "Retry On Fail" (3 tries) | 99 sent, 49 duplicates, and the run is marked **success** | Flagged as high risk by `check.py` before it runs |
| Shipping request processed, but reply arrives after the 5 s timeout | Retry ships again (**2 shipments**). Retry On Fail: **3 shipments**, still marked error | Sees it was already shipped, **sends nothing** |
| AI assistant pays, reply is late (no n8n) | A typical retry loop **charged 3 times and told the user "payment failed"** | Checks first, **charged once**, reports "payment confirmed" |
| One item gets 503 (not written), another is written but times out, and the lookup lags 8 s behind writes | v0.1 trusted the early "not found" and re-sent both: **1 duplicate** | v0.3 re-sends nothing automatically: the written item is found later, the 503 item goes to a human. **0 duplicates**, 1 email left for a human |
| **Real Google Sheets** (via an Apps Script web app): 5 orders written, one reply delayed past the 5 s timeout | All 5 rows were in the sheet, but n8n marked the run failed; Retry wrote all 5 again: **5 duplicate rows**, still failed | Looked up each order in the sheet, found all 5, **sent nothing** |
| Service has no "was this processed?" lookup | Retry: 49 duplicates | Recovery alone can't finish safely (1 email missing, handed to a human). **Adding an Idempotency-Key before the run** makes plain n8n Retry safe: 50 sent, 0 duplicates |

### The timeout case in one picture

![Shipments that actually happened when the shop processed the order but replied after the timeout: n8n Retry 2, Retry On Fail 3, Agent Recovery 1](docs/timeout-before-after.svg)

The shop API processes the shipment immediately but replies after 10 s; the workflow waits 5 s. n8n records a failure each time, so both of its retry options ship again. Agent Recovery asks the shop first, sees the shipment exists, and sends nothing. (Measured on a real local n8n 2.46.6 with v0.1; the current rules make the same decision for this case once the settle window has passed.) Suggested on the [community thread](https://community.n8n.io/t/327579).

Full numbers, execution IDs and notes (in Korean): [`experiments/results_ko.md`](experiments/results_ko.md)

## How it works

| Tool | When | What it does |
|---|---|---|
| `check.py` | Before failures | Reads every workflow and flags side-effect nodes (send, pay, ship…) that have auto-retry on, process many items at once, use short timeouts, or have no Idempotency-Key |
| `watch.py` | As failures happen | Polls n8n every 10 s for new failed executions, builds a recovery plan, sends a macOS notification, and serves an approval page at `127.0.0.1:8100` |
| `chaos.py` | Before you ship | Runs your workflow against a local sink that injects a 503 or a late reply, then reports duplicates and missing items |
| `recover.py` | After a failure | For each item of the failed node, asks the target service "already processed?"; re-sends only the missing ones with an Idempotency-Key; asks before sending |

Design rules:
- **Check before re-sending.** A failure in n8n does not mean nothing happened on the other side.
- **Check every item, not a position.** n8n sends items concurrently, so "the 33rd item failed" is not stable (in one real run it was customer 24).
- **Only re-send automatically when it is provably safe.** That means one of three things: the first attempt already carried the same Idempotency-Key (`"idempotent_first_attempt": true`); the destination clearly rejected the request and an exact, immediately consistent lookup (`"lookup_mode": "strong"`) confirms the item isn't there; or, for a timed-out or unknown request, that lookup says "not there" **and** the destination's own processing limit has passed (`"commit_deadline_seconds"`, e.g. a server-side execution limit), so the original request can no longer commit. A settle window alone is not enough: even with an immediate lookup, "not there" only means "not there yet" while the original request may still be in flight (reproduced by epistemedeus in issue #1). Without a deadline, those items go to a person. A timeout, a bare 503, a lagging "not found", or a malformed lookup answer (`{}`, `"false"`) is not proof that nothing was written, so those items go to a human. These rules came from [feedback on the n8n community forum](https://community.n8n.io/t/327579).
- **Claim before sending.** Each item is claimed with an atomic file create and marked `sending` before the request, so two recovery workers can't send the same item, and a crash between sending and recording leaves a `sending` record for a human to check.
- **Hand a person the request, not just the ID.** Each recovery send is recorded with its exact method, URL, headers and body before it goes out. For items left to a person, `.ar_state/review/<execution>.json` lists why it wasn't sent, the lookup answer, and the first attempt's request. n8n doesn't store the bytes a failed node sent, so that first request is rebuilt from the execution data and labeled as rebuilt. Raised on the forum by BorkoB.
- **A person's decision goes back into the record.** After checking an item by hand, `python3 ar.py resolve <execution> <item> --sent` (sent it or confirmed it arrived) or `--skip` records who decided, when and why. The next `recover` or `watch` shows the item as handled by a person and never asks about it or sends it again, even if the lookup still says "not found". Also asked by BorkoB.
- **Decisions are judged against the workflow as it was at execution time.** Editing a node's URL after a failed run made the plan propose a resend to the new URL even for an item a person had already resolved (found by sameday). Now the plan uses the workflow definition stored with the execution (`workflowData`, n8n 2.47.7+) when present; without it, if the workflow was modified after the run started, nothing is re-sent automatically and those items go to a person.
- **No secrets in the files a person might share.** Review files and claim records are written for someone investigating a failure, and they get passed around (raised by Shem_Losdoc). Before writing, any value from `.env` is replaced by `${NAME}`, and headers, URL parameters and body fields whose names look secret (`Authorization`, `Cookie`, `api_key`, `*_token`, `password`, …) become `[redacted]`. The same applies to file names and to the n8n error text. The `Idempotency-Key` is kept, and it is now a hash of host and path plus the item ID, so it no longer carries the URL itself. Recovery only ever sends `Content-Type` and `Idempotency-Key`; it never copies the node's auth headers.
- **Report only what was observed.** The tool reports how many requests it sent; whether duplicates exist has to be checked in the destination.
- **Never guess.** If the service can't say whether an item was processed, don't send it; hand it to a human.
- **A human approves anything that sends, pays or ships.**
- **n8n is only read.** A read-only n8n API key is enough.

## Try it without an API key

Export a workflow from n8n (⋯ menu → Download), then:

```bash
python3 ar.py check my_workflow.json           # flags risky retry / timeout / missing-key settings
python3 ar.py chaos prepare my_workflow.json   # test copy whose HTTP writes go to a local sink
python3 ar.py chaos serve --fail-nth 33        # in another terminal
# import chaos_my_workflow.json into n8n, publish it, then:
python3 ar.py chaos run http://127.0.0.1:5678/webhook/chaos-my_workflow
```

Python 3 only, no packages. Without an API key, `check` can't see how many items a node sent last time, so it can't flag large batches.

## Try it

Requirements: Python 3 (standard library only), n8n running locally (`npx n8n`), and a read-only n8n API key.

```bash
echo "N8N_API_KEY=your-read-only-key" > .env

python3 experiments/fake_shop.py      # fake shop / mail API on 127.0.0.1:8000
# import experiments/*.json into n8n, then open 127.0.0.1:8000/scenario/3 to pick a scenario

python3 ar.py check                   # find risky settings before anything fails
python3 ar.py watch                   # watch for failures, approve at 127.0.0.1:8100
python3 ar.py list                    # recent failed executions
python3 ar.py recover <execution-id>  # recover one execution by hand
python3 ar.py services                # which services it knows how to check

python3 experiments/agent_checkout_demo.py   # AI assistant payment experiment (no n8n)
python3 experiments/exp6_no_lookup_demo.py   # service without a lookup (simulated n8n behavior)
python3 experiments/exp7_ambiguous_demo.py   # 503 vs committed-but-timed-out, with a lagging lookup
```

### Chaos test before you ship a workflow

Suggested on the forum by someone who had the same incident in production: run an injected-failure test every time a workflow changes.

```bash
python3 ar.py chaos prepare <workflow-id>   # copy of the workflow whose HTTP writes go to a local test sink
python3 ar.py chaos learn <workflow-id>     # optional: learn request shapes from real successful runs
python3 ar.py chaos serve --fail-nth 33     # sink: request #33 gets a 503 (add --late-nth 20 for a late reply, --contract to enforce shapes)
# paste the chaos_<id>.json into n8n and publish it, then one command:
python3 ar.py chaos run http://127.0.0.1:5678/webhook/chaos-<workflow-id>
```

`prepare` adds a `chaos test trigger` webhook to the copy, wired like the original trigger. `run` clears the sink, calls the webhook, waits for the workflow to finish, and prints the verdict. It exits with 0 on pass, 1 on fail and 2 if the test couldn't run, so it can go in CI and run on every workflow change. (`chaos report` and `chaos reset` are there for manual runs.)

On a real local n8n 2.46.6, with a 503 injected at request #33 of a 50-email workflow:

| Workflow | Writes | Verdict | n8n showed |
|---|---|---|---|
| No retry | 50 | **fail**: 1 missing | error |
| Retry On Fail (3 tries) | 100 | **fail**: 49 duplicates | success |
| Retry On Fail + `Idempotency-Key: order-confirm-{{ $json.to }}` | 100 | **pass**: 49 safe retries | success |

`chaos run` reproduced the last two rows from one command each: Retry On Fail without a key exited with **1** (49 duplicates), with the key it exited with **0**. In both runs n8n answered the webhook with 200.

The last row passes only because the sink honors the key, the way a destination that supports idempotency keys would.

**Keeping the sink honest (contract).** A sink that accepts anything can pass a workflow the real API would reject; this was pointed out on the forum by EKH1. `python3 ar.py chaos learn <workflow-id>` reads the workflow's recent successful executions and records, for each write, which fields and types the real API accepted and one real response. Contracts are kept per endpoint in one shared `contracts.json`, so learning from several workflows that call the same API adds up instead of duplicating (suggested by kartike). `chaos serve --contract contracts.json` then answers with that real response and rejects with 400 (and fails the verdict) any request with a missing field, a new field, or a changed type. This is only "the shapes the real API accepted before", not the API's rules: a harmless new field is flagged, and a rule the API changes is missed until you run `learn` again. On a real local n8n 2.46.6 (the fake shop standing in for the real API): `learn` read 15 requests from 3 successful runs; the unchanged workflow passed (exit 0); after changing `amount` to a string and adding a `coupon` field, all 5 requests were rejected with the reason and the run failed (exit 1).

**Four fault types, and which side wrote first.** The sink can inject, by request number (one or a comma list):

| Flag | What the sink does | Remote wrote? | Ordering recorded |
|---|---|---|---|
| `--fail-nth` | answers 503 before writing | no | `fault-before-commit` |
| `--silent-nth` | doesn't write, never answers, closes after `--late-seconds` | no | `fault-before-commit` |
| `--late-nth` | writes, then answers after `--late-seconds` (your timeout fires first) | yes | `commit-before-fault` |
| `--truncate-nth` | writes, then sends half of the JSON body | yes | `commit-before-fault` |

Every request gets a timeline (`received`, `committed`, `fault_injected`, `reply_sent` / `connection_closed`, in ms). `chaos run … --json verdicts.json` (or `chaos report --json`) writes per-item verdicts (`ok`, `ok_safe_retry`, `duplicate`, `missing`, `rejected_by_contract`), whether the remote wrote before the fault, and the raw events, in a stable schema (`agent-recovery/chaos-report/v1`), so two harnesses can be diffed mechanically instead of by screenshot. Both were asked for by ccch713 to compare against his own harness on a production booking flow.

Nothing real is sent during the test: every write goes to the sink. Requests that carry the same `Idempotency-Key` twice count as safe retries. Two identical writes (same method, path and body) that were both recorded count as a duplicate, whether they had no key or a key that changed between attempts (for example `{{ $randomUUID }}`). That can be a false alarm if your workflow is meant to send the same thing twice. Three more cases fail the verdict, all found by feversoul (issue #2): different requests sharing one `Idempotency-Key` (for example the execution ID), which a real destination would drop or reject; items that were never attempted, when you pass `--expect 50`; and a body with a value that changes every attempt (like a timestamp), when you pass `--id-field to` so items are told apart by that field instead of the whole body.

### Tests

```bash
python3 -m unittest discover -s tests -v
```

Regression tests for the cases raised on the forum: malformed lookups, a lookup that lags longer than the settle window, a timed-out write, two workers racing for the same item, and a crash between sending and recording. One test intentionally shows the assumption failing: if a lagging service is misconfigured as `strong`, a duplicate happens.

### Adding a service

`services.json` says, for each URL your workflows send to, how to ask "was this item already processed?":

```json
{
  "name": "My mail API",
  "match": "https://api.example.com/send",
  "id_field": "to",
  "lookup": "https://api.example.com/messages?to={id}",
  "headers": {"Authorization": "Bearer ${MAIL_API_TOKEN}"},
  "exists": "data.found",
  "lookup_mode": "eventual",
  "settle_seconds": 30
}
```

Add `"idempotent_first_attempt": true` only if your workflow already sends the same Idempotency-Key on the first attempt. `{id}` becomes the item's value of `id_field`, `${NAME}` is read from `.env` (keep secrets out of this file), and `exists` is the path to a true/false value in the lookup's JSON. A service without a `lookup` is never re-sent automatically; its items go to a human.

**No "was this processed?" endpoint? You can often make one** (suggested on the forum by Packet_Exchange). If the service stores any field you send (a client reference, tag, or metadata) and has a list or search endpoint, put the item's ID in that field when you send, then search by it:

```json
{
  "lookup": "https://api.example.com/messages?reference={id}",
  "exists": "data",
  "found_if": "any",
  "match": "reference"
}
```

`found_if: "any"` means "found if the list at `exists` is not empty"; an empty list means not found, and anything that isn't a list is treated as unknown. Search and list endpoints are often indexed a little behind the write (seconds, sometimes minutes), so an empty result right after a failure can mean "not indexed yet" (pointed out by Packet_Exchange). With the default `lookup_mode: "eventual"` such items are never re-sent automatically. If you set `"lookup_mode": "strong"`, an empty search result counts as "not found" only after `settle_seconds` have passed, even after a 503; set it from the indexing delay you actually measure. `match` keeps only results whose field equals the ID exactly, for search endpoints that return near matches.

`recover` exits with **3** when any item's outcome is still unconfirmed (waiting for the lookup to settle, handed to a person, no reply to a re-send) and **0** only when every item is confirmed. So a scheduled job can alert on the count of unconfirmed items rather than on n8n's green badge.

`benchmark/` is an earlier simulation comparing three recovery strategies on 24 synthetic failure cases. I wrote the cases and the strategies myself, so its 24/24 score only shows the comparison set-up works; it is not evidence of real-world accuracy.

## Limitations (v0.1)

- Only HTTP Request nodes are recovered.
- Recovery needs the target service to answer "was this processed?". So far that is the fake shop's `/check` and one real Google Sheet behind a small Apps Script web app I wrote (`experiments/sheets_apps_script.gs`). n8n's own Google Sheets / Gmail nodes and services like Stripe are not connected yet. In the Sheets test the late reply was caused on purpose by the script.
- Nodes after the failed node are not continued.
- `lookup_mode`, `settle_seconds` and `commit_deadline_seconds` are assumptions about each service. If a service is set to `strong` but its lookup actually lags, a duplicate is still possible (there is a test that shows this).
- Claims are files in `.ar_state/` on one machine. Workers on different machines or containers don't share them, so this does not stop two separate hosts from sending the same item; that needs a shared store (for example a database row with a unique constraint).
- An item whose previous recovery stopped at `sending` is never re-sent automatically; it is shown as unknown for a human.
- With a lagging lookup and no idempotency key, the tool is safe but incomplete: items it can't prove are left for a human.
- Per-item error output in n8n is not read yet; the experiment for it simulates n8n's behavior.
- Experiments 4–8 were run outside n8n (simulated); experiments 1–3 and the tools were run on a real local n8n.

## My decisions

**Why I chose this problem**
Agent automation is already being used in real life, and I was curious how these systems deal with problems when something goes wrong: how they handle it, re-run the work, and get everything back in sync.

**What surprised me**
I found out that recovery after a failure was already much more developed than I had expected. But I also saw the opposite: when a node failed after 49 of 50 emails had gone out, n8n's Retry sent all 50 again, and with Retry On Fail the run was even marked as a success.

**Why recovery needs human approval**
When there is a mistake or an error, letting the tool decide on its own could cause an even bigger problem. That is why it asks for approval before doing anything.

**What it can't do yet**
I think this tool still needs more research and validation.
