import test from "node:test";
import assert from "node:assert/strict";

import {
  STATUS_KEY,
  buildServerSnapshot,
  mergeServerStatus,
  probeModel,
  statusIsStale,
} from "../worker/probe.js";
import worker from "../worker/index.js";

const openaiProvider = {
  id: "deepseek",
  api: "https://api.deepseek.com/v1",
  models: [{ id: "deepseek-chat", upstream_id: "deepseek-chat" }],
};

test("server probe treats missing credentials as unverified without a request", async () => {
  let called = false;
  const result = await probeModel(openaiProvider, openaiProvider.models[0], {}, async () => {
    called = true;
    return new Response("unexpected");
  });
  assert.equal(called, false);
  assert.equal(result.availability, "unverified");
  assert.equal(result.status, "no_server_credential");
});

test("server probe sends a minimal authenticated OpenAI-compatible request", async () => {
  let captured;
  let clock = 1000;
  const result = await probeModel(openaiProvider, openaiProvider.models[0], {
    OFR_PROBE_DEEPSEEK_API_KEY: "private-test-key",
  }, async (url, options) => {
    captured = { url, options };
    clock = 1123;
    return new Response(JSON.stringify({ choices: [] }), { status: 200 });
  }, () => clock);
  assert.equal(result.availability, "available");
  assert.equal(result.latency_ms, 123);
  assert.equal(captured.url, "https://api.deepseek.com/v1/chat/completions");
  assert.equal(captured.options.headers.Authorization, "Bearer private-test-key");
  const body = JSON.parse(captured.options.body);
  assert.equal(body.model, "deepseek-chat");
  assert.equal(body.max_tokens, 1);
});

test("Google server probe uses the OpenAI-compatible endpoint the catalog advertises", async () => {
  // The published catalog's api field is generated from registry.default.yaml
  // and reads .../v1beta/openai. A hand-written special case that appended
  // /models/X:generateContent to it produced a 404 (verified live), which
  // failureReason maps to unavailable — Google would go dark on the status
  // board for a reason that looks like a provider outage. The generic path
  // .../v1beta/openai/chat/completions exists and is what proxy.py uses.
  const provider = {
    id: "google-ai-studio",
    api: "https://generativelanguage.googleapis.com/v1beta/openai",
    models: [{ id: "gemini-test", upstream_id: "gemini-test" }],
  };
  let captured;
  const result = await probeModel(provider, provider.models[0], {
    OFR_PROBE_GOOGLE_AI_STUDIO_API_KEY: "google-private-key",
  }, async (url, options) => {
    captured = { url, options };
    return new Response("{}", { status: 200 });
  });
  assert.equal(result.availability, "available");
  assert.equal(captured.url, "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions");
  assert.equal(captured.options.headers.Authorization, "Bearer google-private-key");
  assert.equal(captured.options.headers["X-Goog-Api-Key"], undefined);
  assert.equal(JSON.parse(captured.options.body).model, "gemini-test");
});

test("a failing probe keeps a scrubbed slice of the upstream error", async () => {
  // Every non-2xx result currently carries a locally synthesised reason and
  // zero upstream information, because the body is cancelled before the status
  // is examined. That is the one artefact that separates "our credential is
  // malformed" from "the account lacks entitlement" — gitee-ai returns 400 for
  // all 16 models and we cannot tell which without it.
  const provider = { id: "deepseek", api: "https://api.deepseek.com/v1", models: [{ id: "m" }] };
  const result = await probeModel(provider, provider.models[0], { OFR_PROBE_DEEPSEEK_API_KEY: "k" }, async () =>
    new Response(JSON.stringify({ error: { code: "400", message: "该模型需要开通资源包" } }), { status: 400 }));
  // Written before we could read a real gitee body. 「资源包」 turned out to be
  // account-level wording, so the honest verdict here is unverified — the
  // capture is what this test is about, and the classification is covered
  // separately above.
  assert.equal(result.availability, "unverified");
  assert.equal(result.status, "http_400");
  assert.equal(result.upstream_error, "该模型需要开通资源包");
});

