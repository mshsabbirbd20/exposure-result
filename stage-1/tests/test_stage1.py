import concurrent.futures
import json
import sys
import time
import urllib.error
import urllib.request

BASE = "http://localhost:" + (sys.argv[1] if len(sys.argv) > 1 else "8111")


def call(method, path, body=None, token=None, idem=None):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    if idem is not None:
        headers["Idempotency-Key"] = idem
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None), raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        return exc.code, (json.loads(raw) if raw else None), raw


def check(name, condition, details=""):
    print(("PASS " if condition else "FAIL ") + name + ((" :: " + str(details)) if details else ""))
    if not condition:
        raise SystemExit(1)


def main():
    status, _, _ = call("GET", "/health")
    check("health", status == 200)

    reset = {
        "teams": [
            {"team_id": "t1", "token": "team-t1"},
            {"team_id": "t2", "token": "team-t2"},
        ],
        "deployments": [
            {"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0, 3]},
            {"deployment_id": "d2", "team_id": "t2", "criticality": 2, "windows": [1]},
        ],
        "feed_token": "feed-tok",
        "scanner_token": "scanner-tok",
        "ops_token": "ops-tok",
    }
    status, _, _ = call("POST", "/_test/reset", reset)
    check("reset", status == 204)

    status, body, _ = call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "feed-tok", "rel1")
    check("release create", status == 201, body)
    status, body, _ = call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "feed-tok", "rel1")
    check("release replay", status == 201 and body["release"]["version"] == "1.0.0", body)
    status, body, _ = call("POST", "/releases", {"package": "libz", "version": "1.0.1", "day": 0}, "feed-tok", "rel1")
    check("key reuse", status == 409 and body["error"]["code"] == "idempotency_key_reuse", body)

    status, _, _ = call("POST", "/releases", {"package": "libz", "version": "1.2.0", "day": 0}, "feed-tok", "rel2")
    check("second release", status == 201)
    status, body, _ = call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "feed-tok", "rel3")
    check("duplicate release", status == 409 and body["error"]["code"] == "already_released", body)
    status, body, _ = call("POST", "/releases", {"package": "libz", "version": "01.0.0", "day": 0}, "feed-tok", "rel4")
    check("bad version", status == 422 and body["error"]["code"] == "validation_failed", body)
    status, body, _ = call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0, "extra": 1}, "feed-tok", "rel5")
    check("unknown field", status == 422 and body["error"]["code"] == "validation_failed", body)
    status, body, _ = call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "feed-tok")
    check("missing key", status == 422 and body["error"]["code"] == "validation_failed", body)
    status, body, _ = call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "wrong")
    check("unknown token", status == 401 and body["error"]["code"] == "unauthenticated", body)
    status, body, _ = call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "team-t1", "rel6")
    check("forbidden", status == 403 and body["error"]["code"] == "forbidden", body)
    status, body, _ = call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, None, "rel6")
    check("token before body", status == 401, body)

    adv = {
        "advisory_id": "A1",
        "package": "libz",
        "ranges": [{"introduced": "1.0.0", "fixed": "1.2.0"}],
        "severity": 75,
        "likelihood": 120,
        "day": 3,
    }
    status, body, _ = call("POST", "/advisories", adv, "feed-tok", "adv1")
    check("advisory create", status == 201 and body["advisory"]["published_day"] == 3, body)
    status, body, _ = call("POST", "/advisories", adv, "feed-tok", "adv1")
    check("advisory replay", status == 201, body)
    status, body, _ = call("POST", "/advisories", adv, "feed-tok", "adv2")
    check("advisory duplicate", status == 409 and body["error"]["code"] == "already_exists", body)
    status, body, _ = call("GET", "/advisories/A1", token="ops-tok")
    check("advisory get", status == 200 and body["advisory"]["advisory_id"] == "A1", body)
    status, body, _ = call("GET", "/advisories/unknown", token="ops-tok")
    check("advisory unknown path", status == 404 and body["error"]["code"] == "not_found", body)

    status, body, _ = call("POST", "/deployments/d1/scans", {"day": 4, "packages": [{"package": "libz", "version": "1.0.0"}]}, "scanner-tok", "scan1")
    check("scan create", status == 200 and body["deployment"]["last_scan_day"] == 4, body)
    status, body, _ = call("POST", "/deployments/d1/scans", {"day": 4, "packages": [{"package": "libz", "version": "1.0.0"}]}, "scanner-tok", "scan1")
    check("scan replay", status == 200, body)
    status, body, _ = call("POST", "/deployments/d1/scans", {"day": 4, "packages": [{"package": "libz", "version": "1.0.0"}, {"package": "libz", "version": "1.2.0"}]}, "scanner-tok", "scan2")
    check("duplicate package", status == 422 and body["error"]["code"] == "validation_failed", body)
    status, body, _ = call("POST", "/deployments/d1/scans", {"day": 4, "packages": [{"package": "libz", "version": "9.9.9"}]}, "scanner-tok", "scan3")
    check("unknown release", status == 409 and body["error"]["code"] == "unknown_release", body)
    status, body, _ = call("POST", "/deployments/unknown/scans", {"day": 4, "packages": []}, "scanner-tok", "scan4")
    check("scan unknown path", status == 404 and body["error"]["code"] == "not_found", body)

    status, body, _ = call("GET", "/deployments/d1", token="team-t1")
    check("deployment team own", status == 200 and body["deployment"]["packages"][0]["version"] == "1.0.0", body)
    status, body, _ = call("GET", "/deployments/d1", token="team-t2")
    check("deployment other team", status == 404 and body["error"]["code"] == "not_found", body)
    status, body, _ = call("GET", "/deployments/unknown", token="ops-tok")
    check("deployment unknown", status == 404 and body["error"]["code"] == "not_found", body)

    status, body, _ = call("POST", "/advisories/A1/exploited", {"day": 5}, "feed-tok", "expl1")
    check("exploit flag", status == 200 and body["advisory"]["exploited_day"] == 5, body)
    status, body, _ = call("POST", "/advisories/A1/exploited", {"day": 6}, "feed-tok", "expl2")
    check("already exploited", status == 409 and body["error"]["code"] == "already_exploited", body)

    status, body, _ = call("GET", "/exposures", token="ops-tok")
    check("exposures", status == 200 and len(body["exposures"]) == 1 and body["exposures"][0]["opened_day"] == 4, body)
    exp = body["exposures"][0]
    check("fix_by band", exp["fix_by"] == 34 and exp["exploited"] is True, exp)
    status, body, _ = call("GET", "/exposures?deployment_id=d2", token="team-t1")
    check("exposures other team filter", status == 404 and body["error"]["code"] == "not_found", body)
    status, body, _ = call("GET", "/exposures?limit=0", token="ops-tok")
    check("bad limit", status == 422 and body["error"]["code"] == "validation_failed", body)
    status, body, _ = call("GET", "/exposures?after=bad", token="ops-tok")
    check("bad after", status == 422 and body["error"]["code"] == "validation_failed", body)

    status, body, _ = call("POST", "/deployments/d1/changes", {"day": 8, "criticality": 5}, "ops-tok", "chg1")
    check("change", status == 200 and body["deployment"]["criticality"] == 5, body)
    status, body, _ = call("POST", "/deployments/d1/changes", {"day": 8}, "ops-tok", "chg2")
    check("empty change", status == 422 and body["error"]["code"] == "validation_failed", body)

    status, body, _ = call("POST", "/plans", {"day": 10, "slots": 12}, "ops-tok", "plan1")
    check("plan", status == 201 and len(body["plan"]["upgrades"]) == 1, body)
    status, body, _ = call("POST", "/plans", {"day": 10, "slots": 12}, "ops-tok", "plan1")
    check("plan replay", status == 201 and body["plan"]["day"] == 10, body)
    status, body, _ = call("POST", "/plans", {"day": 10, "slots": 12}, "ops-tok", "plan2")
    check("plan duplicate", status == 409 and body["error"]["code"] == "already_planned", body)
    status, body, _ = call("POST", "/plans", {"day": 8, "slots": 1}, "ops-tok", "plan3")
    check("stale plan", status == 409 and body["error"]["code"] == "stale_time", body)
    status, body, _ = call("POST", "/plans", {"day": 8, "slots": 1}, "ops-tok", "plan3")
    check("stale plan replay", status == 409 and body["error"]["code"] == "stale_time", body)

    status, body, _ = call("GET", "/summary", token="ops-tok")
    check("summary", status == 200 and body["day"] == 10 and body["open_exposures"] == 1 and body["risk"] == 3750, body)

    status, body, _ = call("POST", "/tokens", {"team_id": "t1", "token": "team-t1-new", "day": 11}, "ops-tok", "tok1")
    check("new team token", status == 200 and body["token"]["team_id"] == "t1", body)
    status, body, _ = call("GET", "/deployments/d1", token="team-t1")
    check("old token unknown", status == 401 and body["error"]["code"] == "unauthenticated", body)
    status, body, _ = call("GET", "/deployments/d1", token="team-t1-new")
    check("new token works", status == 200, body)
    status, body, _ = call("POST", "/tokens", {"team_id": "t1", "token": "team-t1-new", "day": 11}, "ops-tok", "tok2")
    check("token taken", status == 409 and body["error"]["code"] == "token_taken", body)

    status, body, _ = call("GET", "/_test/export")
    check("export", status == 200 and body["format"] == "exposure-export-v1", body.get("format"))
    exported = body
    status, body, _ = call("POST", "/_test/reset", reset)
    check("reset again", status == 204)
    status, body, _ = call("GET", "/exposures", token="ops-tok")
    check("state cleared", status == 200 and len(body["exposures"]) == 0, body)
    status, body, _ = call("POST", "/_test/import", exported)
    check("import", status == 204)
    status, body, _ = call("GET", "/exposures", token="ops-tok")
    check("state restored", status == 200 and len(body["exposures"]) == 1, body)
    status, body, _ = call("POST", "/advisories/A1/exploited", {"day": 5}, "feed-tok", "expl1")
    check("replay after import", status == 200 and body["advisory"]["exploited_day"] == 5, body)

    def worker(i):
        t0 = time.monotonic()
        st, _, _ = call("GET", "/summary", token="ops-tok")
        return st, time.monotonic() - t0

    with concurrent.futures.ThreadPoolExecutor(max_workers=50) as pool:
        results = list(pool.map(worker, range(50)))
    check("concurrency statuses", all(st == 200 for st, _ in results), set(st for st, _ in results))
    check("concurrency latency", max(dt for _, dt in results) < 1.0, max(dt for _, dt in results))
    print("ALL PASS")


if __name__ == "__main__":
    main()
