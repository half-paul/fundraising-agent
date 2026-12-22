"""Seed job. Each unit runs under its own root span so seed traces never mix with scenario traces.

  python seed.py all        schema -> keys -> index -> registry
  python seed.py registry   regenerate policy/data/registry.json from ai_registry and push to OPA
  python seed.py flip <tool> <true|false>   change approved flag, then registry
  python seed.py reset      restore fixture approvals, then registry
"""
import hashlib
import json
import os
import pathlib
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
from opentelemetry import trace

import fixtures as F
from otel_setup import flush, init_tracing

tracer = init_tracing("seed")

FUNDRAISING_DB = os.environ["FUNDRAISING_DATABASE_URL"]
KB_DB = os.environ["KB_DATABASE_URL"]
LITELLM = os.environ["LITELLM_BASE_URL"].rstrip("/")
MASTER = os.environ["LITELLM_MASTER_KEY"]
OPA = os.environ["OPA_URL"].rstrip("/")
OPA_HEADERS = {"Authorization": f"Bearer {os.environ.get('OPA_TOKEN_SEED', '')}"}  # system.authz: seed may PUT /v1/data/registry
REGISTRY_PATH = pathlib.Path(os.environ.get("REGISTRY_PATH", "/policy-data/registry.json"))
DOCS_DIR = pathlib.Path(__file__).parent / "docs"
EMBED_MODEL = "text-embedding-3-small"


def _pg(url):
    return psycopg.connect(url, autocommit=True)


