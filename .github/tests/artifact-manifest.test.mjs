import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { retainManifest } from "../benchmark-artifacts/manifest.mjs";

test("a lost acknowledgement only accepts the identical complete manifest", async (t) => {
  const root = await mkdtemp(join(tmpdir(), "manifest-fixture-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const files = { "cohort.json": "cohort", "generator-host.json": "host" };
  const write = (dir, data) => Promise.all(Object.entries(data).map(
    ([name, contents]) => writeFile(join(dir, name), contents)
  ));
  await write(root, files);
  let retained = files;
  let lookups = 0;
  const client = {
    async uploadArtifact() { throw new Error("lost acknowledgement"); },
    async getArtifact() {
      if (++lookups === 1) {
        const error = new Error("artifact is not visible yet");
        error.name = "ArtifactNotFoundError";
        throw error;
      }
      return { artifact: { id: 17 } };
    },
    async downloadArtifact(id, { path }) {
      assert.equal(id, 17);
      await write(path, retained);
    },
  };
  await retainManifest(client, "attempt-1", root);
  assert.equal(lookups, 2);
  for (const invalid of [{ ...files, "cohort.json": "other" }, { "cohort.json": "cohort" },
    { ...files, "obsolete.json": "obsolete" }]) {
    retained = invalid;
    await assert.rejects(retainManifest(client, "attempt-1", root), /lost acknowledgement/);
  }
});