test("a successful probe carries no upstream_error", async () => {
  const provider = { id: "groq", api: "https://api.groq.com/openai/v1", models: [{ id: "m" }] };
  const result = await probeModel(provider, provider.models[0], { OFR_PROBE_GROQ_API_KEY: "k" }, async () =>
    new Response(JSON.stringify({ choices: [] }), { status: 200 }));
  assert.equal(result.availability, "available");
  assert.equal(result.upstream_error, undefined);
});

test("a credential echoed back by the provider is scrubbed out of upstream_error", async () => {
  const provider = { id: "groq", api: "https://api.groq.com/openai/v1", models: [{ id: "m" }] };
  const result = await probeModel(provider, provider.models[0], { OFR_PROBE_GROQ_API_KEY: "gsk_abcdef123456" }, async () =>
    new Response(JSON.stringify({ error: { message: "invalid key gsk_abcdef123456 supplied" } }), { status: 401 }));
  assert.ok(!result.upstream_error.includes("gsk_abcdef123456"), result.upstream_error);
  assert.match(result.upstream_error, /redacted-credential/);
});

/* A probe result answers one of two different questions, and they must not be
   collapsed into one field:
     - "is this model usable?"        → 404, 4xx rejection, 5xx  → unavailable
     - "did we manage to find out?"   → 401/402/403/429/timeout  → unverified
   Every reason string in the second group already says the subject is us
   ("服务器凭据", "探测账户", "对服务器探测请求限流", "服务器请求超时") while the
   availability field said the model was down. Measured live: 18 of 35
   unavailable verdicts were of the second kind, including all 9 of openrouter's
   models, dark purely because we probe it every 15 minutes. */
const STATUS_TAXONOMY = [
  [200, "available"],
  [400, "unavailable"],
  [404, "unavailable"],
  [500, "unavailable"],
  [503, "unavailable"],
  [529, "unavailable"],
  [401, "unverified"],
  [402, "unverified"],
  [403, "unverified"],
  [429, "unverified"],
];

for (const [status, expected] of STATUS_TAXONOMY) {
  test(`HTTP ${status} is ${expected}`, async () => {
    const provider = { id: "groq", api: "https://api.groq.com/openai/v1", models: [{ id: "m" }] };
    const result = await probeModel(provider, provider.models[0], { OFR_PROBE_GROQ_API_KEY: "k" }, async () =>
      new Response("{}", { status }));
    assert.equal(result.availability, expected, `${status} -> ${result.availability} (${result.reason})`);
  });
}

/* Status codes lie. Gitee returns HTTP 400 — normally "the model rejected our
   request" — for what its own body calls 「当前账户没有可用的计费资源」, i.e. our
   account has no credit. That is semantically a 402 and says nothing about the
   model. Verified live: 11 of gitee's 16 models carried exactly that string. */
const ACCOUNT_LEVEL_BODIES = [
  ["当前账户没有可用的计费资源，请购买订阅套餐或资源包，或充值账户余额后重试。", 400],
  ["You exceeded your current quota, please check your plan and billing details.", 400],
  ["Insufficient balance", 400],
  ["subscription required for this endpoint", 403],
];

for (const [body, status] of ACCOUNT_LEVEL_BODIES) {
  test(`an account-level upstream message is unverified even on HTTP ${status}: ${body.slice(0, 18)}…`, async () => {
    const provider = { id: "groq", api: "https://api.groq.com/openai/v1", models: [{ id: "m" }] };
    const result = await probeModel(provider, provider.models[0], { OFR_PROBE_GROQ_API_KEY: "k" }, async () =>
      new Response(JSON.stringify({ error: { message: body } }), { status }));
    assert.equal(result.availability, "unverified", `${status} / ${body} -> ${result.availability}`);
    assert.match(result.reason, /账户|额度/);
  });
}

