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
