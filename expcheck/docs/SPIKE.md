# T0 spike: what the stock Flagsmith stack actually does

Recorded 2026-11-26 against a local, disposable, unmodified Flagsmith stack. Nothing here touches Flagsmith Cloud.
Every row names its evidence: a file in `../fixtures/` (a real recording, secrets masked) or the source line it was read from.
"Source" rows were read in the running container (`/app/...`) and NOT all confirmed by a run; they are marked.

| Item | Value |
|---|---|
| Server | Flagsmith 2.295.2 (`docker.flagsmith.com/flagsmith/flagsmith:2.295.2`, digest `sha256:48905c664152d8ae2c843ec9cee72ff197e7caff6e91b959bb851a235915ea35`) |
| Compose | upstream `docker-compose.yml` at tag v2.295.2 (identical at v2.294.0), only the Flagsmith image tag changed to `${FLAGSMITH_TAG:-2.295.2}`; Postgres `postgres:15.5-alpine` (`sha256:934be6ae0a5bce0f607a5edc437e6bd606c074e595c28d4897845d6502823104`) |
| Python SDK | `flagsmith` 6.7.0 (pip resolved the newest within `>=6.3,<7`) |
| Ports | API 8000, task processor 8001; `/health` returns 200 about a minute after `up` |

## Answers