test("a retired-model message stays a verdict about the model", async () => {
  // 「该模型已停用」 is the opposite case: gitee said exactly this for
  // kimi-k2-instruct, and it IS about the model.
  const provider = { id: "groq", api: "https://api.groq.com/openai/v1", models: [{ id: "m" }] };
  const result = await probeModel(provider, provider.models[0], { OFR_PROBE_GROQ_API_KEY: "k" }, async () =>
    new Response(JSON.stringify({ error: { message: "该模型已停用，请更换或升级为其他模型版本。" } }), { status: 400 }));
  assert.equal(result.availability, "unavailable");
});

test("a plain 400 with no account signal is still a verdict about the model", async () => {
  const provider = { id: "groq", api: "https://api.groq.com/openai/v1", models: [{ id: "m" }] };
  const result = await probeModel(provider, provider.models[0], { OFR_PROBE_GROQ_API_KEY: "k" }, async () =>
    new Response(JSON.stringify({ error: { message: "unknown field 'foo' in request" } }), { status: 400 }));
  assert.equal(result.availability, "unavailable");
});

test("a probe that timed out against our own budget is unverified, not a verdict", async () => {
  const provider = { id: "groq", api: "https://api.groq.com/openai/v1", models: [{ id: "m" }] };
  const result = await probeModel(provider, provider.models[0], { OFR_PROBE_GROQ_API_KEY: "k" }, async () => {
    const error = new Error("timed out");
    error.name = "TimeoutError";
    throw error;
  });
  assert.equal(result.availability, "unverified");
  assert.equal(result.status, "timeout");
  // The budget is ours, so the message has to name it rather than blame the model.
  assert.match(result.reason, /12/);
});

test("an unverified result must not erase recent evidence that did reach a verdict", async () => {
  // A single 429 used to overwrite a five-minute-old successful measurement, so
  // one throttled cycle turned a working model red until the next probe.
  const now = Date.parse("2026-08-03T08:00:00Z");
  const recentIso = new Date(now - 5 * 60 * 1000).toISOString();
  const catalog = { providers: [{ id: "groq", api: "https://api.groq.com/openai/v1", models: [{ id: "m1" }] }] };
  const existing = {
    schema_version: 2,
    as_of: recentIso,
    models: {
      "groq/m1": { key: "groq/m1", availability: "available", status: "http_200", latency_ms: 40, checked_at: recentIso },
    },
  };
  const snapshot = await buildServerSnapshot(catalog, { OFR_PROBE_GROQ_API_KEY: "k" }, existing, {
    nowMs: now,
    batch: 0,
    fetcher: async () => new Response("{}", { status: 429 }),
  });
  assert.equal(snapshot.models["groq/m1"].availability, "available");
  assert.equal(snapshot.models["groq/m1"].status, "http_200");
});

test("an unverified result is recorded when there is no prior verdict to keep", async () => {
  const now = Date.parse("2026-08-03T08:00:00Z");
  const catalog = { providers: [{ id: "groq", api: "https://api.groq.com/openai/v1", models: [{ id: "m1" }] }] };
  const snapshot = await buildServerSnapshot(catalog, { OFR_PROBE_GROQ_API_KEY: "k" }, null, {
    nowMs: now,
    batch: 0,
    fetcher: async () => new Response("{}", { status: 429 }),
  });
  assert.equal(snapshot.models["groq/m1"].availability, "unverified");
  assert.equal(snapshot.models["groq/m1"].status, "http_429");
});

test("a provider throttling every probe is unverified, not down", async () => {
  const now = Date.parse("2026-08-03T08:00:00Z");
  const catalog = { providers: [{ id: "openrouter", api: "https://openrouter.ai/api/v1", models: [{ id: "a" }, { id: "b" }] }] };
  const snapshot = await buildServerSnapshot(catalog, { OFR_PROBE_OPENROUTER_API_KEY: "k" }, null, {
    nowMs: now,
    batch: 0,
    fetcher: async () => new Response("{}", { status: 429 }),
  });
  assert.equal(snapshot.providers.openrouter.availability, "unverified");
  const merged = mergeServerStatus(catalog, snapshot, now).providers[0];
  assert.equal(merged.availability, "unverified");
  assert.ok(merged.models.every((model) => model.availability === "unverified"));
});

