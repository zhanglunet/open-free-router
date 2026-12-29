import test from "node:test";
import assert from "node:assert/strict";

import worker from "../worker/index.js";
import { STATUS_KEY, buildServerSnapshot, mergeServerStatus } from "../worker/probe.js";

const catalog = {
  providers: [
    { id: "nvidia-nim", api: "https://nim.example/v1", models: [{ id: "glm", upstream_id: "z/glm" }] },
    { id: "google-ai-studio", api: "https://google.example/v1", models: [{ id: "gemini-3.6-flash" }] },
  ],
};
const ENV = { OFR_PROBE_NVIDIA_NIM_API_KEY: "k", OFR_PROBE_GOOGLE_AI_STUDIO_API_KEY: "k" };
const timeout = () => { throw Object.assign(new Error("timed out"), { name: "TimeoutError" }); };

/* `answers` are the replies to successive model requests; undefined = timeout. */
function upstream(...answers) {
  const sent = [];
  const fetcher = async (url, options) => {
    if (String(url).endsWith("/cdn-cgi/trace")) return new Response("fl=1\ncolo=NRT\n");
    sent.push(JSON.parse(options.body).model);
    const status = answers[sent.length - 1];
    return status ? new Response("{}", { status }) : timeout();
  };
  return { sent, fetcher };
}
const run = (fetcher, options = {}) =>
  buildServerSnapshot(catalog, ENV, null, { batch: 0, retryTimeouts: true, fetcher, ...options });

test("a model that answers the second try is available", async () => {
  const { sent, fetcher } = upstream(undefined, 200);
  const snapshot = await run(fetcher);
  const result = snapshot.models["nvidia-nim/glm"];
  assert.deepEqual(sent, ["z/glm", "z/glm"]);
  assert.equal(result.availability, "available");
  assert.equal(result.retried_after_timeout, true);
  assert.equal(result.probe_colo, "NRT");
  assert.equal(mergeServerStatus(catalog, snapshot).providers[0].models[0].availability, "available");
});

test("two timeouts stay unverified, and the reason names the longer wait", async () => {
  const { sent, fetcher } = upstream();
  const result = (await run(fetcher)).models["nvidia-nim/glm"];
  assert.equal(sent.length, 2);
  assert.equal(result.availability, "unverified");
  assert.equal(result.status, "timeout");
  assert.match(result.reason, /45 秒/);
});

test("an error on the second try is reported as that error", async () => {
  const { fetcher } = upstream(undefined, 503);
  assert.equal((await run(fetcher)).models["nvidia-nim/glm"].status, "http_503");
});

test("only timeouts are retried", async () => {
  for (const status of [200, 429, 503]) {
    const { sent, fetcher } = upstream(status, 200);
    await run(fetcher);
    assert.equal(sent.length, 1, `HTTP ${status}`);
  }
});

test("a slowly probed model is not retried, so its daily quota holds", async () => {
  const { sent, fetcher } = upstream();
  await run(fetcher, { batch: 1 });
  assert.deepEqual(sent, ["gemini-3.6-flash"]);
});

test("the scheduled run retries; a refresh started by a page view does not", async (t) => {
  t.mock.method(console, "log", () => {});
  const both = { providers: [{ ...catalog.providers[0], models: [{ id: "a" }, { id: "b" }] }] };
  const trial = async (start) => {
    const { sent, fetcher } = upstream();
    t.mock.method(globalThis, "fetch", fetcher);
    const store = new Map();
    const waiting = [];
    const env = {
      ...ENV,
      ASSETS: { fetch: async () => new Response(JSON.stringify(both)) },
      DISCOVERY: {
        get: async (key) => (store.has(key) ? JSON.parse(store.get(key)) : null),
        put: async (key, value) => { store.set(key, key === STATUS_KEY ? value : JSON.stringify(value)); },
        delete: async (key) => { store.delete(key); },
      },
    };
    await start(env, { waitUntil: (promise) => waiting.push(promise) });
    await Promise.all(waiting);
    return sent.length;
  };
  const scheduledTime = Date.parse("2026-12-29T01:15:00Z");
  assert.equal(await trial((env, ctx) => worker.scheduled({ scheduledTime }, env, ctx)), 2);
  assert.equal(await trial((env, ctx) => worker.fetch(new Request("https://site.example/api/catalog?discovery=0"), env, ctx)), 1);
});
