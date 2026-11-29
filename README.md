<!-- DRAFT: only the video link (the "Video:" marker in the first paragraph) is still to fill. Remove this comment and that marker before the final commit; `git grep -n -F "[[FILL"` and `git grep -n -F "<!-- DRAFT"` from the repo root must print nothing before the repo goes public. The expcheck block below is pasted unedited from the Track 3 session's message of 2026-11-27 (expcheck commit 70608a7); if expcheck/README.md changes, ask that session for a corrected block. On the day, check every line here against both folder READMEs. No line may say expcheck checked or pre-flighted the Production experiment. -->

# A live A/B test on Flagsmith Experimentation, and a tool that checks Flagsmith counts what an app sent

Team PernelKanick's entry for the Flagsmith Experimentation Hackathon (Toggle Wars, 26-29 Nov 2026): one project, two parts. The experiment answers Track 01 (Test Something Real); the tool answers Track 03 (Build on Open Source Flagsmith). Video: [[FILL: link]]

## loan-reality-check: does a worked example in the inputs make people press Calculate? (Track 01)

A one-page education-loan calculator: type five numbers, see the monthly EMI and the total you repay. It carries one live A/B test on a Flagsmith flag, `loan_prefill`. The hypothesis was written into the experiment before launch: "Visitors who land with a worked example already in the inputs press Calculate more often than visitors who land on blank inputs." Live: https://loan-reality-check.onrender.com/ (opening it enrols you, anonymously, in the running experiment). The audience is friends and family reached through group chats, so the sample is small and supportive.

Result, read once on Sat 2026-11-28 at 12:59 IST (planned for 18:00; moved up because no new visitor had arrived since Friday 06:23): no result. 41 identities enrolled (10 of 21 pressed Calculate on the blank page, 11 of 20 on the prefilled page), and Flagsmith shows no number until each arm has 50, so the hypothesis is neither supported nor rejected. A readable 20-point lift would need about 260 visitors; 41 came from 336 people messaged. A later look the same night, at 23:48 IST, showed 42 identities (21 per arm), still below the floor and still no number; the folder README records it as an addendum, not as the claim. Setup steps, the full result and the limits: [loan-reality-check/README.md](loan-reality-check/README.md).

Quick run (Python 3.11). Without a Flagsmith key the app serves the blank page and sends nothing; the Flagsmith dashboard steps for a real run are in the folder README's [Run it](loan-reality-check/README.md#run-it):

```
cd loan-reality-check
python -m venv .venv
. .venv/bin/activate                                  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m flask --app app run --port 5000             # then open http://127.0.0.1:5000/
```

## expcheck: does Flagsmith Experimentation count what your app sent? (Track 03)

An experiment that records nothing looks the same as one waiting for visitors. `expcheck` sends traffic whose answer it already knows through a disposable experiment on a self-hosted Flagsmith, using the real Python SDK, and compares what the platform counted with what was sent. A mismatch is named: the hop that broke and, where the docs' troubleshooting list has an item for it, that item.

```
cd expcheck
docker compose -f compose.yml up -d --wait && pip install -e . && expcheck bootstrap
expcheck run                                                  # nine hops, 9/9 in about 32 s
expcheck run --inject all --compose-file "$PWD/compose.yml"   # plants ten faults: 10 of 10 caught, about 6.5 min
```

Real outputs, the findings and the limits: [expcheck/README.md](expcheck/README.md).

## How this uses Flagsmith

- **Track 01, the flag:** a multivariate flag `loan_prefill` (control value `blank`, variation `prefilled`, split 50/50) decides which page a visitor gets. Delete it and the page visibly changes: nobody sees the example.
- **Track 01, the experiment:** Flagsmith Cloud (Free plan), experiment "Loan prefill (Production)", metric `First calculation` (event `first_calculation`, Occurrence, higher is better), managed warehouse.
- **Track 01, the SDK:** Python `flagsmith` 6.7.0 in `loan-reality-check/app.py`: `get_experiment_flag` reads the flag and records the exposure, `track_event` sends the conversion, `flush_events` runs inside each request. Wiring excerpt: [folder README](loan-reality-check/README.md#how-this-uses-flagsmith).
- **Track 03:** self-hosted Flagsmith (upstream's four-service Docker Compose file, image pinned to 2.295.2), the Experiments REST API and the same Python SDK path: [expcheck/README.md](expcheck/README.md#how-this-uses-flagsmith).

## AI tools used

Claude Code (Anthropic's coding agent) built both parts from the author's instructions, one session per folder: the Flask app in `loan-reality-check/`, the `expcheck` tool in `expcheck/`, and drafts of the READMEs. It also read Flagsmith's documentation and source code to check facts. It had no access to the Flagsmith Cloud account: the author did every dashboard step there, launched the experiment, sent the link to the group chats and read the numbers off the dashboard. For the experiment, the author chose or approved the topic, the hypothesis and the two arms, and wrote down the rule for reading the result, all before launch.

## Simulated data

No scripted traffic was sent to the Production experiment; a few manual test visits from the author's phones are counted in it and disclosed in the folder README. Scripted traffic exists in two places, each labelled: the SIMULATED Development run in `loan-reality-check/`, and the known-answer traffic `expcheck` sends to its own local instance. Neither says anything about people.

## Licence

MIT, see [LICENSE](LICENSE); each folder carries its own copy. Third-party material is credited where it is used: [expcheck/README.md](expcheck/README.md#licence-and-credits).