test("a credential with no recognised prefix is still redacted", async () => {
  // The pattern list only knows the key formats we have seen. credentialFor
  // accepts an arbitrary secret string — a Gitee private token has no sk_/gsk_
  // style prefix — and upstream_error is served by the unauthenticated
  // /api/status and spread into /api/catalog, so a prefix allowlist alone
  // publishes the key the moment a provider echoes it back.
  const secret = "9f3c1ba77e0d4e2b8c5a6f10d2e94b77";
  const provider = { id: "deepseek", api: "https://api.deepseek.com/v1", models: [{ id: "m" }] };
  const result = await probeModel(provider, provider.models[0], { OFR_PROBE_DEEPSEEK_API_KEY: secret }, async () =>
    new Response(JSON.stringify({ error: { message: `token ${secret} is not authorized` } }), { status: 400 }));
  assert.ok(!result.upstream_error.includes(secret), result.upstream_error);
  assert.match(result.upstream_error, /redacted-credential/);
});

test("a percent-encoded echo of the credential is redacted too", async () => {
  const secret = "tok/en+with=specials";
  const provider = { id: "groq", api: "https://api.groq.com/openai/v1", models: [{ id: "m" }] };
  const result = await probeModel(provider, provider.models[0], { OFR_PROBE_GROQ_API_KEY: secret }, async () =>
    new Response(JSON.stringify({ error: { message: `bad key ${encodeURIComponent(secret)} here` } }), { status: 401 }));
  assert.ok(!result.upstream_error.includes(encodeURIComponent(secret)), result.upstream_error);
});

test("upstream_error is bounded so a hostile body cannot bloat the KV snapshot", async () => {
  const provider = { id: "groq", api: "https://api.groq.com/openai/v1", models: [{ id: "m" }] };
  const result = await probeModel(provider, provider.models[0], { OFR_PROBE_GROQ_API_KEY: "k" }, async () =>
    new Response(JSON.stringify({ error: { message: "x".repeat(5000) } }), { status: 500 }));
  assert.ok(result.upstream_error.length <= 300, `length ${result.upstream_error.length}`);
});

test("a whitespace-only secret reports no_server_credential instead of sending an empty Bearer", async () => {
  // ai.gitee.com returns 400 — not 401 — for `Authorization: Bearer ` with an
  // empty credential (verified live). Without trimming, a blank Cloudflare
  // secret is indistinguishable from a valid one in our own output.
  const provider = { id: "deepseek", api: "https://api.deepseek.com/v1", models: [{ id: "m" }] };
  let called = false;
  const result = await probeModel(provider, provider.models[0], { OFR_PROBE_DEEPSEEK_API_KEY: "   " }, async () => {
    called = true;
    return new Response("{}", { status: 400 });
  });
  assert.equal(result.status, "no_server_credential");
  assert.equal(result.availability, "unverified");
  assert.equal(called, false, "no request may be sent with a blank credential");
});

test("speed_tier_zh is recomputed from the merged per-model evidence", () => {
  // public_catalog.py derives it from the PROVIDER's availability and latency
  // at export time, and mergeServerStatus spreads evidence objects that contain
  // no such key — so the frozen provider-derived string survives onto the live
  // catalog. Measured on production: 17 models advertised 中等/较慢 while
  // unavailable, and 2 advertised 当前不可用 while responding in under a second.
  const now = Date.parse("2026-08-03T00:00:00Z");
  const checkedAt = new Date(now - 60_000).toISOString();
  const catalog = {
    providers: [{
      id: "p",
      models: [
        { id: "fast", speed_tier_zh: "当前不可用" },
        { id: "slow", speed_tier_zh: "快" },
        { id: "down", speed_tier_zh: "中等" },
        { id: "nostatus", speed_tier_zh: "快" },
      ],
    }],
  };
  const snapshot = {
    schema_version: 2,
    as_of: checkedAt,
    providers: {},
    models: {
      "p/fast": { availability: "available", latency_ms: 800, checked_at: checkedAt },
      "p/slow": { availability: "available", latency_ms: 4000, checked_at: checkedAt },
      "p/down": { availability: "unavailable", latency_ms: 12000, checked_at: checkedAt },
    },
  };
  const models = mergeServerStatus(catalog, snapshot, now).providers[0].models;
  const tier = (id) => models.find((m) => m.id === id).speed_tier_zh;
  assert.equal(tier("fast"), "快");
  assert.equal(tier("slow"), "较慢");
  assert.equal(tier("down"), "当前不可用");
  // No surviving evidence: not a speed claim at all.
  assert.equal(tier("nostatus"), "未测");
});

