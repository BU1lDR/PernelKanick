# expcheck

[![CI](https://github.com/BU1lDR/PernelKanick/actions/workflows/expcheck.yml/badge.svg)](https://github.com/BU1lDR/PernelKanick/actions/workflows/expcheck.yml)

**Demo video** (both parts of the entry; this tool starts at [1:26](https://youtu.be/rn9Fkr-aOKA?t=86)): https://youtu.be/rn9Fkr-aOKA

**Is your Flagsmith experiment empty because nobody has visited yet, or because the pipeline is broken? `expcheck` tells you which, and names the hop that broke.**

A ground-truth verifier for Flagsmith Experimentation. It sends traffic whose answer it already knows through a disposable experiment on a self-hosted Flagsmith, using the real Python SDK, then compares what the platform counted with what was sent. When a number is wrong it names the hop that broke and, where the docs' troubleshooting list has an item for it, that item.

Built for Track 03 (build on open source Flagsmith) of the Toggle Wars hackathon. Tested against Flagsmith server 2.295.2 and the `flagsmith` Python SDK 6.7.0. Experimentation is in beta upstream: see "Limitations".

This is what a broken pipeline looks like to it. `expcheck run --inject F1` plants one fault on purpose: the experiment's metric listens for `Calc_Done` while the app sends `calc_done`. Flagsmith ignores such an event without an error. `expcheck` names it:

```
server http://localhost:8000   flagsmith 2.295.2
scenario known-lift   N=400   control 20% / treatment 35%   inject F1
 PASS instance      API reachable, token valid, server 2.295.2
 PASS warehouse     connected (flagsmith_database)
 PASS setup         option keys ok, metric Calc_Done, experiment running
 PASS evaluation    400/400 identities enrolled (control 208, treatment 192)
 PASS transport     sent 400 exposures + 109 conversions + 1 canary, warehouse saw 510, canary rejected=0
 FAIL metric-name   metric listens for "Calc_Done"; warehouse has "calc_done" (510 events)
                    Event names must match exactly, case included. Rename the metric's event or the
                    tracked event so both read the same.
                    (docs: run-an-experiment, troubleshooting item 6)
 PASS compute       as_of advanced in 1.0 s
 SKIP attribution   blocked by metric-name
 SKIP stats         blocked by metric-name
result: FAIL (6/9 passed, 1 failed, 2 skipped)   32 s   exit 1
```

## The problem

A Flagsmith experiment shows a number only if four things work, in this order:

1. The app asks Flagsmith which variant a visitor gets. That call also records an exposure (this visitor saw this variant).
2. When the visitor does the thing you measure, the app sends an event named like the metric: a conversion.
3. The events reach the warehouse (on a self-hosted stack, the Flagsmith database).
4. A background worker, the task processor, counts exposures and conversions per variant and computes the lift, its interval and the chance to win.

Each step can fail without an error on screen. The docs say so themselves ([Run an experiment, Troubleshooting](https://docs.flagsmith.com/experimentation/run-an-experiment)):

> The SDKs skip events silently rather than throw.

> Unmatched events are silently ignored.

The way out is a manual 7-item checklist and "To see why an event was skipped, turn on your SDK's debug logging." So an empty dashboard reads the same whether the experiment is waiting for visitors or the pipeline is broken. `expcheck` turns that guess into a measurement: it plants known counts, reads what the platform shows, and any difference is a named failure.

## Words used on this page

- **Variant**: one version of the flag a visitor can get. The control is the original; the treatment is the one under test.
- **Exposure**: the record that a visitor was shown a variant. The app's call to `get_experiment_flag` writes it.
- **Conversion**: an event the app sends when the visitor does the thing you measure, named exactly like the metric.
- **Hop**: one step on the way from the app to the numbers on the dashboard. There are nine, and each has its own check.
- **Ledger**: `expcheck`'s own record of what it sent: which variant each visitor got and who converted. The expected numbers come from it, never from the platform.
- **PASS, FAIL, SKIP**: the hop's check held; it did not hold; it was not run because a hop it depends on failed.

## Quickstart

You need Docker with compose v2, git and Python 3.10 or newer:

```
git clone https://github.com/BU1lDR/PernelKanick.git
cd PernelKanick/expcheck
docker compose -f compose.yml up -d --wait
pip install -e .
expcheck bootstrap
expcheck run
```

`compose.yml` is the stock four-service Flagsmith stack with the image pinned to 2.295.2. `expcheck bootstrap` registers a throwaway user on that local instance and saves its token and its dashboard login (an email and a password) in `./.expcheck.env` (git-ignored; the token and the password are never printed); `expcheck run` reads the token from the folder where you ran `bootstrap`. This is a real run:

```
server http://localhost:8000   flagsmith 2.295.2
scenario known-lift   N=400   control 20% / treatment 35%
 PASS instance      API reachable, token valid, server 2.295.2
 PASS warehouse     connected (flagsmith_database)
 PASS setup         option keys ok, metric calc_done, experiment running
 PASS evaluation    400/400 identities enrolled (control 200, treatment 200)
 PASS transport     sent 400 exposures + 110 conversions + 1 canary, warehouse saw 511, canary rejected=0
 PASS metric-name   calc_done present
 PASS compute       as_of advanced in 1.0 s
 PASS attribution   control 200/40, treatment 200/70: matches ledger
 PASS stats         lift +75.0% (+16.2% to +133.8%, excludes zero), chance to win 99.4%: matches the recomputation
result: PASS (9/9)   32 s   exit 0
```

A run makes 22 REST calls to the Flagsmith API from `expcheck` itself, evaluates 400 identities through the SDK, sends about 510 events (400 exposures, about 110 conversions and one canary; the identities fall into the two arms at random, so the counts move by a few from run to run) and takes about 32 s (`docs/runs/run-pass.json` is a second run of the same scenario). It creates a disposable organisation `expcheck_<id>` and deletes it at the end. `--keep` leaves it: sign in at http://localhost:8000 with the email and password from `./.expcheck.env`, open the organisation, then Experiments, then the experiment. Its Results page shows the same figures the last two hops read from the API (exposures and conversions per arm, the lift with its interval, the chance to win); on one kept run the dashboard and the API gave the same numbers. Exit code: 0 every hop passed, 1 a hop failed, 2 `expcheck` could not judge or could not run. `--json` prints the same report as JSON.

![Results page of the Flagsmith dashboard for a kept run: 196 and 204 exposures, occurrence rates 19.9% and 34.8%, lift +74.9%, credible interval 15.7% to 134.2%, chance to be best 99%](docs/img/dashboard-results.png)

Results page of a kept run (self-hosted 2.295.2; the traffic is synthetic, planted by `expcheck`). The results payload stored for this experiment holds the same figures: 196 and 204 identities, 39 and 71 conversions, lift 0.749, interval 0.157 to 1.342, chance to win 0.993.

## Configuration

`compose.yml` publishes the API and dashboard on port 8000 and the task processor on 8001; both ports must be free. Settings come from environment variables or flags, and a flag wins. The token is never an argument.

| Environment variable | Flag | Meaning | Default |
|---|---|---|---|
| `EXPCHECK_TOKEN` | none | API token of the instance under test | the token `expcheck bootstrap` saved in `./.expcheck.env` (local server only) |
| `EXPCHECK_SERVER` | `--server` | the Flagsmith API to test | `http://localhost:8000` |
| `EXPCHECK_EVENTS_URL` | `--events-url` | where the SDK sends events | `<server>/api/` |
| `EXPCHECK_COMPOSE_FILE` | `--compose-file` | the compose file that runs the instance; fault F8 and `--inject all` stop and start its task processor | none |
| `EXPCHECK_ENVIRONMENT` | `--environment` | `inspect` only: the environment's key from the SDK Keys page | none |

The flags of `run` you will use most: `--n` (identities, 1 to 10000, default 400), `--control-rate` (default 0.20) with `--treatment-rate` (default 0.35) or `--aa` (the same rate in both arms), `--timeout` (seconds to wait for the computation, default 90), `--inject`, `--keep` and `--json`. `expcheck run --help` lists them all. `pip install -e .` also installs the two dependencies: `requests` and the `flagsmith` Python SDK (6.3 up to, not including, 7).

## How this uses Flagsmith

- **Self-hosted Flagsmith**, from upstream's own `docker-compose.yml` (four services: Postgres, a migration job, the API and the task processor). The warehouse is the "Flagsmith database" option, which upstream describes as the way to try experimentation out.
- **The Experiments REST API**: create the metric and the experiment, start it, request `results/refresh/` and `exposures/refresh/`, read `results/`, read the warehouse connection and its event names. Every payload shape lives in one module, `src/expcheck/api.py`, so a change in the beta API is a one-file fix.
- **The Python SDK**: `Flagsmith(..., enable_events=True)`, `get_experiment_flag(feature, identifier)` (this call records the exposure), `track_event(...)` for the conversion, then `flush_events()` and `close()` before exit. This is the path your own app takes, so `expcheck` exercises the same code.
- Delete Flagsmith and `expcheck` has nothing to run: the thing under test is the platform.

## What it checks: nine hops

The expected numbers come from a ledger of what `expcheck` itself sent (the variant the SDK was served for each identity, and which identities converted), never from what the platform stored or computed afterwards. A hop that fails marks the hops that depend on it SKIP instead of printing a second, misleading error.

| Hop | Name | What is checked | Docs checklist item |
|---|---|---|---|
| 1 | instance | the API answers and the token works | prerequisite |
| 2 | warehouse | the environment has a warehouse connection and it is connected | 1 |
| 3 | setup | every option has a key, the metric exists, the experiment is running | 3 |
| 4 | evaluation | every identity gets a variant from `get_experiment_flag` | 2, 4 |
| 5 | transport | the events the warehouse stored equal the events sent, and a canary batch posted directly shows what the server rejects | 5, 7 |
| 6 | metric-name | the metric's event name is among the stored events (case and near-misses are named) | 6 |
| 7 | compute | the results and exposures computations finish (they run on the task processor) | not in the docs list |
| 8 | attribution | per-arm identities and conversions equal what was sent | not in the docs list |
| 9 | stats | the platform's lift, interval and chance to win equal a recomputation from the counts hop 8 proved right | not in the docs list |

The docs' seven checklist items are: 1 warehouse connected, 2 user identified, 3 every variation has a key, 4 identity inside the rollout, 5 buffered events sent before exit, 6 event names match exactly, 7 timestamps inside the window. Hops 2 to 6 cover all seven; hops 7 to 9 check what the list does not.

## Ten faults, planted on purpose

`expcheck run --inject F1` plants one fault, `--inject F1,F5` several. `expcheck run --inject all` is the self-test: one clean control run, then each fault alone. A fault counts as caught only when the hop that owns it FAILS with the cause that names it; the self-test passes only if the control run passes and all ten faults are caught. This is the real output:

```
server http://localhost:8000   flagsmith 2.295.2
self-test   N=400   control 20% / treatment 35%
 control  PASS  9/9 hops passed
 F1  caught hop 6 metric-name   event_name_case
      the metric listens for Calc_Done, the app sends calc_done
 F2  caught hop 5 transport     events_url_unreachable
      the events URL is <server>/nope/
 F3  caught hop 4 evaluation    key_rejected
      the environment key belongs to no environment
 F4  caught hop 3 setup         experiment_not_running
      the experiment is created and never started
 F5  caught hop 8 attribution   conversions_not_attributed
      conversions arrive under another identifier
 F6  caught hop 8 attribution   conversions_not_attributed
      conversions are dated before the first exposure
 F7  caught hop 3 setup         option_without_key
      a variant option has no key
 F8  caught hop 7 compute       task_processor_stalled
      the task processor is stopped
 F9  caught hop 2 warehouse     no_warehouse_connection
      the environment has no warehouse connection
 F10 caught hop 5 transport     events_rejected
      the canary batch holds an old event and a name over 256 characters
result: caught 10/10   390 s   exit 0
```

Two more single-fault runs, as the user sees them (F1 is at the top of this page). F10, events the server drops. The SDK counts any reply below HTTP 400 as delivered and never reads the body, so these vanish without a log line; `expcheck` posts a canary batch directly and reads the reply:

```
server http://localhost:8000   flagsmith 2.295.2
scenario known-lift   N=400   control 20% / treatment 35%   inject F10
 PASS instance      API reachable, token valid, server 2.295.2
 PASS warehouse     connected (flagsmith_database)
 PASS setup         option keys ok, metric calc_done, experiment running
 PASS evaluation    400/400 identities enrolled (control 202, treatment 198)
 FAIL transport     canary rejected by the server: timestamp: Timestamp is older than 10 days.;
                    event: Ensure this field has no more than 256 characters.
                    The server took the request but dropped the event, for the reason shown. The SDK
                    never reads that reply, so such events vanish without a log. Check the name
                    length, the 10 day timestamp window and the field sizes.
                    (docs: run-an-experiment, troubleshooting item 7)
 SKIP metric-name   blocked by transport
 PASS compute       as_of advanced in 1.0 s
 SKIP attribution   blocked by transport
 SKIP stats         blocked by transport
result: FAIL (5/9 passed, 1 failed, 3 skipped)   30 s   exit 1
```

F8, the task processor stopped, so the platform's computation never finishes:

```
server http://localhost:8000   flagsmith 2.295.2
scenario known-lift   N=400   control 20% / treatment 35%   inject F8
 PASS instance      API reachable, token valid, server 2.295.2
 PASS warehouse     connected (flagsmith_database)
 PASS setup         option keys ok, metric calc_done, experiment running
 PASS evaluation    400/400 identities enrolled (control 203, treatment 197)
 PASS transport     sent 400 exposures + 110 conversions + 1 canary, warehouse saw 511, canary rejected=0
 PASS metric-name   calc_done present
 FAIL compute       results and exposures did not finish (as_of never reached the refresh request)
                    The computation never finished. Results are computed by the task processor:
                    check that it is running (docker compose ps) and that
                    TASK_RUN_METHOD=TASK_PROCESSOR.
 SKIP attribution   blocked by compute
 SKIP stats         blocked by compute
result: FAIL (6/9 passed, 1 failed, 2 skipped)   134 s   exit 1
```

## Use it on a real experiment

`expcheck inspect` reads one experiment (GET only; it sends no traffic and changes nothing) and judges it with nine rules, R1 to R9: warehouse connected (R1), running but nobody exposed (R2), the metric's event name absent or misspelled in the warehouse (R3), exposed but zero conversions in every arm (R4), a stale or failed computation (R5), below the 50 identities and 5 conversions floor with an estimate of the time to reach it (R6), sample ratio mismatch (R7), identities that saw more than one variant (R8), an option without a key (R9).

```
read -rs EXPCHECK_TOKEN && export EXPCHECK_TOKEN   # paste a user token (self-hosted) or an organisation API key (Cloud), then Enter: nothing is echoed, and it is never an argument
export EXPCHECK_ENVIRONMENT=...    # the environment's key, from the SDK Keys page
expcheck inspect --server https://api.flagsmith.com
```

On a local instance after `expcheck bootstrap` the token is picked up from `./.expcheck.env`. `expcheck` sends GET requests only to a `flagsmith.com` host and refuses every write there. A Cloud API key made on a Free plan is an admin credential for the whole organisation (the form locks "Is admin" on): give it an expiry, type it into your own terminal, and revoke it afterwards. `inspect` reads the experiment's last computed results; `--refresh` asks a local instance to recompute first.

Real output, on a local experiment that `expcheck run --inject F1 --keep` left behind (so the misspelt metric is planted on purpose; the organisation was deleted afterwards):

```
server http://localhost:8000   flagsmith 2.295.2
experiment 31 expcheck_ce697050_exp   running since 2026-11-26 18:59 UTC
warehouse connected   events 256   exposed 200   data as of 2026-11-26 18:59 UTC
 ERROR R3  the metric waits for the event 'Calc_Done', which is not among the event names
           in the warehouse. Did you mean 'calc_done'? The name list can lag by 5 minutes.
           (data as of 2026-11-26 18:59 UTC)
           Make the event name in the app and in the metric identical, case included, or
           change the metric's event.
           (docs: run-an-experiment, troubleshooting item 6)
 INFO  R6  below the floor of 50 identities and 5 conversions per arm: treatment 101
           identities, 0 conversions; control 99 identities, 0 conversions. (data as of
           2026-11-26 18:59 UTC)
           Nothing is wrong. The dashboard shows no interval until every arm reaches the
           floor: wait for more traffic.
result: errors 1, warnings 0, notes 1   exit 1
```

## Use it in CI

```yaml
- run: docker compose -f compose.yml up -d --wait
- run: pip install -e .
- run: expcheck bootstrap
- run: expcheck run --json > report.json   # exit 1 fails the job, report.json names the hop
```

`.github/workflows/expcheck.yml` in this repository defines the same flow: unit tests on Python 3.10 and 3.12, the self-test (`--inject all`) against the pinned server, and a non-blocking job against `latest` as a canary for upstream changes.

Its first four runs on GitHub-hosted Ubuntu runners (2026-11-27 and 2026-11-28) all passed the unit tests on Python 3.10 and 3.12 (644 passed, 16 live tests deselected, in the last run) and caught 10 of 10 faults against the pinned server 2.295.2 (175 to 281 s). The `latest` canary caught 10 of 10 in the first three (263 to 360 s) and went red in the fourth: one of the 400 evaluations in the F10 scenario raised `FlagsmithAPIError`, hop 4 failed with `evaluation_failed`, and the self-test reported F10 as MISSED instead of passing it. The same log shows read timeouts on event sends, which fits a busy runner: `latest` and 2.295.2 are the same image (identical registry digest, checked on 2026-11-28; upstream's newest release is still 2.295.2), and the pinned job passed in that same run. The canary job is non-blocking, so GitHub still shows that run as passed. `latest` resolved to 2.295.2 in all four runs, so the canary has not yet met newer upstream code.

## Tests

```
pip install -e ".[dev]"
python -m pytest -q              # unit tests: no Flagsmith needed, recorded API replies stand in for the server
python -m pytest -m e2e -v       # live suite: the stack from the quickstart must be up and `expcheck bootstrap` done
```

The unit tests replay recorded replies from `fixtures/` (real responses from the pinned server, secrets masked). The live suite plants each fault against a real instance and asserts that it is caught at its hop (F8 stops the task processor, so it is skipped unless `EXPCHECK_COMPOSE_FILE` points at `compose.yml`); it also runs `inspect` on kept experiments.

## Findings

What the runs showed on 2.295.2. The evidence for each is in [docs/SPIKE.md](docs/SPIKE.md) (the row numbers) and in `docs/runs/`.

1. **The Python snippet the dashboard shows for sending a first test event delivers nothing when run as a script, and logs nothing** (rows 11 and 12). It has no `close()` and no flush; the SDK's worker thread is a daemon and the process exits first. Adding `max_buffer_items=1` makes it log "Event buffer was full: dropped the 1 oldest events" and still delivers nothing. With `close()` or `flush_events()` it delivers.
2. **The server rejects events with HTTP 202 and a `rejected` list, and the SDK never reads it** (row 16): an event older than 10 days, a name over 256 characters, a `$` prefix. Fault F10 above shows `expcheck` catching it.
3. **The sample ratio mismatch check was off for an experiment created through the REST payload of the docs' coding-agent prompt** (row 21): `srm_p_value` was `null` at 142 exposures. Reading upstream's source (`api/experimentation/services.py` at v2.295.2), the expected split comes from each option's environment default allocation, which is 0 when the 50% split lives in the experiment's rollout, and the check returns nothing for a share of 0. The same problem is open upstream, with a second case after completion: [Flagsmith/flagsmith#9128](https://github.com/Flagsmith/flagsmith/issues/9128) (read on 2026-11-27); a comment there reports it on Cloud for a dashboard-created experiment too, which was not checked here. `expcheck inspect` recomputes it (R7) when the platform reports none.
4. **`complete` needs a body on 2.295.x** (row 22): `{"rollout_decision": "control"}`; without it the call answers 400. On 2.294.0 it took none (read in upstream's diff, not run).
5. **There is no version endpoint** (row 1): every response carries a `Flagsmith-Version` header, which is where `expcheck` reads the server version it prints.

## Limitations

- It verifies the pipeline, not your application's code. A flag read in one place and rendered in another, or a visitor ID your app changes between requests, is invisible to it: it uses its own SDK calls.
- Python SDK only. Other SDKs buffer and flush differently.
- `run` does not judge the split between the arms. The ledger takes each identity's variant as the SDK was served it, so a skewed allocation is shown (hop 4 prints the counts) but not failed. The sample ratio check lives in hop 9, only when the platform reports one (finding 3), and in `inspect` (R7).
- Where it ran: the recorded outputs above come from one Windows 11 machine (Docker Desktop, Python 3.11). CI added the unit tests on Python 3.10 and 3.12 and the self-test on an Ubuntu runner with Python 3.12. `expcheck run` itself has not run on Python 3.10 or on macOS, and CI does not run the live pytest suite.
- `run` exercises the self-hosted "Flagsmith database" warehouse only. Other warehouses and the Cloud managed warehouse are not written to; `inspect` can read an experiment on Cloud.
- Beta: upstream changed the experimentation pipeline twice in the three weeks before this was written and releases about daily. `compose.yml` pins 2.295.2, every report prints the server version it ran against, and CI runs `latest` as a canary that may go red.
- A slow machine can make the SDK's 3 s timeout retry a batch the server already stored. Hop 5 then reports `events_duplicated`. This happened once during development on a loaded machine, and once a busy CI runner failed a single evaluation instead (hop 4, `evaluation_failed`; see "Use it in CI"). Run it on an idle machine.
- `--inject all` needs the compose file (`--compose-file`, or `EXPCHECK_COMPOSE_FILE`) because fault F8 stops and restarts the task processor, and it cannot be combined with `--keep`.
- Writes are limited to `localhost`, `127.0.0.1`, `::1` and `host.docker.internal`; another host needs `--allow-remote <host>`, and `flagsmith.com` is never written.
- Sample size: the platform shows no interval until every arm has 50 identities and 5 conversions, so the default is 400 identities.

## Not built yet

- A second SDK path (Node or JavaScript), so the transport hop is also checked against another buffer. `run` uses the Python SDK only.
- A packaged GitHub Action. For now, copy the steps above.
- A PyPI release. For now, install from a clone with `pip install -e .`.

## Licence and credits

Team **PernelKanick**, a solo entry. The root README of this repository covers the whole entry.

MIT, see `LICENSE`. `compose.yml` is the `docker-compose.yml` of [Flagsmith/flagsmith](https://github.com/Flagsmith/flagsmith) at v2.295.2 (BSD-3-Clause, Copyright (c) Flagsmith Ltd) with one change: the image tag is pinned.
