import contextlib
from datetime import datetime, timezone

import pytest
import requests

from expcheck.api import (
    AdapterMismatch,
    Environment,
    Experiment,
    FlagsmithApi,
    Organisation,
    Project,
)
from expcheck.safety import SafetyError
from expcheck.stats import Inference, VariantStats
from tests.unit.fake_session import ENV_KEY, VERSION, FakeSession, fixture

BASE = "http://localhost:8000"
TOKEN = "tok-secret-123"
ENV = ENV_KEY
ORG = Organisation(1, "expcheck_x")

WRITES = [
    ("create_organisation", ("expcheck_x",)),
    ("create_project", (1, "expcheck_x")),
    ("create_environment", (1, "expcheck_x")),
    ("create_warehouse_connection", (ENV,)),
    ("test_warehouse_connection", (ENV, 1)),
    ("create_feature", (1, "expcheck_x_flag")),
    ("add_option", (1, 1, "treatment", "treatment")),
    ("create_metric", (ENV, "expcheck_m", "calc_done")),
    ("create_experiment", (ENV, "expcheck_e", 1, 1, {1: 50})),
    ("start_experiment", (ENV, 1)),
    ("complete_experiment", (ENV, 1)),
    ("refresh_results", (ENV, 1)),
    ("refresh_exposures", (ENV, 1)),
    ("delete_organisation", (ORG,)),
]
READS = [
    ("server_version", ()),
    ("probe", ()),
    ("list_organisations", ()),
    ("get_experiment", (ENV, 1)),
    ("list_experiments", (ENV,)),
    ("get_feature", (1, 1)),
    ("list_metrics", (ENV,)),
    ("list_warehouse_connections", (ENV,)),
    ("get_warehouse_events", (ENV,)),
    ("get_results", (ENV, 1)),
    ("get_exposures", (ENV, 1)),
]


def make(*fixtures, base=BASE, **kw):
    fake = FakeSession(*fixtures)
    return FlagsmithApi(base, TOKEN, session=fake, **kw), fake


def env_path(tail):
    return f"/api/v1/environments/{ENV}/{tail}"


def last_body(fake):
    return fake.calls[-1].json


def test_method_tables_cover_the_whole_public_surface():
    public = {n for n in dir(FlagsmithApi) if not n.startswith("_") and callable(getattr(FlagsmithApi, n))}
    assert public == {n for n, _ in WRITES} | {n for n, _ in READS}


def test_auth_header_matches_spike():
    api, fake = make("organisation_list")
    api.list_organisations()
    call = fake.calls[-1]
    assert call.headers["Authorization"] == f"Token {TOKEN}"
    assert TOKEN not in call.url and call.json is None
    api, fake = make("organisation_list", scheme="Api-Key")
    api.list_organisations()
    assert fake.calls[-1].headers["Authorization"] == f"Api-Key {TOKEN}"


def test_base_url_with_api_suffix():
    api, fake = make("organisation_list", base="http://localhost:8000/api/v1/")
    api.list_organisations()
    assert fake.calls[-1].url == "http://localhost:8000/api/v1/organisations/"


def test_create_organisation_project_environment():
    api, fake = make("organisation_create", "project_create", "environment_create")
    fx = fixture("organisation_create")
    org = api.create_organisation(fx["request"]["body"]["name"])
    assert last_body(fake) == fx["request"]["body"]
    assert org == Organisation(fx["response"]["id"], fx["response"]["name"])
    fx = fixture("project_create")
    project = api.create_project(fx["request"]["body"]["organisation"], fx["request"]["body"]["name"])
    assert last_body(fake) == fx["request"]["body"]
    assert project == Project(fx["response"]["id"], fx["response"]["name"], fx["response"]["organisation"])
    fx = fixture("environment_create")
    env = api.create_environment(fx["request"]["body"]["project"], fx["request"]["body"]["name"])
    assert last_body(fake) == fx["request"]["body"]
    assert env == Environment(fx["response"]["id"], fx["response"]["name"], fx["response"]["api_key"])


def test_create_feature_and_option_payloads():
    api, fake = make("feature_create", "option_create")
    fx = fixture("feature_create")
    feature = api.create_feature(1, fx["request"]["body"]["name"])
    assert last_body(fake) == fx["request"]["body"]
    assert (feature.id, feature.name, feature.options) == (1, "expcheck_flag", ())
    fx = fixture("option_create")
    option = api.add_option(1, 1, "treatment", "treatment")
    assert last_body(fake) == fx["request"]["body"]
    assert fake.calls[-1].url.endswith("/api/v1/projects/1/features/1/mv-options/")
    assert (option.id, option.key, option.value) == (1, "treatment", "treatment")


