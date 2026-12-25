import { expect, test } from "bun:test";
import { laneHistory, laneRecord, normalize, parseJson } from "../../tools/aiwithdav3_review_lib.ts";

test("takes the last JSON verdict out of chatty output", () => {
  const o = parseJson('thinking {"x":1} ... final:\n{"verdict":"READY","findings":[]} trailing');
  expect(o.verdict).toBe("READY");
});
test("reads a fenced JSON answer", () => {
  expect(parseJson('```json\n{"verdict":"CHANGES","findings":[{"file":"a.js","line":3,"severity":"blocking","confidence":90,"claim":"x"}]}\n```').verdict).toBe("CHANGES");
});
test("no JSON fails closed", () => { expect(() => parseJson("looks good to me")).toThrow(); });
test("a verdict other than READY/CHANGES fails closed", () => { expect(() => normalize("l", { verdict: "LGTM" })).toThrow(); });
test("malformed findings fail the lane instead of vanishing", () => {
  const ok = normalize("codex", { verdict: "CHANGES", findings: [{ file: "a.js", line: "7", severity: "blocking", confidence: 90, claim: "bad" }] });
  expect(ok.findings[0]).toMatchObject({ line: 7, confidence: 90, severity: "blocking", lane: "codex" });
  expect(() => normalize("l", { verdict: "CHANGES", findings: "blocking auth bug" })).toThrow("not a list");
  expect(() => normalize("l", { verdict: "CHANGES", findings: [{ claim: "no file", severity: "blocking", confidence: 90 }] })).toThrow("lacks file");
  expect(() => normalize("l", { verdict: "CHANGES", findings: [{ file: "a", claim: "c", severity: "critical", confidence: 90 }] })).toThrow("severity");
  expect(() => normalize("l", { verdict: "CHANGES", findings: [{ file: "a", claim: "c", severity: "blocking", confidence: 400 }] })).toThrow("confidence");
});

test("reads a pretty-printed verdict", () => {
  expect(parseJson('{\n  "verdict": "CHANGES",\n  "findings": []\n}').verdict).toBe("CHANGES");
});

test("braces inside strings do not end the object", () => {
  const o = parseJson('{"verdict":"CHANGES","findings":[{"file":"a.go","severity":"blocking","confidence":90,"claim":"map {x} is nil }"}]}');
  expect(o.findings[0].claim).toBe("map {x} is nil }");
});
test("a truncated answer fails closed", () => { expect(() => parseJson('{"verdict":"CHANGES","findings":[{"file":"a"')).toThrow(); });

import { changedFiles, playbookText, ungrounded } from "../../tools/aiwithdav3_review_lib.ts";
const DIFF = "diff --git a/x.go b/x.go\n--- a/x.go\n+++ b/x.go\n@@ -1 +1 @@\n-a\n+b\n";
test("grounding rejects files outside the diff and lines past the end", () => {
  const files = changedFiles(DIFF);
  const lc = (f: string) => (f === "x.go" ? 40 : null);
  const F = (file: string, line?: number) => ({ file, line, severity: "blocking" as const, confidence: 90, claim: "c" });
  expect(ungrounded(F("x.go", 12), files, lc)).toBeNull();
  expect(ungrounded(F("y.go", 1), files, lc)).toContain("not changed");
  expect(ungrounded(F("x.go", 99), files, lc)).toContain("no line 99");
});
test("playbook dedupes and keeps the newest lessons", () => {
  const t = playbookText([{ at: "1", repo: "r", lesson: "gofmt whitespace is not a syntax error" }, { at: "2", repo: "r", lesson: "gofmt whitespace is not a syntax error" }, { at: "3", repo: "r", lesson: "tests exist under tests/bun" }]);
  expect(t.split("\n- ").length).toBe(3);
  expect(t.indexOf("tests exist")).toBeLessThan(t.indexOf("gofmt"));
});

const HOUR = 3_600_000, T0 = Date.parse("2026-11-18T02:00:00Z");
const run = (h: number, s: any) => ({ at: new Date(T0 + h * HOUR).toISOString(), lanes: { nv: s } });
const fail = { ok: false, err: "Failed with exit code 1" }, skip = { ok: false, err: "benched (5 failures in a row)" };
test("a lane is benched after five real failures in a row", () => {
  expect(laneRecord([0, 0, 0, 0].map((h) => run(h, fail)), T0).benched.has("nv")).toBe(false);
  expect(laneRecord([0, 0, 0, 0, 0].map((h) => run(h, fail)), T0 + HOUR).benched.has("nv")).toBe(true);
});
test("skipped runs do not keep a lane benched", () => {
  const runs = [...[0, 0, 0, 0, 0].map((h) => run(h, fail)), ...[1, 2, 3, 4, 5, 6, 7].map((h) => run(h, skip))];
  expect(laneRecord(runs, T0 + 5 * HOUR).benched.has("nv")).toBe(true);
  expect(laneRecord(runs, T0 + 7 * HOUR).benched.has("nv")).toBe(false);
  expect(laneRecord(runs, T0).stat.nv).toMatchObject({ n: 5, fail: 5, streak: 5 });
});
test("a failed retry benches it again, a good one clears it", () => {
  const five = [0, 0, 0, 0, 0].map((h) => run(h, fail));
  expect(laneRecord([...five, run(8, fail)], T0 + 9 * HOUR).benched.has("nv")).toBe(true);
  expect(laneRecord([...five, run(8, { ok: true }), run(9, fail)], T0 + 9 * HOUR).benched.has("nv")).toBe(false);
});
test("only a real failure moves the retry clock", () => {
  const five = [0, 0, 0, 0, 0].map((h) => run(h, fail));
  expect(laneRecord([...five, run(5, skip), run(5, skip)], T0 + 7 * HOUR).stat.nv.lastFailure).toBe(T0);
  expect(laneRecord([run(0, fail), run(3, { ok: true })], T0 + 4 * HOUR).stat.nv.lastFailure).toBe(T0);
});
test("many skipped runs neither end the bench early nor soften a failed retry", () => {
  const five = [0, 0, 0, 0, 0].map((h) => run(h, fail)), skips = Array.from({ length: 30 }, () => run(1, skip));
  expect(laneHistory([...five, ...skips], T0 + 2 * HOUR).benched.has("nv")).toBe(true);
  expect(laneHistory([...five, ...skips], T0 + 7 * HOUR).benched.has("nv")).toBe(false);
  expect(laneHistory([...five, ...skips, run(7, fail)], T0 + 8 * HOUR).benched.has("nv")).toBe(true);
  expect(laneHistory([...five, ...skips], T0).runs.length).toBe(20);
});
