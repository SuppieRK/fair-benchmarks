import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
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
    if (pathname.endsWith("/snapshot.json")) return new Response(bytes);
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

test("990 cold and hot snapshots refresh metadata, recover damaged bytes and reveal removals", async (t) => {
  const cache = await mkdtemp(join(tmpdir(), "benchmark-snapshots-"));
  t.after(() => rm(cache, { recursive: true, force: true }));
  const items = Array.from({length: 990}, (_, i) => {
    const run = {schema: 1, revision, run_id: i + 1, attempt: 1, started_at: "2024-01-02T03:04:05Z",
      scenarios: Object.fromEntries(Object.keys(scenarios).map((id) => [id, null]))};
    const bytes = Buffer.from(JSON.stringify(run));
    const digest = "sha256:" + createHash("sha256").update(bytes).digest("hex");
    const tag = `benchmark-${i + 1}-1`;
    return {bytes, record: {tag, revision, digest}, release: {immutable: true, tag_name: tag,
      assets: [{name:"snapshot.json", id: i + 1, digest, size: bytes.length}]}};
  });
  let downloads = 0;
  let releases = items.map(i => i.release);
  const request = async (input, { headers }) => {
    const url = new URL(input);
    if (url.hostname === "github.com") {
      assert.equal(headers.Authorization, undefined);
      const match = /^\/org\/repo\/releases\/download\/benchmark-(\d+)-1\/snapshot\.json$/.exec(url.pathname);
      downloads++;
      return new Response(items[Number(match[1]) - 1].bytes);
    }
    assert.equal(headers.Authorization, "Bearer fixture");
    if (url.pathname.includes("/contents/")) return Response.json(items.map(i => i.record));
    assert.equal(url.pathname, "/repos/org/repo/releases");
    const offset = (Number(url.searchParams.get("page")) - 1) * 100;
    return Response.json(releases.slice(offset, offset + 100));
  };
  const load = () => fetchCatalog("org/repo", "fixture", "", request, cache);
  assert.equal((await load()).length, 990);
  assert.equal(downloads, 990);
  items[0].record.withdrawal = withdrawal;
  assert.deepEqual((await load())[0].withdrawal, withdrawal);
  assert.equal(downloads, 990);
  await writeFile(join(cache, items[0].record.digest.slice(7)), "corrupt");
  await load();
  assert.equal(downloads, 991);
  releases = releases.slice(1);
  await assert.rejects(load(), /archived release benchmark-1-1 is missing/);
});