def test_create_metric_payload():
    api, fake = make("metric_create")
    metric = api.create_metric(ENV, "expcheck_calc_done", "calc_done")
    assert last_body(fake) == {
        "name": "expcheck_calc_done",
        "aggregation": "occurrence",
        "direction": "up",
        "definition": {"version": 1, "event": "calc_done"},
    }
    assert (metric.id, metric.name, metric.event) == (1, "expcheck_calc_done", "calc_done")


def test_create_experiment_payload():
    api, fake = make("experiment_create")
    body = fixture("experiment_create")["request"]["body"]
    exp = api.create_experiment(ENV, body["name"], body["feature"], body["metrics"][0]["metric"], {1: 50})
    assert last_body(fake) == body
    assert (exp.id, exp.status, exp.feature_id, exp.started_at) == (1, "created", 1, None)


def test_warehouse_connection_payload():
    api, fake = make("warehouse_connection_create", "warehouse_connection_test")
    conn = api.create_warehouse_connection(ENV)
    assert last_body(fake) == {"warehouse_type": "postgres", "config": {"source": "flagsmith_database"}}
    assert (conn.id, conn.kind, conn.status, conn.source) == (1, "postgres", "connected", "flagsmith_database")
    again = api.test_warehouse_connection(ENV, conn.id)
    assert fake.calls[-1].url.endswith("/warehouse-connections/1/test-warehouse-connection/")
    assert again.status == "connected"


def test_start_and_complete_experiment_payloads():
    api, fake = make("experiment_start", "complete_control")
    started = api.start_experiment(ENV, 1)
    assert fake.calls[-1].url.endswith("/experiments/1/start/") and last_body(fake) is None
    assert started.status == "running" and started.started_at == datetime(2026, 11, 26, 5, 58, 29, 822881, tzinfo=timezone.utc)
    done = api.complete_experiment(ENV, 2)
    assert fake.calls[-1].url.endswith("/experiments/2/complete/")
    assert last_body(fake) == {"rollout_decision": "control"}
    assert done.status == "completed"


def test_experiment_mapping_ignores_unknown_fields():
    fx = fixture("experiment_get")
    api, _ = make("experiment_get")
    plain = api.get_experiment(ENV, 1)
    noisy = dict(fx["response"], rollout_decision="control", rollout_variant="treatment", brand_new_field={"x": 1})
    noisy["feature"] = dict(noisy["feature"], another_new_field=[1, 2])
    api2, fake2 = make()
    fake2.respond("GET", env_path("experiments/1/"), 200, noisy)
    assert api2.get_experiment(ENV, 1) == plain
    assert isinstance(plain, Experiment)
    assert plain.metric_ids == (1,)
    assert plain.shares == {"treatment": 50.0, "control": 50.0}


def test_experiment_list_maps_items_without_rollout():
    api, _ = make("experiment_list")
    (exp,) = api.list_experiments(ENV)
    assert (exp.id, exp.name, exp.status, exp.feature_id) == (1, "expcheck_spike_exp", "running", 1)
    assert exp.metric_ids == (1,) and exp.shares == {}


def test_experiment_reads_carry_the_flags_options_with_their_keys():
    api, fake = make("experiment_get", "experiment_list", "experiment_create")
    assert [(o.id, o.key, o.value) for o in api.get_experiment(ENV, 1).options] == [(1, "treatment", "treatment")]
    assert api.list_experiments(ENV)[0].options == api.get_experiment(ENV, 1).options
    assert api.create_experiment(ENV, "expcheck_e", 1, 1, {1: 50}).options == ()  # the create answer holds a bare feature id
    keyless = fixture("experiment_get")["response"]
    keyless["feature"]["multivariate_options"][0]["key"] = None
    fake.respond("GET", env_path("experiments/1/"), 200, keyless)
    assert [o.key for o in api.get_experiment(ENV, 1).options] == [None]


def test_reads_map_recorded_fixtures():
    api, _ = make("organisation_list", "feature_get", "metric_list", "warehouse_list", "warehouse_events")
    assert api.list_organisations() == [Organisation(1, "expcheck_org")]
    feature = api.get_feature(1, 1)
    assert [(o.id, o.key, o.value) for o in feature.options] == [(1, "treatment", "treatment")]
    (metric,) = api.list_metrics(ENV)
    assert (metric.id, metric.name, metric.event) == (1, "expcheck_calc_done", "calc_done")
    (conn,) = api.list_warehouse_connections(ENV)
    assert (conn.kind, conn.status, conn.source) == ("postgres", "connected", "flagsmith_database")
    events = api.get_warehouse_events(ENV)
    assert events.total == 188 and events.names == ("$flag_exposure", "calc_done")


def test_warehouse_events_without_names_skips_the_names_route():
    api, fake = make("warehouse_list", "warehouse_events")
    events = api.get_warehouse_events(ENV, include_names=False)
    assert events.total == 188 and events.names == ()
    assert len(fake.calls) == 1


