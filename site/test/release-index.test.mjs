import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import { fetchCatalog } from "../scripts/fetch-results.mjs";
import { scenarios } from "../src/lib/results.mjs";

const revision = "a".repeat(40);
const tag = "benchmark-34-1";
const withdrawal = { reason: "The adapter skipped signature verification.", date: "2024-02-29" };

function catalog(indexFor, snapshotFields = {}) {
  const snapshot = {
    schema: 1, revision, run_id: 34, attempt: 1, started_at: "2024-01-02T03:04:05Z",
    scenarios: Object.fromEntries(Object.keys(scenarios).map((id) => [id, null])), ...snapshotFields,
  };
  const bytes = Buffer.from(JSON.stringify(snapshot));
  const digest = "sha256:" + createHash("sha256").update(bytes).digest("hex");
  const release = {
    tag_name: tag, immutable: true, draft: false,
    assets: [{ id: 33, digest, name: "snapshot.json", size: bytes.byteLength }],
  };
  const request = async (url) => {
    const { pathname } = new URL(url);
    if (pathname.includes("/contents/")) return Response.json(indexFor({ tag, revision, digest }));
    if (pathname.endsWith("/assets/33")) return new Response(bytes);
    return Response.json([release]);
  };
  return fetchCatalog("org/repo", "", "", request);
}

test("only the committed index supplies a withdrawal and the release remains readable", async () => {
  const [withdrawn] = await catalog((entry) => [{ ...entry, withdrawal }]);
  assert.deepEqual(withdrawn.withdrawal, withdrawal);
  assert.equal(withdrawn.revision, revision);
  const [active] = await catalog((entry) => [entry], { withdrawal });
  assert.equal(Object.hasOwn(active, "withdrawal"), false);
});

test("rejects a hidden release, conflicting index entries and invalid withdrawal records", async () => {
  await assert.rejects(catalog(() => []), /benchmark-34-1.*absent from the committed index/);
  await assert.rejects(catalog((entry) => [{ ...entry, tag: [entry.tag] }]), /invalid tags/);
  await assert.rejects(catalog((entry) => [entry, { ...entry, withdrawal }]), /Duplicate.*benchmark-34-1/);
  for (const invalid of [
    null, { ...withdrawal, date: "2025-02-29" }, { ...withdrawal, reason: " " },
    { ...withdrawal, reason: "a\nb" }, { ...withdrawal, reason: "a".repeat(501) },
    { ...withdrawal, reason: "\uFEFFhidden" },
  ]) {
    await assert.rejects(catalog((entry) => [{ ...entry, withdrawal: invalid }]), /Invalid withdrawal.*benchmark-34-1/);
  }
});

test("rechecks index membership when a release was indexed during pagination", async () => {
  let reads = 0;
  const [run] = await catalog((entry) => (++reads === 1 ? [] : [entry]));
  assert.equal(reads, 2);
  assert.equal(run.run_id, 34);
});

test("identifies which immutable release today's validator cannot read", async () => {
  await assert.rejects(catalog((entry) => [entry], { schema: -1 }), /benchmark-34-1.*Unrecognized benchmark snapshot/);
});

test("downloads a large archive with four simultaneous snapshots at most", async () => {
  const { collectReleases } = await import("../scripts/fetch-results.mjs");
  const bodies = [];
  const releases = Array.from({ length: 150 }, (_, index) => {
    const id = index + 1;
    const body = Buffer.from(JSON.stringify({
      schema: 1, revision, run_id: id, attempt: 1, started_at: "2024-01-02T03:04:05Z",
      scenarios: Object.fromEntries(Object.keys(scenarios).map((key) => [key, null])),
    }));
    bodies[id] = body;
    return { tag_name: `benchmark-${id}-1`, immutable: true, draft: false,
      assets: [{ id, name: "snapshot.json", size: body.length, digest: "sha256:" + createHash("sha256").update(body).digest("hex") }] };
  });
  let active = 0;
  let peak = 0;
  const results = await collectReleases(releases, async (id) => {
    active++;
    peak = Math.max(peak, active);
    await new Promise((resolve) => setImmediate(resolve));
    active--;
    return bodies[id];
  });
  assert.equal(peak, 4);
  assert.deepEqual(results.map((result) => result.run_id), releases.map((release) => release.assets[0].id));
});

test("retries throttling and stops immediately on permission denial", async () => {
  let calls = 0;
  const request = async () => ++calls === 1
    ? new Response("", { status: 429, headers: { "Retry-After": "0" } }) : Response.json([]);
  assert.deepEqual(await fetchCatalog("org/repo", "", "", request), []);
  assert.equal(calls, 3);
  calls = 0;
  await assert.rejects(fetchCatalog("org/repo", "", "", async () => {
    calls++;
    return Response.json({message: "Access denied"}, {status: 403});
  }), /403/);
  assert.equal(calls, 1);
});

test("waits until the primary limit resets before retrying the index", async (t) => {
  t.mock.timers.enable({ apis: ["Date", "setTimeout"], now: 10_000 });
  let calls = 0;
  const fetched = fetchCatalog("org/repo", "", "", async () => ++calls === 1
    ? new Response("", { status: 403, headers: { "X-RateLimit-Reset": "12", "X-RateLimit-Remaining": "0" } })
    : Response.json([]));
  await new Promise((resolve) => setImmediate(resolve));
  t.mock.timers.tick(1_999);
  assert.equal(calls, 1);
  t.mock.timers.tick(1);
  assert.deepEqual(await fetched, []);
  assert.equal(calls, 3);
});
