import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

/* Runs the real script against a real bare remote. Only `gh` is replaced: it
   keeps the open pull requests in a JSON file and applies the real --jq. */
const SCRIPT = fileURLToPath(new URL("../scripts/propose-data-refresh.sh", import.meta.url));
const BRANCH = "data-refresh/latest";

const FAKE_GH = `#!/usr/bin/env node
const fs = require("fs");
const { execFileSync } = require("child_process");
const args = process.argv.slice(2);
const value = (flag) => args[args.indexOf(flag) + 1];
const prs = JSON.parse(fs.readFileSync(process.env.PRS, "utf8"));
fs.appendFileSync(process.env.CALLS, args.slice(0, 3).join(" ") + "\\n");
if (args[0] === "pr" && args[1] === "list") {
  const hits = prs.filter((pr) => pr.head === value("--head") && pr.base === value("--base"));
  process.stdout.write(execFileSync("jq", ["-r", value("--jq")], { input: JSON.stringify(hits) }));
} else if (args[0] === "pr" && args[1] === "create") {
  prs.push({ number: 100 + prs.length, head: value("--head"), base: value("--base"), isCrossRepository: false });
  fs.writeFileSync(process.env.PRS, JSON.stringify(prs));
}
`;

function fixture(t, prs = []) {
  const root = mkdtempSync(join(tmpdir(), "refresh-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const env = {
    ...process.env,
    HOME: root,
    PATH: `${join(root, "bin")}:${process.env.PATH}`,
    PRS: join(root, "prs.json"),
    CALLS: join(root, "calls"),
    GIT_CONFIG_NOSYSTEM: "1",
    BASE_BRANCH: "main",
    CONTENT_CHANGED: "1",
    AGE_DAYS: "1.00",
  };
  const run = (cwd, cmd, ...args) => execFileSync(cmd, args, { cwd, env, encoding: "utf8", stdio: "pipe" }).trim();
  mkdirSync(join(root, "bin"));
  writeFileSync(join(root, "bin", "gh"), FAKE_GH, { mode: 0o755 });
  writeFileSync(env.PRS, JSON.stringify(prs));
  writeFileSync(env.CALLS, "");
  const remote = join(root, "remote.git");
  run(root, "git", "init", "-q", "--bare", "-b", "main", remote);

  const write = (cwd, text) => {
    mkdirSync(join(cwd, "docs"), { recursive: true });
    mkdirSync(join(cwd, "site/data"), { recursive: true });
    writeFileSync(join(cwd, "docs/provider-status.json"), text);
    writeFileSync(join(cwd, "site/data/catalog.json"), text);
  };
  const seed = join(root, "seed");
  run(root, "git", "init", "-q", "-b", "main", seed);
  run(seed, "git", "config", "user.name", "t");
  run(seed, "git", "config", "user.email", "t@example.invalid");
  write(seed, "base");
  run(seed, "git", "add", ".");
  run(seed, "git", "commit", "-qm", "base");
  run(seed, "git", "push", "-q", remote, "main");

  let runs = 0;
  return {
    /** One scheduled run: a fresh checkout of main, as the workflow has. */
    refresh(text) {
      const checkout = join(root, `run-${++runs}`);
      run(root, "git", "clone", "-q", remote, checkout);
      write(checkout, text);
      run(checkout, "bash", SCRIPT);
    },
    /** Something unrelated lands on main. */
    advanceMain() {
      run(seed, "git", "commit", "-q", "--allow-empty", "-m", "other work");
      run(seed, "git", "push", "-q", remote, "main");
    },
    git: (...args) => run(remote, "git", ...args),
    prs: () => JSON.parse(readFileSync(env.PRS, "utf8")),
    closeAll: () => writeFileSync(env.PRS, "[]"),
    calls: () => readFileSync(env.CALLS, "utf8").trim().split("\n"),
  };
}

test("repeated refreshes keep one pull request holding only the newest snapshot", (t) => {
  const repo = fixture(t);
  repo.refresh("day one");
  repo.advanceMain();
  repo.refresh("day two");

  assert.equal(repo.prs().length, 1);
  assert.equal(repo.prs()[0].head, BRANCH);
  assert.equal(repo.git("show", `${BRANCH}:site/data/catalog.json`), "day two");
  // Rebuilt from the current main, not stacked on yesterday's commit.
  assert.equal(repo.git("rev-parse", `${BRANCH}^`), repo.git("rev-parse", "main"));
  assert.equal(repo.git("show", "main:site/data/catalog.json"), "base");
  assert.deepEqual(repo.git("for-each-ref", "--format=%(refname:short)", "refs/heads").split("\n"), [BRANCH, "main"]);
});

test("every refresh dispatches the checks, including one that updates in place", (t) => {
  const repo = fixture(t);
  repo.refresh("day one");
  repo.refresh("day two");
  for (const workflow of ["ci.yml", "site.yml"]) {
    assert.equal(repo.calls().filter((call) => call === `workflow run ${workflow}`).length, 2);
  }
});

test("a new pull request is opened once the previous one is gone", (t) => {
  const repo = fixture(t);
  repo.refresh("day one");
  repo.closeAll();
  repo.refresh("day two");
  assert.equal(repo.prs().length, 1);
});

test("a fork's pull request from a same-named branch does not suppress ours", (t) => {
  const repo = fixture(t, [{ number: 7, head: BRANCH, base: "main", isCrossRepository: true }]);
  repo.refresh("day one");
  assert.equal(repo.prs().filter((pr) => !pr.isCrossRepository).length, 1);
});
