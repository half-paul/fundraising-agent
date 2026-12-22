"""Jaeger query API v3 (OTLP JSON) read into the span shape the scripts work with: processes, references, tags, logs.
Jaeger 2.21 removed the v1 /api/traces endpoints that returned that shape. Self-check: python3 scripts/jaeger.py"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

JAEGER = os.environ.get("JAEGER_URL", "http://localhost:16686")


def _value(v: dict):
    if "intValue" in v:
        return int(v["intValue"])
    if "arrayValue" in v:
        return json.dumps([_value(x) for x in v["arrayValue"].get("values", [])])
    if "kvlistValue" in v:
        return json.dumps({x["key"]: _value(x["value"]) for x in v["kvlistValue"].get("values", [])})
    return next(iter(v.values()), "")


def _tags(attributes: list[dict]) -> list[dict]:
    return [{"key": a["key"], "value": _value(a["value"])} for a in attributes]


def _traces(resource_spans: list[dict]) -> list[dict]:
    traces: dict[str, dict] = {}
    for rs in resource_spans:
        service = next((_value(a["value"]) for a in rs.get("resource", {}).get("attributes", []) if a["key"] == "service.name"), "?")
        for s in (s for scope in rs.get("scopeSpans", []) for s in scope.get("spans", [])):
            t = traces.setdefault(s["traceId"], {"traceID": s["traceId"], "spans": [], "processes": {}})
            t["processes"][service] = {"serviceName": service}
            start, end = int(s["startTimeUnixNano"]), int(s["endTimeUnixNano"])
            tags = _tags(s.get("attributes", []))
            if s.get("status", {}).get("code") in (2, "STATUS_CODE_ERROR"):
                tags.append({"key": "otel.status_code", "value": "ERROR"})
            t["spans"].append({
                "traceID": s["traceId"], "spanID": s["spanId"], "processID": service, "operationName": s["name"],
                "startTime": start // 1000, "duration": (end - start) // 1000, "tags": tags,
                "references": [{"refType": "CHILD_OF", "spanID": s["parentSpanId"]}] if s.get("parentSpanId") else [],
                "logs": [{"fields": [{"key": "event", "value": e.get("name", "")}, *_tags(e.get("attributes", []))]} for e in s.get("events", [])],
            })
    return list(traces.values())


def _get(path: str) -> list[dict]:
    try:
        with urllib.request.urlopen(f"{JAEGER}{path}", timeout=30) as r:
            return _traces(json.load(r)["result"].get("resourceSpans", []))
    except urllib.error.HTTPError as e:
        # Only Jaeger's own "nothing matched" is empty. A missing route is also a 404 and must fail, not pass as no traces.
        if e.code == 404 and b"No traces found" in e.read():
            return []
        raise


def trace(trace_id: str) -> dict | None:
    return next(iter(_get(f"/api/v3/traces/{trace_id}")), None)


def traces_for(service: str, hours: int = 6, limit: int = 500) -> list[dict]:
    now = datetime.now(timezone.utc)
    return _get("/api/v3/traces?" + urllib.parse.urlencode({
        "query.service_name": service, "query.search_depth": limit,
        "query.start_time_min": (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "query.start_time_max": (now + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }))


if __name__ == "__main__":
    def _span(sid, parent="", **kw):
        return {"traceId": "t1", "spanId": sid, "parentSpanId": parent, "name": sid, "startTimeUnixNano": "5000", "endTimeUnixNano": "9000", **kw}

    got = _traces([
        {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "a"}}]}, "scopeSpans": [{"spans": [_span("root")]}]},
        {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "b"}}]}, "scopeSpans": [{"spans": [
            _span("kid", "root", status={"code": 2}, attributes=[{"key": "n", "value": {"intValue": "7"}}], events=[{"name": "exception"}])]}]},
    ])
    assert len(got) == 1 and set(got[0]["processes"]) == {"a", "b"}
    root, kid = got[0]["spans"]
    assert root["references"] == [] and kid["references"][0]["spanID"] == "root"
    assert (root["startTime"], root["duration"]) == (5, 4)
    assert {t["key"]: t["value"] for t in kid["tags"]} == {"n": 7, "otel.status_code": "ERROR"}
    assert kid["logs"][0]["fields"][0] == {"key": "event", "value": "exception"}
    print("JAEGER ADAPTER: PASS")
