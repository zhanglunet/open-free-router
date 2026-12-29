import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

import { SLOW_PROBE_MINUTES, buildServerSnapshot, mergeServerStatus } from "../worker/probe.js";
import { projectProbeSnapshot } from "../scripts/refresh-provider-status.mjs";

const SLOW = "google-ai-studio/gemini-3.6-flash";
const MIN = 60 * 1000;
const START = Date.parse("2026-12-29T00:00:00Z");
const catalog = JSON.parse(await readFile(new URL("../site/data/catalog.json", import.meta.url), "utf8"));
const google = { providers: catalog.providers.filter((p) => p.id === "google-ai-studio") };
const ENV = { OFR_PROBE_GOOGLE_AI_STUDIO_API_KEY: "test-key" };

/* probeModel stamps checked_at with the wall clock, so the clock is mocked. */
async function run(t, { minutes, step = 15, env = ENV, status = () => 200, onRound = () => {}, jitter = () => 0 }) {
  t.mock.timers.enable({ apis: ["Date"], now: START });
  let snapshot = null;
  const sent = [];
  for (let minute = 0, round = 0; minute < minutes; minute += step, round += 1) {
    const nowMs = START + minute * MIN + jitter(round);
    t.mock.timers.setTime(nowMs);
    snapshot = await buildServerSnapshot(google, env, snapshot, {
      nowMs,
      fetcher: async (_url, options) => {
        const { model } = JSON.parse(options.body);
        sent.push({ model, minute });
        return new Response("{}", { status: status(model, minute) });
      },
    });
    onRound(snapshot, nowMs, minute);
  }
  return { snapshot, sent, count: (id) => sent.filter((s) => s.model === id).length };
}

const slowModel = (snapshot, nowMs) =>
  mergeServerStatus(google, snapshot, nowMs).providers[0].models.find((m) => m.id === "gemini-3.6-flash");

test("every slow-probe key names a model that is still in the catalog", () => {
  const keys = new Set(catalog.providers.flatMap((p) => p.models.map((m) => `${p.id}/${m.id}`)));
  for (const key of Object.keys(SLOW_PROBE_MINUTES)) assert.ok(keys.has(key), `${key}: remove or rename the entry`);
});

test("a day of cron rounds sends 6 requests to the slow model and 48 to the others", async (t) => {
  const { count } = await run(t, { minutes: 24 * 60 });
  assert.equal(count("gemini-3.6-flash"), 6);
  assert.equal(count("gemini-3.5-flash-lite"), 48);
});

test("cron jitter does not push a slow probe to a later round", async (t) => {
  // The first probe (round 1) runs 50 s late, so the next slot is 4 h minus 50 s away.
  const { sent } = await run(t, { minutes: 5 * 60, jitter: (round) => (round === 1 ? 50_000 : 0) });
  assert.deepEqual(sent.filter((s) => s.model === "gemini-3.6-flash").map((s) => s.minute), [15, 255]);
});

test("one success keeps the slow model available between probes, on the live and published views", async (t) => {
  const { sent } = await run(t, {
    minutes: 24 * 60,
    onRound: (snapshot, nowMs, minute) => {
      if (minute < 30) return; // both batches need one turn first
      const model = slowModel(snapshot, nowMs);
      assert.equal(model.availability, "available", `live view at minute ${minute}`);
      assert.equal(model.probe_interval_minutes, 240);
      const { status } = projectProbeSnapshot(snapshot, {
        catalogProviderIds: ["google-ai-studio"], catalogModelKeys: [SLOW], nowMs,
      });
      assert.equal(status.models[SLOW].availability, "available", `published view at minute ${minute}`);
    },
  });
  assert.ok(sent.length);
});

test("being throttled does not make the slow model retry sooner", async (t) => {
  const first = { seen: false };
  const { count } = await run(t, {
    minutes: 24 * 60,
    status: (model) => {
      if (model !== "gemini-3.6-flash") return 200;
      if (first.seen) return 429;
      first.seen = true;
      return 200;
    },
  });
  assert.equal(count("gemini-3.6-flash"), 6);
});

test("the slow model's evidence still expires, and other models keep the 45 minute limit", async (t) => {
  const { snapshot, sent } = await run(t, { minutes: 30 });
  const probedAt = START + sent.find((s) => s.model === "gemini-3.6-flash").minute * MIN;
  assert.equal(slowModel(snapshot, probedAt + 285 * MIN).availability, "available");
  assert.equal(slowModel(snapshot, probedAt + 286 * MIN).availability, "unverified");
  const others = mergeServerStatus(google, snapshot, START + 70 * MIN).providers[0].models
    .filter((m) => m.id !== "gemini-3.6-flash");
  assert.ok(others.every((m) => m.availability === "unverified"));
});

test("a missing key, or an unusable planned time, never delays the slow probe", async (t) => {
  const { snapshot } = await run(t, { minutes: 30, env: {} });
  assert.deepEqual(snapshot.slow_probe_next, {});
  for (const attempt of ["not a date", "2030-01-01T00:00:00Z"]) {
    let hits = 0;
    for (const batch of [0, 1]) {
      await buildServerSnapshot(google, ENV, { models: {}, slow_probe_next: { [SLOW]: attempt } }, {
        nowMs: START,
        batch,
        fetcher: async (_url, options) => {
          if (JSON.parse(options.body).model === "gemini-3.6-flash") hits += 1;
          return new Response("{}", { status: 200 });
        },
      });
    }
    assert.equal(hits, 1, attempt);
  }
});

const slowMinutes = (sent) => sent.filter((s) => s.model === "gemini-3.6-flash").map((s) => s.minute);

for (const failure of [503, 500, "timeout", "network"]) {
  test(`a transient failure (${failure}) is retried after 2 hours, then the normal interval returns`, async (t) => {
    const { sent, snapshot } = await run(t, {
      minutes: 10 * 60,
      status: (model, minute) => {
        if (model !== "gemini-3.6-flash" || minute > 15) return 200;
        if (failure === "timeout") throw Object.assign(new Error("timed out"), { name: "TimeoutError" });
        if (failure === "network") throw new TypeError("fetch failed");
        return failure;
      },
    });
    assert.deepEqual(slowMinutes(sent), [15, 135, 375]);
    assert.equal(snapshot.models[SLOW].availability, "available");
  });
}

test("a throttled slow probe waits the full interval, not the short retry", async (t) => {
  const { sent } = await run(t, {
    minutes: 10 * 60,
    status: (model) => (model === "gemini-3.6-flash" ? 429 : 200),
  });
  assert.deepEqual(slowMinutes(sent), [15, 255, 495]);
});

test("a whole day of transient failures stays at 12 requests, under the quota of 20", async (t) => {
  const { count } = await run(t, {
    minutes: 24 * 60,
    status: (model) => (model === "gemini-3.6-flash" ? 503 : 200),
  });
  assert.equal(count("gemini-3.6-flash"), 12);
});