def test_warehouse_events_none_without_a_connection():
    api, fake = make()
    fake.respond("GET", env_path("warehouse-connections/"), 200, [])
    assert api.get_warehouse_events(ENV) is None


def test_warehouse_events_total_is_zero_before_the_first_event():
    api, fake = make()
    fx = fixture("warehouse_connection_create")["response"]
    fake.respond("GET", env_path("warehouse-connections/"), 200, [fx])
    assert api.get_warehouse_events(ENV, include_names=False).total == 0


def test_results_mapping_matches_fixture():
    api, _ = make("results_after")
    res = api.get_results(ENV, 1)
    assert res.variants == {"control": VariantStats(68, 14.0, 14.0), "treatment": VariantStats(74, 32.0, 32.0)}
    assert res.srm_p_value is None
    assert res.inference == Inference(1.1003861003861006, -0.031130327581562423, 2.2319025283537637, 0.9716775809646002)
    assert res.as_of == datetime(2026, 11, 26, 6, 2, 47, 198907, tzinfo=timezone.utc)
    assert res.refresh_requested_at < res.as_of and res.last_error_at is None and res.is_final is False
    api, _ = make("results_before")
    assert api.get_results(ENV, 1) is None


def test_below_floor_results_keep_counts_and_drop_inference():
    api, _ = make("results_below_floor")
    res = api.get_results(ENV, 2)
    assert res.variants["control"] == VariantStats(9, 4.0, 4.0)
    assert res.variants["treatment"] == VariantStats(3, 2.0, 2.0)
    assert res.inference is None


def test_exposures_mapping_matches_fixture():
    api, _ = make("exposures_after")
    exp = api.get_exposures(ENV, 1)
    assert exp.excluded_identities == 0 and exp.new_identities == {"control": 68, "treatment": 74}
    assert exp.as_of == datetime(2026, 11, 26, 6, 2, 47, 392192, tzinfo=timezone.utc)
    api, _ = make("exposures_before")
    assert api.get_exposures(ENV, 1) is None


def test_exposure_buckets_are_summed():
    api, fake = make()
    body = fixture("exposures_after")["response"]
    points = body["exposures"]["payload"]["timeseries"]["points"]
    body["exposures"]["payload"]["timeseries"]["points"] = points + [{"bucket": "x", "new_identities": {"control": 2}}]
    fake.respond("GET", env_path("experiments/1/exposures/"), 200, body)
    assert api.get_exposures(ENV, 1).new_identities == {"control": 70, "treatment": 74}


def test_pending_computation_maps_to_empty():
    api, fake = make()
    res = fixture("results_after")["response"]
    res["results"].update(as_of=None, payload=None)
    exp = fixture("exposures_after")["response"]
    exp["exposures"].update(as_of=None, payload=None)
    fake.respond("GET", env_path("experiments/1/results/"), 200, res)
    fake.respond("GET", env_path("experiments/1/exposures/"), 200, exp)
    r, e = api.get_results(ENV, 1), api.get_exposures(ENV, 1)
    assert (r.as_of, r.variants, r.inference, r.srm_p_value) == (None, {}, None, None)
    assert (e.as_of, e.excluded_identities, e.new_identities) == (None, None, {})


@pytest.mark.parametrize("status", [202, 400, 429])
def test_refresh_returns_status_not_exception(status):
    api, fake = make()
    fake.respond("POST", env_path("experiments/1/results/refresh/"), status, {"detail": "x"})
    fake.respond("POST", env_path("experiments/1/exposures/refresh/"), status, {"detail": "x"})
    assert api.refresh_results(ENV, 1) == status
    assert api.refresh_exposures(ENV, 1) == status
    assert [c.method for c in fake.calls] == ["POST", "POST"]


def test_refresh_with_empty_body_is_fine():
    api, _ = make("refresh_202", "refresh_exposures_202")
    assert api.refresh_results(ENV, 1) == 202 and api.refresh_exposures(ENV, 1) == 202


def test_refresh_other_status_is_a_mismatch():
    api, fake = make()
    fake.respond("POST", env_path("experiments/1/results/refresh/"), 500, text="boom")
    with pytest.raises(AdapterMismatch) as err:
        api.refresh_results(ENV, 1)
    assert err.value.status == 500


@pytest.mark.parametrize("base, allow", [("https://flags.example.com", ()), ("https://api.flagsmith.com", ("api.flagsmith.com",))])
@pytest.mark.parametrize("name, args", WRITES)
def test_every_write_checks_target_first(base, allow, name, args):
    api, fake = make(base=base, allow_remote=allow)
    with pytest.raises(SafetyError):
        getattr(api, name)(*args)
    assert fake.calls == []