/* The KV provider summary is written once at probe time and never decays. The
   model evidence beside it does decay, through recent()/STATUS_STALE_MS. Serving
   the frozen summary therefore rendered a green provider card sitting directly
   above its own "候选未验证" model badges — starting at 46 minutes, and
   byte-identically at 3 days and at 30 days. */
const agedSnapshot = (nowMs, ageMs) => {
  const checkedAt = new Date(nowMs - ageMs).toISOString();
  return {
    schema_version: 2,
    as_of: checkedAt,
    providers: {
      p: {
        availability: "available",
        reason: "Cloudflare 服务器已验证 2/2 个模型可用",
        latency_ms: 900,
        checked_at: checkedAt,
      },
    },
    models: {
      "p/a": { availability: "available", latency_ms: 900, checked_at: checkedAt },
      "p/b": { availability: "available", latency_ms: 800, checked_at: checkedAt },
    },
  };
};
const twoModelCatalog = { providers: [{ id: "p", models: [{ id: "a" }, { id: "b" }] }] };

test("a stale KV snapshot cannot keep a provider green", () => {
  const now = Date.parse("2026-08-03T00:00:00Z");
  for (const ageMs of [46 * 60 * 1000, 3 * 86_400_000, 30 * 86_400_000]) {
    const provider = mergeServerStatus(twoModelCatalog, agedSnapshot(now, ageMs), now).providers[0];
    assert.equal(provider.availability, "unverified", `age ${ageMs}ms`);
    assert.equal(provider.latency_ms, null);
    assert.ok(provider.models.every((model) => model.availability === "unverified"));
  }
});

test("fresh evidence still produces a green provider", () => {
  const now = Date.parse("2026-08-03T00:00:00Z");
  const provider = mergeServerStatus(twoModelCatalog, agedSnapshot(now, 60_000), now).providers[0];
  assert.equal(provider.availability, "available");
  assert.equal(provider.latency_ms, 800);
  assert.ok(provider.models.every((model) => model.availability === "available"));
});

test("the provider verdict never contradicts its own model badges", () => {
  const now = Date.parse("2026-08-03T00:00:00Z");
  const fresh = new Date(now - 60_000).toISOString();
  const stale = new Date(now - 3 * 86_400_000).toISOString();
  const snapshot = {
    schema_version: 2,
    as_of: fresh,
    providers: { p: { availability: "available", reason: "旧摘要", latency_ms: 900, checked_at: stale } },
    models: {
      "p/a": { availability: "unavailable", reason: "提供商服务返回 HTTP 503", latency_ms: 120, checked_at: fresh },
      "p/b": { availability: "available", latency_ms: 800, checked_at: stale },
    },
  };
  const provider = mergeServerStatus(twoModelCatalog, snapshot, now).providers[0];
  // b's evidence expired, so only a's "unavailable" survives; the provider must
  // follow it rather than the summary that still says available.
  assert.equal(provider.availability, "unavailable");
  assert.equal(provider.reason, "提供商服务返回 HTTP 503");
});

test("a KV miss must not advertise a Cloudflare measurement", () => {
  const merged = mergeServerStatus({ providers: [] }, null, Date.parse("2026-08-03T00:00:00Z"));
  assert.notEqual(merged.status_source, "cloudflare-server-probe");
  assert.ok(!merged.status_note.includes("实测"), `status_note claimed measurement: ${merged.status_note}`);
});