| # | Unknown | Answer | Evidence |
|---|---|---|---|
| 1 | Server version | There is NO version endpoint (`/version`, `/api/v1/version/` return the dashboard HTML). Every response carries the header `Flagsmith-Version: 2.295.2`. The adapter must read that header. | `version.json` |
| 2 | Auth schemes | User token: `Authorization: Token <key>`. Organisation (master) API key: `Authorization: Api-Key <key>`. A user token sent as `Bearer` or `Api-Key`, or a master key sent as `Token` or `Bearer`, is 401. Both reach the experiments, results and warehouse routes (200 with the master key on the list, results and warehouse routes). A master key cannot create an organisation: `POST /api/v1/organisations/` answers 500, not 401, so the per-run organisation of row 5 needs a user token. | `error_401.json`, `login.json` (run in the spike) |
| 3 | First admin | Self-registration is open on the stock stack: `POST /api/v1/auth/users/` (email, first_name, last_name, password, re_password) returns 201; `POST /api/v1/auth/login/` returns `{"key": ...}`. A second registration also returned 201. `docker compose exec flagsmith flagsmith createsuperuser` is not needed. | `login.json` |
| 4 | Organisation | `POST /api/v1/organisations/ {"name"}` 201; list is paged `{"count","next","previous","results"}`. Master key: `POST /api/v1/organisations/<id>/master-api-keys/ {"name"}` 201, the key is shown once. A master key is bound to one organisation. | `organisation_create.json`, `organisation_list.json` |
| 5 | **One project per organisation** | A second project in the same organisation returns 403 `You do not have permission to perform this action.` Source: free plan `MAX_PROJECTS_IN_FREE_PLAN = 1`, hard-coded in `app/settings/common.py`, not an environment variable. New organisations are free, so `expcheck run` creates a disposable ORGANISATION `expcheck_<runid>` holding one project. | run (403), source |
| 6 | Cleanup | `DELETE /api/v1/organisations/<id>/` returns 204 with a running experiment inside; the environment's routes answer 403 afterwards. `DELETE /api/v1/projects/<id>/` returns 204 but is a soft delete: the experiment is still readable (200) afterwards. Delete the organisation, not the project. | `organisation_delete.json`, `project_delete.json` |
| 7 | Ingest before any warehouse | `POST /api/v1/events/` with `X-Environment-Key` returns 404 `This environment does not store events in Flagsmith.` | `ingest_404.json` |
| 8 | Warehouse | `POST .../warehouse-connections/ {"warehouse_type":"postgres","config":{"source":"flagsmith_database"}}` returns 201 with `status: connected` at once. `test-warehouse-connection` also returns connected. The list shows `total_events_received`, `unique_events_count`, `last_event_received_at`; `.../<id>/events/` lists distinct event names `{"events":[...],"is_truncated":false}`. | `warehouse_connection_create.json`, `warehouse_connection_test.json`, `warehouse_list.json`, `warehouse_events.json` |
| 9 | Setup payloads | Project, environment, feature (`type: MULTIVARIATE`), keyed option, metric, experiment, start all work with the payloads in the plan. The option needs `"feature": <id>` in its body (else 400 `{"feature":["This field is required."]}`). Running status is the string `running`. | `project_create.json` ... `experiment_get.json` |
| 10 | Which key the SDK uses | The client environment key works for `get_experiment_flag` (remote evaluation) and for events. | run, `sdk_event_post.json` |
| 11 | Dashboard Python snippet, verbatim (no `close()`) | Delivers NOTHING and logs NOTHING. 0 rows reached the database (`experimentation_sdkexperimentationevent`, read with psql). | run |
| 12 | Same with `max_buffer_items=1`, no `close()` | Delivers nothing; logs `WARNING flagsmith.analytics: Event buffer was full: dropped the 1 oldest events`. | run |
| 13 | With `close()` or with `flush_events()` | Both deliver: 2 rows each (`$flag_exposure`, `calc_done`). | run |
| 14 | Wrong environment key | `get_experiment_flag` raises `FlagsmithAPIError("Unable to get valid response from Flagsmith API.")`; event tracking logs `ERROR flagsmith.analytics: Events API refused the environment key with 403, stopping event tracking`. Ingest returns 403 `{"detail":"Invalid or missing Environment Key"}`. | run, `ingest_202_rejected.json` |
| 15 | SDK POST | `POST <events_api_url>v1/events` (no trailing slash), headers `X-Environment-Key`, `Flagsmith-SDK-User-Agent`, `Content-Type: application/json; charset=utf-8`; body `{"events":[{event, feature_name, identifier, value (a string), traits, metadata {experiment_id, sdk_version}, timestamp (ms)}]}`; answer 202 `{"accepted":2,"rejected":[]}`. `track_event(event, identifier, value, traits, metadata)` has NO timestamp parameter. The SDK drops a repeated identical exposure inside one flush interval (source). | `sdk_event_post.json` |
| 16 | Events the server rejects | HTTP 202 with `{"accepted":1,"rejected":[{"index","error"},...]}`: `timestamp: Timestamp is older than 10 days.`; `event: Ensure this field has no more than 256 characters.`; `event: The `$` prefix is reserved.`; `timestamp: Timestamp is too far in the future.` An empty batch is 400 `events must be non-empty`. The SDK counts any status below 400 as delivered and never reads the 202 body (source), so a rejected event disappears with no log line. | `ingest_202_rejected.json` |
| 17 | Refresh | `POST .../results/refresh/` and `.../exposures/refresh/` return 202 with an empty body. Both `as_of` were set 1.8 s after the request (task processor running). A second results refresh within 5 minutes returns 429 `A refresh was requested recently. Try again later. Expected available in 300 seconds.` with `Retry-After: 300`. | `refresh_202.json`, `refresh_exposures_202.json`, `refresh_429.json` |
| 18 | Nothing refreshes by itself | Before any refresh `results` and `exposures` are `null`; after one refresh `as_of` (06:02:47 UTC) was still the same 13 minutes later (read at 06:16 UTC) although new events had arrived in between. | `results_before.json`, `exposures_before.json` |
| 19 | Ground truth equals the dashboard counts | Sent through the SDK: 68 control identities with 14 conversions and 74 treatment identities with 32 conversions (72 + 2 from the delivery runs). The results payload says control n=68 sum=14, treatment n=74 sum=32 (`sum_squares` equals `sum` for an occurrence metric). The exposures time series says 68 / 74 and `excluded_identities` 0. All equal. | `results_after.json`, `exposures_after.json` |
| 20 | Below the floors | With 9 control and 3 treatment identities the payload still carries per-arm `n` and `sum`; only `inference.treatment` is `null`. The floors (50 identities, 5 conversions per arm) withhold the interval, not the counts. | `results_below_floor.json` |
| 21 | **SRM is silently off for the documented setup** | `srm_p_value` was `null` at 142 exposures (above the 100 minimum). Source (`experimentation/services.py` `_expected_variant_shares`): the expected split is read from the ENVIRONMENT DEFAULT allocation of each option (0 here, because the 50% split lives in the experiment rollout), and `srm_p_value` (`stats.py`) returns `None` when any expected share is 0 or below. An upstream TODO says the split should be read from the rollout. So an experiment set up with the official coding-agent prompt's payload never gets an SRM check. Not yet checked: whether the dashboard wizard writes the environment default too. | `results_after.json`, source |
| 22 | `complete` | On 2.295.2 `POST .../experiments/<id>/complete/` without a body is 400 `{"rollout_decision":["This field is required."]}`; with `{"rollout_decision":"control"}` it is 200, `status: completed`, `ended_at` set. On 2.294.0 the body is ignored (source diff, not run). Send the body always. Refresh stays throttled for 5 minutes after the last request, completed or not. | `complete_no_body.json`, `complete_control.json` |
| 23 | Cloud base URL and org-key header | `https://api.flagsmith.com/` and `Authorization: Api-Key <key>` (public docs; matches the local result in row 2). No Cloud call was made. | docs |
| 24 | Time budget | Refresh request to numbers: 1.8 s locally (task processor running). | `results_after.json` |

## Verdict

GO. `results_after` carries per-arm numbers 1.8 s after the refresh request and they equal what was sent. The pipeline can be checked from the outside with the REST routes in `fixtures/` and the SDK path in rows 11-16.

## Changes this spike forces on the plan

- `server_version()` reads the `Flagsmith-Version` response header; there is no endpoint.
- A disposable organisation per run, not a disposable project (row 5). Safety guards apply to organisation and project names.
- `complete` always sends `{"rollout_decision": "control"}`.
- SRM: `expcheck` computes it itself from exposures and the configured split and reports a dashboard `srm_p_value` of `null` as a finding (row 21).
- The dashboard's own Python snippet is a README finding (rows 11-12).