@pytest.mark.parametrize("name, args", WRITES)
def test_read_only_client_refuses_every_write(name, args):
    api, fake = make(read_only=True)
    with pytest.raises(SafetyError):
        getattr(api, name)(*args)
    assert fake.calls == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_any_non_get_request_is_guarded_even_when_the_caller_forgets_write(method):
    for kwargs in ({"read_only": True}, {"base": "https://api.flagsmith.com"}):
        api, fake = make(**kwargs)
        with pytest.raises(SafetyError):
            api._request(method, "/api/v1/anything/")
        assert fake.calls == []


def test_read_only_client_reads_with_get_only():
    api, fake = make(read_only=True, base="https://api.flagsmith.com")
    for name, args in READS:
        with contextlib.suppress(AdapterMismatch):
            getattr(api, name)(*args)
    assert fake.calls and {c.method for c in fake.calls} == {"GET"}


def test_explicitly_allowed_host_may_write():
    api, fake = make("organisation_create", base="https://flags.example.com", allow_remote=("flags.example.com",))
    api.create_organisation("expcheck_x")
    assert fake.calls[-1].method == "POST"


def test_delete_organisation_requires_prefix():
    api, fake = make()
    fake.respond("DELETE", "/api/v1/organisations/7/", fixture("organisation_delete")["status"])  # the fixture's path is a template
    with pytest.raises(SafetyError):
        api.delete_organisation(Organisation(1, "toggle-war"))
    assert fake.calls == []
    api.delete_organisation(Organisation(7, "expcheck_abc"))
    assert (fake.calls[-1].method, fake.calls[-1].url) == ("DELETE", f"{BASE}/api/v1/organisations/7/")


def test_missing_field_raises_adapter_mismatch():
    api, fake = make()
    fake.respond("POST", "/api/v1/environments/", 201, {"id": 5, "name": "expcheck_env"})
    with pytest.raises(AdapterMismatch) as err:
        api.create_environment(1, "expcheck_env")
    assert err.value.status == 201 and "api_key" in str(err.value) and TOKEN not in str(err.value)
    fake.respond("GET", env_path("experiments/1/"), 200, {"id": 1})
    with pytest.raises(AdapterMismatch) as err:
        api.get_experiment(ENV, 1)
    text = str(err.value)
    assert "environments/<env>/experiments/1/" in text and "200" in text
    assert ENV not in text and TOKEN not in text and err.value.route == "/api/v1/environments/<env>/experiments/1/"


def test_non_json_error_raises_adapter_mismatch():
    api, fake = make()
    fake.respond("GET", env_path("experiments/1/"), 500, text="<html>" + "x" * 1000)
    with pytest.raises(AdapterMismatch) as err:
        api.get_experiment(ENV, 1)
    assert err.value.status == 500 and len(err.value.detail) <= 200
    fake.respond("GET", env_path("experiments/1/"), 200, text="<html>not json</html>")
    with pytest.raises(AdapterMismatch) as err:
        api.get_experiment(ENV, 1)
    assert err.value.status == 200 and "JSON" in err.value.detail


def test_error_bodies_are_redacted_before_truncation():
    api, fake = make()
    fake.respond("GET", env_path("experiments/1/"), 400, text="x" * 190 + TOKEN + ENV)
    with pytest.raises(AdapterMismatch) as err:
        api.get_experiment(ENV, 1)
    assert TOKEN not in str(err.value) and ENV not in str(err.value) and TOKEN[:6] not in err.value.detail


def test_transport_error_hides_url_and_key():
    fake = FakeSession()
    fake.fail_with(requests.ConnectionError("HTTPSConnectionPool(host='api.example.test'): url /api/v1/environments/abc123/experiments/"))
    api = FlagsmithApi("https://api.example.test", TOKEN, session=fake, read_only=True)
    with pytest.raises(AdapterMismatch) as err:
        api.list_experiments("abc123")
    text = str(err.value)
    assert "abc123" not in text and "api.example.test" not in text and "ConnectionError" in text
    assert err.value.status is None


def test_calls_counter():
    api, _ = make("organisation_list")
    for _ in range(3):
        api.list_organisations()
    assert api.calls == 3


def test_server_version_from_header():
    api, _ = make("organisation_list")
    assert api.server_version() == VERSION


def test_server_version_none_when_missing():
    fake = FakeSession(version=None)
    api = FlagsmithApi(BASE, TOKEN, session=fake)
    assert api.server_version() is None  # a 404 without the header: no raise


def test_probe_reports_status_and_version():
    api, fake = make("organisation_list")
    assert api.probe() == (200, None, VERSION)
    fake.respond("GET", "/api/v1/organisations/", 401, {"detail": "no"})
    assert api.probe() == (401, None, VERSION)
    fake.fail_with(requests.ConnectionError("down"))
    assert api.probe() == (None, "ConnectionError", None)