test("rotating server snapshot stays below one half of the model catalog", async () => {
  const catalog = {
    providers: [{
      id: "opencode-zen-free",
      api: "https://opencode.ai/zen/v1",
      models: [0, 1, 2, 3, 4].map((index) => ({ id: `m${index}`, upstream_id: `m${index}` })),
    }],
  };
  let requests = 0;
  const snapshot = await buildServerSnapshot(catalog, {}, null, {
    batch: 0,
    nowMs: Date.parse("2026-08-02T00:00:00Z"),
    fetcher: async () => {
      requests += 1;
      return new Response("{}", { status: 200 });
    },
  });
  assert.equal(snapshot.checked_models, 3);
  assert.equal(requests, 3);
  assert.equal(Object.keys(snapshot.models).length, 3);
  assert.equal(snapshot.providers["opencode-zen-free"].availability, "available");
});

test("public catalog discards the old local snapshot and merges server evidence", () => {
  const catalog = {
    status_as_of: "old-local-time",
    providers: [{
      id: "deepseek",
      availability: "unavailable",
      reason: "old local failure",
      models: [{ id: "deepseek-chat", availability: "unavailable" }],
    }],
  };
  const checkedAt = "2026-08-02T00:00:00.000Z";
  const snapshot = {
    schema_version: 2,
    as_of: checkedAt,
    scope: "server probe",
    providers: {
      deepseek: { availability: "available", reason: "server ok", latency_ms: 99, checked_at: checkedAt },
    },
    models: {
      "deepseek/deepseek-chat": { availability: "available", reason: "server ok", latency_ms: 99, checked_at: checkedAt },
    },
  };
  const merged = mergeServerStatus(catalog, snapshot, Date.parse("2026-08-02T00:10:00Z"));
  assert.equal(merged.status_source, "cloudflare-server-probe");
  assert.equal(merged.providers[0].availability, "available");
  assert.equal(merged.providers[0].models[0].availability, "available");
  assert.equal(merged.status_as_of, checkedAt);
});

test("server status freshness expires independently of browser refreshes", () => {
  const now = Date.parse("2026-08-02T01:00:00Z");
  assert.equal(statusIsStale({ as_of: "2026-08-02T00:50:00Z" }, now), false);
  assert.equal(statusIsStale({ as_of: "2026-08-02T00:30:00Z" }, now), true);
});

test("catalog API replaces the bundled local status with the Cloudflare snapshot", async () => {
  const checkedAt = new Date().toISOString();
  const staticCatalog = {
    provider_count: 1,
    model_count: 1,
    providers: [{
      id: "deepseek",
      api: "https://api.deepseek.com/v1",
      availability: "unavailable",
      reason: "old local result",
      models: [{ id: "deepseek-chat", availability: "unavailable" }],
    }],
  };
  const values = new Map([
    ["catalog", { schema_version: 2, generated_at: checkedAt, providers: [] }],
    [STATUS_KEY, {
      schema_version: 2,
      as_of: checkedAt,
      scope: "server probe",
      providers: { deepseek: { availability: "available", reason: "server ok", latency_ms: 88, checked_at: checkedAt } },
      models: { "deepseek/deepseek-chat": { availability: "available", reason: "server ok", latency_ms: 88, checked_at: checkedAt } },
    }],
  ]);
  const env = {
    ASSETS: { fetch: async () => Response.json(staticCatalog) },
    DISCOVERY: {
      get: async (key) => values.get(key) ?? null,
      put: async (key, value) => values.set(key, JSON.parse(value)),
      delete: async (key) => values.delete(key),
    },
  };
  const background = [];
  const response = await worker.fetch(new Request("https://open-free-router.zhanglu-net.workers.dev/api/catalog"), env, {
    waitUntil: (promise) => background.push(promise),
  });
  assert.equal(response.status, 200);
  const catalog = await response.json();
  assert.equal(catalog.status_source, "cloudflare-server-probe");
  assert.equal(catalog.providers[0].availability, "available");
  assert.equal(catalog.providers[0].models[0].availability, "available");
  assert.equal(background.length, 0);
});
