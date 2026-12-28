import assert from "node:assert/strict";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, dirname, resolve } from "node:path";
import test from "node:test";
import { acquireLock, cacheRoot, executable, findPython, pythonCandidates } from "../bin/open-free-router.mjs";

test("explicit npm cache path wins", () => {
  assert.match(cacheRoot({ OFR_NPM_HOME: "/tmp/ofr-test" }, "darwin"), /\/tmp\/ofr-test$/);
});

const packageRoot = resolve(import.meta.dirname, "..");
const { version } = JSON.parse(await readFile(resolve(packageRoot, "package.json"), "utf8"));

test("cached environment is keyed by the published version", () => {
  assert.equal(basename(cacheRoot({ XDG_CACHE_HOME: "/tmp/cache" }, "linux")), version);
});

test("npm package and bundled Python source carry the same version", async () => {
  const pyproject = await readFile(resolve(packageRoot, "../../pyproject.toml"), "utf8");
  const init = await readFile(resolve(packageRoot, "../../src/open_free_router/__init__.py"), "utf8");
  assert.equal(pyproject.match(/^version = "(.+)"$/m)[1], version);
  assert.equal(init.match(/^__version__ = "(.+)"$/m)[1], version);
});

test("a shared cache left by another version is rebuilt, a current one is reused", async () => {
  const root = await mkdtemp(resolve(tmpdir(), "ofr-launcher-"));
  try {
    const marker = resolve(root, ".ofr-npm-version");
    const command = executable(root, "linux");
    await mkdir(dirname(command), { recursive: true });
    await writeFile(command, "");
    await writeFile(marker, "0.0.1\n");
    assert.equal(await acquireLock(resolve(root, "lock-old"), marker, command), true);
    await writeFile(marker, `${version}\n`);
    assert.equal(await acquireLock(resolve(root, "lock-current"), marker, command), false);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("virtualenv executable is platform-aware", () => {
  assert.match(executable("/cache", "darwin"), /\/cache\/bin\/open-free-router$/);
  assert.match(executable("C:\\cache", "win32"), /Scripts\/open-free-router\.exe$/);
});

test("python discovery only accepts successful 3.11 check", () => {
  const calls = [];
  const result = findPython((command, args) => {
    calls.push([command, args]);
    return { status: command === "python" ? 0 : 2 };
  }, "darwin");
  assert.deepEqual(result, { command: "python", prefix: [] });
  assert.equal(calls.length, 2);
  assert.match(calls[0][1].at(-1), /3, 11/);
});

test("windows prefers py -3", () => {
  assert.deepEqual(pythonCandidates("win32")[0], ["py", ["-3"]]);
});
