<!-- DRAFT: only the video link (Licence line, last line) is still to fill. Remove this comment and that marker before the repo goes public. This file never says expcheck checked this experiment. -->

# Loan Reality Check

A one-page education-loan cost calculator that carries one real A/B test in Flagsmith Experimentation. Type five numbers, see the monthly EMI and the total you repay. This folder is the Track 01 (Test Something Real) part of the entry.

**Live:** https://loan-reality-check.onrender.com/ . Opening it enrols you, anonymously, in the running experiment. Please do not point scripted traffic at it; use a local copy and your own Flagsmith environment (see "Run it").

## Quick start

Python 3.11 (tested on 3.11.9). Without a Flagsmith key the app still runs: it serves the blank page, sends nothing, and `python test_app.py` passes its 25 checks. With the client-side key of a Development environment that holds the flag and the metric (dashboard steps: [Run it](#run-it)) it joins an experiment.

```
cd loan-reality-check
python -m venv .venv
. .venv/bin/activate                                  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
export FLAGSMITH_ENVIRONMENT_KEY=<Development key>    # optional; PowerShell: $env:FLAGSMITH_ENVIRONMENT_KEY = "<key>"
python -m flask --app app run --port 5000             # then open http://127.0.0.1:5000/
```

How Flagsmith is used, in four lines (the table, the code excerpt and the wiring risks: [How this uses Flagsmith](#how-this-uses-flagsmith)):
- A multivariate flag `loan_prefill` (control `blank`, variation `prefilled`, split 50/50) decides which page a visitor gets.
- The Python SDK's `get_experiment_flag` reads it once per page load and records the exposure.
- `track_event("first_calculation")`, sent under the same visitor id when the visitor presses Calculate, is the conversion.
- Flagsmith Experimentation compares the two arms. Delete Flagsmith and every visitor gets the blank page.

## The test

> Visitors who land with a worked example already in the inputs press Calculate more often than visitors who land on blank inputs.

That sentence was written into the Flagsmith experiment before launch, verbatim.

- Flag `loan_prefill`, multivariate: control value `blank`, one variation `prefilled`. 50/50, rollout 100%.
- The only difference between the arms: the five inputs hold an example (₹15,00,000 at 9.5%, 2-year course, 6-month moratorium, 7-year repayment) under the line "Example, edit any number", or they are empty. Same layout, same copy, same button.
- Metric `First calculation`: Occurrence of the event `first_calculation`, higher is better, sent by the server when a visitor who holds a valid visit cookie presses Calculate with valid numbers. One metric only.
- It measures first-use friction (does a visitor press the button?), not whether anyone understood the cost.
- Experiment "Loan prefill (Production)", Flagsmith Cloud, environment Production, launched about 12:30 IST on 2026-11-26. Production holds real visitors only; simulated traffic stays in Development and is labelled SIMULATED below.

## Result

**No result.** The experiment reached 41 identities. Flagsmith shows no number until each arm has 50 identities and 5 presses, which with a random 50/50 split takes about 120 identities, and the dashboard says "Collecting data". The hypothesis is neither supported nor rejected.

| | Control (`blank`) | `prefilled` |
|---|---|---|
| Identities exposed | 21 | 20 |
| Pressed Calculate | 10 (47.6%) | 11 (55.0%) |

Dashboard, results as of 28 Nov 2026 07:29 UTC (12:59 IST): "Collecting data"; no winning variation, lift, interval or chance to be best is shown, and there is no sample-ratio warning. A lift computed by hand from the counts above (+15.5%, 95% interval -55.4% to +86.4%) is not shown by the dashboard and is not evidence: the interval spans zero by a wide margin.

What it would take, by simulation (1,000 random 50/50 splits per size, the dashboard's interval formula, 80% power, a blank rate of 47.6%, rounded): a 20-point lift, the planning assumption, needs about 260 visitors in total, and a 10-point lift about 900. This run has 41, which is 12.2% of the 336 group members messaged, so about 1,800 (for the 20-point lift) or 7,000 (for the 10-point lift) more people would have to be reached at that yield.

Read once, on Sat 2026-11-28 at 12:59 IST. The read was planned for 18:00 and moved up because the Render log showed no new visitor since Fri 06:23:46 IST and the dashboard counts were identical at the Friday 12:16 and 23:26 looks, so a change by 18:00 was unlikely. That is an inference, not a lock: a returning visitor leaves no log line.

Reading rule, fixed before launch: a win needs both arms past Flagsmith's floors (50 identities and 5 conversions per arm), no sample-ratio-mismatch warning, and a 95% interval on the lift that excludes zero. The banner saying "winning" is not enough: on the SIMULATED A/A run below it read "56% Winner Probability" with an interval from -36% to +42%. The result was read once, as stated above. Later traffic would go into an addendum, not into the claim.

The looks at the dashboard, all "Collecting data" because neither arm had 50 identities:
- Thu 2026-11-26 23:03 IST (Compute now and Refresh clicked): 40 identities enrolled (20 control, 20 prefilled); 10 of 20 (50.0%) and 11 of 20 (55.0%) pressed Calculate, one of those conversions being the author's own test, arm unknown.
- Fri 2026-11-27 12:16 and 23:26 IST, identical at both: 41 identities (21 control, 20 prefilled); 10 of 21 and 11 of 20.
- Sat 2026-11-28 12:59 IST, the read above: the same counts, 41 identities, 10 of 21 and 11 of 20.

## Run it

You need Python 3.11 (tested on 3.11.9) and a Flagsmith project with Experimentation. Use a Development environment: test or simulated traffic must never reach a real experiment.

1. In Flagsmith, environment Development:
   - Feature `loan_prefill`: multivariate, Control Value `blank`, one variation named `prefilled` (Variation Value `prefilled`, default weight 0), enabled in the environment (the Development rehearsal ran with it on).
   - Metric `First calculation`: Occurrence, Higher is better, event name `first_calculation` (case-sensitive, it must match the app exactly).
   - Experiment on `loan_prefill`: primary metric `First calculation`, split evenly, rollout 100%, then start it. The flag is locked while an experiment runs.
2. Copy the environment's client-side environment key from its SDK Keys page. That is the key type behind every number in this README.
3. Install and start:

```
cd loan-reality-check
python -m venv .venv
. .venv/bin/activate                                  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
export FLAGSMITH_ENVIRONMENT_KEY=<the key>            # PowerShell: $env:FLAGSMITH_ENVIRONMENT_KEY = "<the key>"
python -m flask --app app run --port 5000
```

4. Open http://127.0.0.1:5000/ in a normal browser window. Each new visitor prints one line, `new_visitor arm=control` or `arm=prefilled` (`fallback` means the Flagsmith call failed and the visitor got the blank page; `none` means a flag without a variant). No personal data is printed.
5. On the experiment page click Compute now (exposures) and Refresh (results; at most once every 5 minutes). Nothing refreshes by itself.

Extras:
- `python test_app.py`: 25 checks, no network and no key needed (run it after `pip install -r requirements.txt`).
- `python rehearse.py http://127.0.0.1:5000 130 0.4`: scripted visitors against the local app (N visitors, each with its own cookie jar, pressing Calculate with probability 0.4; a fourth argument sets a different rate for the `prefilled` arm). It refuses any host other than localhost.
- Without a key the app still runs: it serves the blank page, sends nothing and prints `flagsmith=MISSING`.

## How this uses Flagsmith

| Flagsmith piece | What it does here |
|---|---|
| Multivariate feature `loan_prefill` | Decides which page a visitor gets: control `blank`, variation `prefilled`. |
| Experiment "Loan prefill (Production)" | 50/50 allocation, the pre-registered hypothesis, the primary metric, the results. |
| Metric `First calculation` | Occurrence of event `first_calculation`, higher is better. |
| Python SDK `flagsmith` 6.7.0 | `get_experiment_flag` evaluates the flag for the visitor id and records the exposure; `track_event` sends the conversion; `flush_events` inside each request. |
| Managed warehouse (Cloud) | Stores exposures and events; Connected in both environments. |
| Environments | Development = rehearsal (SIMULATED). Production = real visitors only. |

Delete the flag, or cut Flagsmith off, and the page visibly changes: the SDK's default handler serves `blank`, nobody sees the example, and nothing is tracked. The prefilled arm exists only because Flagsmith says so.

The client-side environment key delivered both exposures and conversion events. Checked by counts in the two SIMULATED Development runs below: in the first the dashboard showed 136 exposures and 60 conversions, equal to the 136 visits and 60 presses of Calculate that were made; in the second its 196 and 204 exposures and its 28.1% and 48.5% rates equal the 55 of 196 and 99 of 204 that the app handed to Flagsmith. The server-side key was not tried.

The wiring, copied from `app.py`:

```python
# make_client(): remote evaluation, events on, fail-safe default
    return Flagsmith(
        environment_key=key,
        enable_events=True,
        request_timeout_seconds=3,
        retries=Retry(total=1),
        default_flag_handler=lambda _name: DefaultFlag(enabled=False, value="blank"),
    )

# the exposure read
def read_flag(vid: str):
    try:
        return fm.get_experiment_flag(FLAG_NAME, vid)
    except Exception as exc:  # fm None, network, SDK: the visitor still gets the blank page
        app.logger.warning("flag read failed: %s", type(exc).__name__)
        return DefaultFlag(enabled=False, value="blank")

# index(), GET: the same flag object decides the render
    flag = read_flag(vid)
    prefilled = flag.enabled and flag.value == "prefilled"  # same object decides the render
    resp = make_response(page(prefilled=prefilled))
    if is_new:
        resp.set_cookie("vid", vid, max_age=31536000, httponly=True, samesite="Lax", secure=is_https())
        arm = "fallback" if flag.is_default else (getattr(flag, "variant", None) or "none")
        print(f"new_visitor arm={arm}", flush=True)
    flush()
    return resp

# calculate(), POST: the conversion
    if not is_new and fm is not None:
        try:
            fm.track_event(EVENT_NAME, identifier=vid)
        except Exception as exc:
            app.logger.warning("track failed: %s", type(exc).__name__)
        flush()

# flush()
        fm.flush_events()  # inside the request: a serverless host freezes the process after the response
```

Wiring risks, and what closes each:
- **Unstable visitor id.** An HttpOnly `vid` cookie (uuid4, one year, SameSite=Lax, Secure over HTTPS) is the identifier for both the flag read and the event. A forged or malformed cookie is replaced by a fresh uuid4.
- **Flag read in one place, rendered in another.** One handler reads the flag and renders from that same object.
- **Event never fires, or never matches.** The event name is a constant equal to the metric's event name. A conversion is sent only with a valid `vid` cookie; a POST without one shows the result and sends nothing.
- **Second exposure.** The POST never evaluates the flag. Evaluating it there could record a second exposure and assign an arm to a visitor who was served the blank page after a failed read.
- **Link previews and crawlers.** HEAD requests, empty User-Agents and user agents containing a token from `BOT_TOKENS` (WhatsApp, facebookexternalhit, crawler, spider, curl, python and others) get the blank page with its link-preview tags, no cookie, no flag read and no event. A bare "bot" is not in the list on purpose: it would drop phones such as CUBOT.
- **Flagsmith down or slow.** 3 s timeout, one retry, then the blank page with a 200. Nothing is tracked.
- **Lost events.** `flush_events()` runs inside the request that produced them.
- **Privacy.** Only the anonymous `vid` and the event names go to Flagsmith. The loan numbers are in the POST body only, never in a URL, a log line or a database. There is no database.

## What the sample sizes looked like before launch

Calculated on 2026-11-22, not measured: exact binomial enumeration under a random 50/50 split, the dashboard's own interval formula, floors of 50 identities and 5 conversions per arm. Entries are the chance that both floors are met and the 95% interval excludes zero, by total exposed identities.

| blank -> prefilled | 120 | 150 | 200 |
|---|---|---|---|
| 25% -> 65% | 91% | 99% | 100% |
| 35% -> 70% | 86% | 97% | 100% |
| 15% -> 55% | 74% | 97% | 100% |
| 25% -> 55% | 65% | 87% | 97% |
| 40% -> 60% | 33% | 49% | 69% |
| 25% -> 45% | 19% | 40% | 65% |

With friends and family as the audience, supportive visitors lift the blank baseline, so the planning lift was 20 points, not 40:

| blank -> prefilled | 120 | 150 | 200 | 250 | 300 | 400 |
|---|---|---|---|---|---|---|
| 30% -> 60% (30 pts) | 69% | 88% | 97% | 99% | 100% | n/a |
| 50% -> 80% (30 pts) | 82% | 95% | 99% | 100% | 100% | n/a |
| 35% -> 55% (20 pts) | 29% | 46% | 67% | 80% | 89% | 96% |
| 45% -> 65% (20 pts) | 36% | 52% | 71% | 82% | 90% | 97% |
| 55% -> 75% (20 pts) | 44% | 61% | 77% | 87% | 93% | 98% |
| 45% -> 60% (15 pts) | 17% | 27% | 42% | 54% | 64% | 79% |
| 55% -> 70% (15 pts) | 23% | 33% | 47% | 59% | 69% | 83% |

Below 100 exposed identities no number can appear at all. With 100 identities both arms reach 50 only 8% of the time; with 120, 94.5%. The entry was planned to stand without a readable interval: working wiring, an honest "N of about 120", and the traffic still needed.

## SIMULATED runs (Development, not people)

Everything in this section is SIMULATED traffic in the Development environment, through the Development client-side key only. It shows that the pipeline reads out; it says nothing about people. None of these visitors is in the Production experiment.

### Run 1: A/A, no true difference

- Experiment "Loan prefill (Development rehearsal)", rollout 100%, Control 50 / prefilled 50.
- 130 scripted visitors from `rehearse.py` against the local app, each with a fresh cookie jar. Planted rate: 40% press Calculate in both arms, so it is an A/A run with no true difference. 59 of the 130 pressed Calculate; 64 saw the prefilled page.
- Plus 6 hand-made visits (one curl visit with a Calculate, one browser visit, one key check, three requests that were in flight when the local server froze), giving 136 identities enrolled.
- Reading (results as of 12:03 IST on 2026-11-26): Control 69 exposures, 43.5% pressed Calculate (30); prefilled 67 exposures, 44.8% (30); lift +3.0%; 95% interval [-36.3%, 42.2%]; chance to be best 56%. The interval spans zero, as it should. Recomputing the interval by hand from n and the conversion counts with the documented formula gave the same figures.
- The dashboard's banner said "56% Winner Probability ... Consider rolling out prefilled to all users" on this A/A run. The banner is not the evidence; the interval is.
- Split check by hand: |69 - 67| = 2 against a limit of 2 x sqrt(136) = 23. The dashboard showed no sample-ratio figure for this setup, so this check is manual: more than 2 x sqrt(N) apart is a problem.
- A few more Development visits followed (two on the deployed instance while it still held the Development key, one smoke test); they are not in this reading.

### Run 2: planted lift

- Experiment "Loan prefill (Development, SIMULATED planted lift)", started 2026-11-27: same flag, same metric, same hypothesis sentence, rollout 100%, Control 50 / prefilled 50.
- 400 scripted visitors from `rehearse.py`. Planted rates: 25% press Calculate on the blank page, 45% on the prefilled page, a true relative lift of +80%. The pressing decisions come from a fixed random seed; the arms come from Flagsmith. They went through the real `app.py` on a free local port, 18:02 to 18:06 IST on 2026-11-27, served by a small wrapper that is not in this repository: it refuses to start unless the experiment on the key is a Development one whose name says SIMULATED, and it wraps the app's two Flagsmith calls only to count them (they run unchanged). A read-only check of 20 identities ran first; it records no exposure.
- What the app handed to Flagsmith: control 196 exposed, 55 pressed (28.1%); prefilled 204 exposed, 99 pressed (48.5%). Both rates sit about 3 points above the planted ones, which is sampling noise. `rehearse.py` reported 154 presses (55 + 99) and 204 example pages; no visitor fell back to the blank page and no warning was logged.
- Reading (results as of 12:45 UTC, 18:15 IST, on 2026-11-27; exposures as of 12:44 UTC): 400 identities enrolled, lift +72.9%, 95% credible interval [27.0%, 118.9%], chance to be best shown as "> 99%" (the tile caps its display; the documented formula gives 99.9%), banner "> 99% Winner Probability Confirmed". Recomputing the interval with the documented formula from 196, 55, 204 and 99 gives the same figures. No sample-ratio warning: 196 against 204 is a difference of 8 against a limit of 2 x sqrt(400) = 40. The planted +80% lies inside the interval.
- Under the reading rule above (both floors met, no sample-ratio warning, interval excludes zero) this is a win, for a difference that was put there on purpose. A calculation by simulation (10,000 random 50/50 splits, the dashboard's formula; not measured here) puts the chance of such a readout at about 97% for 400 visitors with these planted rates, so the run checks the wiring; it is not evidence about the method or about people.
- The experiment was left running. Nothing else uses the Development key.

## Visitors and reach

- Messaged: 336 members of three group chats (69 + 232 + 35) on 2026-11-26: the 69-member group by 13:10 IST, the other two by 14:11 IST (exact send times were not recorded). Each group is counted as its member count; overlap between the groups and how many opened the link are unknown. Nothing was sent after 14:41. Asked at about 13:00 IST on 2026-11-28, the author reported that no later message was sent and that the link had not been opened from any of their devices since 14:41 on the 26th.
- Enrolled in Production at the Saturday read (2026-11-28 12:59 IST): 41 identities. Three are the author's known test identities and a fourth (below) may be one, so 37 or 38 real visitors: 11.0% to 11.3% of the members messaged (12.2% counting every identity). The first group gave 13% in its first 50 minutes, the two later groups about 7% at the 14:41 check.
- Most arrivals fell between 13:08 and 14:56 IST. After that came single visitors at 15:27, 17:23, 21:06 and 21:07, and on Friday one more at 06:23 (control). Nobody new arrived between 06:24 and 23:26 IST on Friday. On Saturday, searching the Render log for `new_visitor` over its shortest window (the last 24 hours, which reaches back to about 13:00 IST on Friday) found no matching line up to the 12:59 IST read.
- The dashboard's per-arm exposure counts equalled the `new_visitor` counts in the Render logs at three checks (7/5 at 13:56, 16/14 at 14:41, 17/19 at 17:00 IST). Since the 19:25 read the dashboard has been one control identity above the logs (18/20 against 17/20 at 19:25, 20/20 against 19/20 at 23:03, 21/20 against 20/20 at 12:16 and again at 23:26 IST on Friday). Cause unknown; the author reports not opening the link from any device between 17:00 and 19:25 or at 21:06-21:08. The log line is printed only when a visit cookie is issued, so a returning browser that got its cookie before the launch (an old tab on one of the author's devices, for instance) is exposed without a line. The dashboard is never below the logs, so no visit that printed a line was lost. On Saturday at 12:59 IST the dashboard still showed 21 and 20. The Render log can only be filtered to the last 24 hours, which no longer reaches back to Thursday's lines, so the offset could not be counted again.
- **Addendum, after the Saturday read (not part of the claim, per the reading rule).** At about 23:20 IST on 2026-11-28 the Render application log, searched for `new_visitor` over the last 24 hours, held one line: 19:13:39 IST, `arm=prefilled`. That is a new identity shown the example page, after the 12:59 read and not in the 41. The author did not report a visit at that time, and who it was is unknown (a late recipient, a forward, or a scanner without a bot token). The results were recomputed at 23:48 IST (the page's "As of" stamp read 28 Nov 2026, 18:18 UTC). In the Flagsmith source for that version only the Refresh and Compute-now actions start a computation, so this was a manual refresh. It showed 42 identities enrolled, 21 per arm; 10 of 21 (47.6%) pressed Calculate on the blank page and 12 of 21 (57.1%) on the prefilled page. Against the 12:59 read that is one more prefilled identity (the 19:13 visitor) and one more prefilled conversion, which cannot be attributed to that visitor or to a returning prefilled identity. The page still said "Collecting data" and showed no lift or interval. Both arms are below the 50-identity floor, so the outcome stays "below the floor" and the claim above is unchanged.

## Limitations

- **Audience.** Friends and family reached through group chats: supportive, not representative. Some will press Calculate on a blank form as a favour. The planned blank baseline was 25-45%; at the Saturday read the observed rates were 47.6% (blank, 10 of 21) and 55.0% (prefilled, 11 of 20), so if the true blank rate is near 50%, a 20-point lift would mean about 70%.
- **Not a bank quote.** The example numbers are placeholders. The model treats the full amount as paid out on day one, which overstates interest against tranche disbursal, assumes a fixed rate, and ignores fees and tax benefit. Not financial advice; the page says so.
- **What it measures.** Pressing the button, not understanding the cost.
- **Bot filter.** A list of user-agent substrings. A scanner that carries none of them is counted as a visitor.
- **Identity.** One cookie per browser: one person on two browsers is two identities and may see both arms. A visitor who blocks cookies gets the page and can calculate, but every page load enrols a new identity that can never convert (the Calculate press carries no valid cookie, so no event is sent). Such identities fall into either arm at random, so they pull both conversion rates down and favour neither.
- **Test identities in Production (cannot be removed: Flagsmith's counting has no identity filter).** The author's first phone visit at 12:30:42 IST created two identities in the same second (one control, one prefilled; cause unknown) and one test conversion (arm unknown); a controlled visit from a second phone at 13:03:32 created one identity. A possible fourth: since the 19:25 read the dashboard counts one more control identity than the logs show (see "Visitors and reach"); the author reports not opening the link from any device between 17:00 and 19:25, so it is not a deliberate visit. A device that still held a cookie from before the launch and reloaded an old tab would explain it, and so would a dropped log line. Unresolved: the missing line cannot be recovered from the logs. On Friday, at 12:16 and 23:26 IST, the offset was still +1. On Saturday the dashboard counts were unchanged (21 and 20), but the log no longer reaches back far enough to count again, so whether the offset is still +1 was not re-measured. The Production warehouse also holds the dashboard's own `test_custom_event`.
- **Close visits.** Two or more new visitors within 7 seconds, from the logs up to 23:26 IST on 2026-11-27 (every pair below is on 2026-11-26 and none is after 15:00; the one new visitor on Friday, at 06:23, came alone): 12:30:42 (the test pair above), 13:34:42 and :47 (both control), 14:02:40 and :44 (both prefilled), 14:09:07, :14 and :21 (control, prefilled, prefilled), 14:17:24 and :26 (both control), 14:56:24, :27 and :29 (all prefilled). Cause unknown: group members opening together, a reload, or a scanner without a bot token. If both requests of a pair come from one browser, the browser keeps one cookie, and a later Calculate can be credited to an arm that visitor did not see; the loss is at most the share of visitors who pair. Pairs more than a second apart are invisible in the logs, so every count here is a lower bound. On Saturday, up to the 12:59 IST read, the last 24 hours of the log hold no new visitor, so no pair.
- **A flag edit that reached Production (Friday 2026-11-27).** While recording a clip of the Development flag being edited, the author changed the value of the `prefilled` variation by mistake twice: from about 15:08 to at most 15:16 IST and from about 15:29 to at most 15:31 IST (about 9.5 minutes together). Both times it was restored. A variation's value belongs to the flag, so every environment shares it; only the percentage split is per environment. For those minutes a visitor assigned `prefilled` in Production would have been served the blank page, while the exposure still recorded `prefilled` (the exposure carries the variation's key, which did not change). The Render log has no `new_visitor` line between 06:24 and 23:26 IST on Friday, so no first visit fell inside either window. Returning visitors print no line, so one who came back during those minutes cannot be ruled out; such a visitor stays counted as prefilled. The restored value is the one the Development planted-lift run (18:02 to 18:06 IST) served: example page to all 204 of its prefilled-arm visitors (Run 2).
- **Beta.** Tested on a Flagsmith Cloud Free account (server 2.295.2 as seen on 2026-11-26) during the hackathon. Experimentation is in beta; the organisers told entrants it is included in free accounts.
- **Deployed code.** The live service runs commit `759cbc8`, committed at 11:27 IST on 2026-11-26, about an hour before the Production launch. No application code has changed since: `app.py`, `requirements.txt`, `rehearse.py` and `test_app.py` are identical to that commit. Checked on 2026-11-28: `git diff --stat 759cbc8 HEAD -- loan-reality-check` lists only `README.md` and `LICENSE`.

## Deployed setup

- Render Free web service `loan-reality-check`, Singapore, root directory `loan-reality-check/`, Python 3.11.9 (`PYTHON_VERSION`), build `pip install -r requirements.txt`, start command `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 30`, health check `/healthz`.
- `FLAGSMITH_ENVIRONMENT_KEY` is the Production client-side key, set in Render's environment. No key is in this repository.
- Free instances sleep after 15 idle minutes, so an UptimeRobot monitor sends `HEAD /healthz` every 5 minutes. `/healthz` never calls Flagsmith, so the monitor enrols nobody.
- Auto-deploy is off; a deploy happens only through Render's Manual Deploy button.

## Licence

MIT, see `LICENSE`. Video: [[FILL: link]].