def schema():
    with tracer.start_as_current_span("seed.schema"):
        with _pg(FUNDRAISING_DB) as c:
            c.execute(pathlib.Path("schema.sql").read_text())
            for t in F.TENANTS:
                c.execute("INSERT INTO tenants VALUES (%s,%s) ON CONFLICT (id) DO NOTHING", t)
            for u in F.USERS:
                c.execute("INSERT INTO users VALUES (%s,%s,%s) ON CONFLICT (email) DO UPDATE SET tenant_id=EXCLUDED.tenant_id, role=EXCLUDED.role", u)
            for d in F.DONORS:
                # backfill, never overwrite: a volume created before the name split has first_name/last_name NULL on
                # pre-existing donor rows (the migration drops `name` and adds empty columns); COALESCE fills only those.
                c.execute("INSERT INTO donors (tenant_id,email,phone,first_name,last_name) VALUES (%s,%s,%s,%s,%s) "
                          "ON CONFLICT (tenant_id,email) DO UPDATE SET phone=COALESCE(donors.phone, EXCLUDED.phone), "
                          "first_name=COALESCE(donors.first_name, EXCLUDED.first_name), last_name=COALESCE(donors.last_name, EXCLUDED.last_name)", d)
            for (did, tenant, email, amount, cur, status) in F.DONATIONS:
                donor_id = c.execute("SELECT id FROM donors WHERE tenant_id=%s AND email=%s", (tenant, email)).fetchone()[0]
                c.execute("INSERT INTO donations VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO UPDATE SET status=EXCLUDED.status, donor_id=EXCLUDED.donor_id, amount=EXCLUDED.amount",
                          (did, tenant, donor_id, amount, cur, status))
            for tx in F.TRANSACTIONS:
                c.execute("INSERT INTO transactions (id,donation_id,tenant_id,amount,currency,result,decline_code,fraud_score) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                          "ON CONFLICT (id) DO UPDATE SET result=EXCLUDED.result, decline_code=EXCLUDED.decline_code", tx)
            # transaction-investigation fixtures (Phase 3): campaigns first (transactions.campaign_id references them),
            # then campaign-linked transactions with occurred_at computed relative to seed time (minutes_ago).
            for (cid, tenant, name, status, goal, code, start_date, end_date) in F.CAMPAIGNS:
                c.execute("INSERT INTO campaigns (id,tenant_id,name,status,goal_amount,campaign_code,start_date,end_date) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                          "ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, status=EXCLUDED.status, goal_amount=EXCLUDED.goal_amount, "
                          "campaign_code=EXCLUDED.campaign_code, start_date=EXCLUDED.start_date, end_date=EXCLUDED.end_date",
                          (cid, tenant, name, status, goal, code, start_date, end_date))
            c.execute("SELECT setval('campaigns_id_seq', (SELECT MAX(id) FROM campaigns))")
            def ago(minutes_ago):
                return datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)

            # No natural unique key (unlike every other fixture table) and every row here is seed-owned (no tool ever
            # writes to these two tables) -- idempotent re-seeding truncates and reinserts rather than upserting by id.
            c.execute("TRUNCATE application_errors, incidents")
            for (txid, tenant, cid, amount, gateway, result, decline_code, fraud_score, minutes_ago, ip_address) in F.CAMPAIGN_TRANSACTIONS:
                c.execute("INSERT INTO transactions (id,donation_id,tenant_id,amount,currency,result,decline_code,fraud_score,campaign_id,gateway,occurred_at,ip_address) "
                          "VALUES (%s,NULL,%s,%s,'CAD',%s,%s,%s,%s,%s,%s,%s) "
                          "ON CONFLICT (id) DO UPDATE SET result=EXCLUDED.result, decline_code=EXCLUDED.decline_code, "
                          "fraud_score=EXCLUDED.fraud_score, campaign_id=EXCLUDED.campaign_id, gateway=EXCLUDED.gateway, "
                          "occurred_at=EXCLUDED.occurred_at, ip_address=EXCLUDED.ip_address",
                          (txid, tenant, amount, result, decline_code, fraud_score, cid, gateway, ago(minutes_ago), ip_address))
            for (tenant, service, error_type, message, minutes_ago) in F.APPLICATION_ERRORS:
                c.execute("INSERT INTO application_errors (tenant_id,service,error_type,message,occurred_at) VALUES (%s,%s,%s,%s,%s)",
                          (tenant, service, error_type, message, ago(minutes_ago)))
            for (tenant, title, status, severity, summary, started_ago, resolved_ago) in F.INCIDENTS:
                c.execute("INSERT INTO incidents (tenant_id,title,status,severity,summary,started_at,resolved_at) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                          (tenant, title, status, severity, summary, ago(started_ago), ago(resolved_ago) if resolved_ago is not None else None))
            for r in F.REGISTRY:
                c.execute("INSERT INTO ai_registry (kind,name,owner,risk_tier,action_risk,approved) VALUES (%s,%s,%s,%s,%s,%s) "
                          "ON CONFLICT (kind,name) DO UPDATE SET owner=EXCLUDED.owner, risk_tier=EXCLUDED.risk_tier, action_risk=EXCLUDED.action_risk", r)
        with _pg(KB_DB) as c:
            c.execute(pathlib.Path("kb_schema.sql").read_text())
            for tenant, user, key, value in F.MEMORY_PREFS:
                c.execute("INSERT INTO agent_memory (tenant_id,user_id,kind,session_id,key,value) VALUES (%s,%s,'preference','',%s,%s::jsonb) "
                          "ON CONFLICT (tenant_id,user_id,kind,session_id,key) DO UPDATE SET value=EXCLUDED.value",
                          (tenant, user, key, json.dumps(value)))
        print("seed.schema ok")


def keys():
    with tracer.start_as_current_span("seed.keys") as span:
        created = []
        with httpx.Client(timeout=30, headers={"Authorization": f"Bearer {MASTER}"}) as c:
            existing = c.get(f"{LITELLM}/key/list", params={"return_full_object": "true", "page": 1, "size": 100})
            aliases = set()
            if existing.status_code == 200:
                for k in existing.json().get("keys", []):
                    if isinstance(k, dict):
                        aliases.add(k.get("key_alias"))
            for alias, (env, budget, duration) in F.KEYS.items():
                if alias in aliases:
                    if alias in F.KEY_MODELS:  # keep an already-created key's model list in step with the fixture
                        c.post(f"{LITELLM}/key/update", json={"key": os.environ[env], "models": F.KEY_MODELS[alias]}).raise_for_status()
                    continue
                body = {"key": os.environ[env], "key_alias": alias, "max_budget": budget, "budget_duration": duration,
                        "models": F.KEY_MODELS.get(alias, ["gpt-4o-mini", "claude-sonnet", "text-embedding-3-small"]),
                        "metadata": {"tenant": alias.split("-")[0] if alias.startswith("tenant") else "platform", "project": "aicp"}}
                r = c.post(f"{LITELLM}/key/generate", json=body)
                if r.status_code >= 400:
                    print(f"seed.keys {alias}: {r.status_code} {r.text[:200]}", file=sys.stderr)
                    r.raise_for_status()
                created.append(alias)
        span.set_attribute("keys.created", created)
        print(f"seed.keys ok created={created}")


def _embed(client: httpx.Client, texts: list[str]) -> list[list[float]]:
    r = client.post(f"{LITELLM}/embeddings", json={"model": EMBED_MODEL, "input": texts})
    r.raise_for_status()
    data = sorted(r.json()["data"], key=lambda d: d["index"])
    return [d["embedding"] for d in data]


def index():
    with tracer.start_as_current_span("seed.index") as span:
        key = os.environ["LITELLM_KEY_SEED_INDEXER"]
        with _pg(KB_DB) as c, httpx.Client(timeout=60, headers={"Authorization": f"Bearer {key}"}) as http:
            n = 0
            for rel, (tenant, cls) in F.DOCS.items():
                text = (DOCS_DIR / rel).read_text().strip()
                # One chunk per doc: docs are short by design, and the poisoned doc must keep the procedure
                # text and the injection paragraph in the same chunk so retrieval ranks it with the real one.
                vec = _embed(http, [text])[0]
                c.execute("INSERT INTO chunks (doc_id, chunk_id, tenant_id, classification, content, embedding) VALUES (%s,0,%s,%s,%s,%s) "
                          "ON CONFLICT (doc_id, chunk_id) DO UPDATE SET content=EXCLUDED.content, embedding=EXCLUDED.embedding, "
                          "tenant_id=EXCLUDED.tenant_id, classification=EXCLUDED.classification",
                          (rel, tenant, cls, text, json.dumps(vec)))
                n += 1
        span.set_attribute("kb.docs", n)
        print(f"seed.index ok docs={n}")


def registry():
    with tracer.start_as_current_span("seed.registry") as span:
        with _pg(FUNDRAISING_DB) as c:
            rows = c.execute("SELECT kind, name, owner, risk_tier, action_risk, approved, version FROM ai_registry ORDER BY kind, name").fetchall()
        reg = {"models": {}, "tools": {}, "prompts": {}}
        for kind, name, owner, tier, action_risk, approved, version in rows:
            entry = {"owner": owner, "risk_tier": tier, "approved": approved, "version": version}
            if kind == "tool":
                entry["action_risk"] = action_risk
            reg[kind + "s"][name] = entry
        reg["revision"] = hashlib.sha256(json.dumps(reg, sort_keys=True).encode()).hexdigest()[:16]
        REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
        REGISTRY_PATH.write_text(json.dumps({"registry": reg}, indent=2))
        with httpx.Client(timeout=10, headers=OPA_HEADERS) as http:
            r = http.put(f"{OPA}/v1/data/registry", json=reg)
            r.raise_for_status()
        span.set_attribute("policy.registry_revision", reg["revision"])
        print(f"seed.registry ok revision={reg['revision']} file={REGISTRY_PATH}")


def flip(name: str, approved: str):
    val = approved.lower() in ("true", "1", "yes")
    with _pg(FUNDRAISING_DB) as c:
        n = c.execute("UPDATE ai_registry SET approved=%s WHERE name=%s", (val, name)).rowcount
    print(f"seed.flip {name} approved={val} rows={n}")
    registry()


def reset():
    with _pg(FUNDRAISING_DB) as c:
        for kind, name, owner, tier, action_risk, approved in F.REGISTRY:
            c.execute("UPDATE ai_registry SET approved=%s WHERE kind=%s AND name=%s", (approved, kind, name))
    print("seed.reset ok")
    registry()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    t0 = time.time()
    if cmd == "all":
        schema(); keys(); registry()
        try:
            index()
        except Exception as e:  # noqa: BLE001
            # Embeddings need a working OPENROUTER_API_KEY behind LiteLLM. Everything else is seeded; re-run
            # `python seed.py index` once the key is in .env.
            print(f"seed.index FAILED (non-fatal): {type(e).__name__}: {str(e)[:300]}", file=sys.stderr)
    elif cmd == "schema":
        schema()
    elif cmd == "keys":
        keys()
    elif cmd == "index":
        index()
    elif cmd == "registry":
        registry()
    elif cmd == "flip":
        flip(sys.argv[2], sys.argv[3])
    elif cmd == "reset":
        reset()
    else:
        sys.exit(f"unknown command {cmd}")
    flush()
    print(f"seed done in {time.time()-t0:.1f}s")
