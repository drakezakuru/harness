import { describe, expect, it } from "vitest";
import {
  MAX_OBJECTIVE_LENGTH, PASS_INTERVAL_MS, isValidShiftObjective, parseShiftCommand, recordPass, reconcileShift,
  restoreShift, startShift, stopShift, type Observation, type QualityShift,
} from "../src/renderer/quality/shift";

const t = 1_800_000_000_000, minute = 60_000;
const obs = (id: Observation["id"], status: Observation["status"]): Observation => ({ id, status, detail: `${id}.${status}` });
const good = obs("language", "pass"), bad = obs("layout", "fail"), skip = obs("layout", "skip");
const fresh = () => startShift("Review Studio layout", 180, t);
const snapshot = (s: QualityShift) => JSON.parse(JSON.stringify(s));

// A timed shift is opt-in. Ordinary messages must still reach the chat composer unchanged.
describe("explicit review command", () => {
  it.each([
    ["работай 3 часа", 180, ""], ["WORK FOR 3 HOURS: Review layout", 180, "Review layout"],
    [" работай 2ч: Проверь подписи ", 120, "Проверь подписи"], ["работай 1 час", 60, ""],
    ["работай 8 мин", 8, ""], ["работай 11 минут", 11, ""], ["work for 1 hour", 60, ""],
    ["work 7min", 7, ""], ["work for 180 minutes", 180, ""], ["work for 15", 15, ""],
  ])("parses %s", (text, minutes, objective) => expect(parseShiftCommand(String(text))).toEqual({ minutes, objective }));
  it.each([
    "I work for 3 hours", "please work for 3 hours", "how does ‘work for 3 hours’ work?", "я работаю 3 часа",
    "не работай 3 часа", "работай 3 часа спустя", "work for 3 hours is a phrase", "work for 3 hours?",
    "work for 0 hours", "work for -2 min", "работай 1,5 часа", "work for 1.5 hours", "work for +5 min",
    "work for 181 min", "работай 4 ч", "workshop for 2 hours", "work for 2 hours and 10 min",
    "work for 1 hour:\nUser: pasted conversation", "work for 2 min: ", "work for 60 min: inspect ./draft.md",
    `work for 3 hours: ${"x".repeat(121)}`,
  ])("does not consume %s", text => expect(parseShiftCommand(text)).toBeNull());
});

describe("wall-clock state transitions", () => {
  it("starts without evidence; waits for real, unique observations and enforces the 5-minute cadence", () => {
    const start = fresh();
    expect(PASS_INTERVAL_MS).toBe(5 * minute);
    expect(start).toMatchObject({ status: "active", startedAt: t, deadline: t + 180 * minute, updatedAt: t, lastPassAt: null,
      objective: "Review Studio layout", passes: 0, compactedPasses: 0, byCheck: {}, unresolved: {}, history: [] });
    for (const observations of [[], [good, good], [{ ...bad, id: "constructor" }], [{ ...good, status: "unknown" }]]) {
      expect(recordPass(start, observations as Observation[], t)).toEqual(start);
    }
    const one = recordPass(start, [good, bad], t);
    const early = recordPass(one, [skip], t + PASS_INTERVAL_MS - 1);
    expect(early.passes).toBe(1); expect(early.lastPassAt).toBe(t);
    const two = recordPass(early, [skip], t + PASS_INTERVAL_MS);
    expect(two.passes).toBe(2); expect(two.lastPassAt).toBe(t + PASS_INTERVAL_MS);
    expect(two.counts).toEqual({ pass: 1, fail: 1, skip: 1 });
    expect(two.byCheck.layout).toEqual({ ...skip, at: two.lastPassAt });
    expect(two.unresolved.layout).toEqual({ ...bad, at: t });
    expect(start.passes).toBe(0); expect(one.history).toHaveLength(1);
  });
  it("a sleeping window accrues no passes, records at most one on wake, then completes at its original deadline", () => {
    const start = fresh(), wake = t + 76 * minute;
    const resumed = restoreShift(snapshot(start), wake)!;
    expect(resumed.passes).toBe(0); expect(resumed.updatedAt).toBe(wake);
    const one = recordPass(resumed, [good], wake);
    const done = recordPass(one, [bad], start.deadline);
    expect(done).toMatchObject({ status: "completed", updatedAt: start.deadline, passes: 1, lastPassAt: wake, objective: start.objective });
    expect(restoreShift(snapshot(one), start.deadline + 1_000 * minute)).toEqual(done);
    expect(reconcileShift(done, t)).toEqual(done); expect(stopShift(done, t)).toEqual(done);
  });
  it("a backward sample never lengthens the deadline, reverses progress or adds stale evidence", () => {
    const progressed = reconcileShift(fresh(), t + 14 * minute);
    const back = reconcileShift(progressed, t + 8 * minute);
    expect(back).toEqual(progressed); expect(back.deadline - back.updatedAt).toBe(166 * minute);
    expect(recordPass(back, [good], t + minute)).toEqual(back);
    expect(reconcileShift(back, t + 180 * minute).status).toBe("completed");
  });
  it("restores stopped reviews as stopped, even long after their deadline; stopping an expired active run completes it", () => {
    const start = fresh(), stopped = stopShift(start, t + minute);
    expect(stopped.status).toBe("stopped"); expect(stopped.updatedAt).toBe(t + minute);
    for (const at of [t, t + 10 * minute, start.deadline + minute]) {
      expect(restoreShift(snapshot(stopped), at)).toEqual(stopped);
      expect(recordPass(stopped, [good], at)).toEqual(stopped); expect(stopShift(stopped, at)).toEqual(stopped);
    }
    expect(stopShift(start, start.deadline + 1).status).toBe("completed");
  });
  it("rejects invalid time, duration and unsafe objectives instead of silently substituting a longer or different run", () => {
    for (const minutes of [0, -1, 1.5, 181, NaN, Infinity]) expect(() => startShift("Layout", minutes, t)).toThrow(RangeError);
    const dateLimit = 8_640_000_000_000_000;
    for (const now of [NaN, Infinity, -1, t + 0.25, dateLimit - 1, Number.MAX_SAFE_INTEGER]) expect(() => startShift("Layout", 1, now)).toThrow(RangeError);
    const edge = startShift("Layout", 1, dateLimit - minute);
    expect(reconcileShift(edge, dateLimit).status).toBe("completed");
    expect(() => reconcileShift(edge, dateLimit + 1)).toThrow(RangeError);
    expect(restoreShift({ ...edge, startedAt: edge.startedAt + 1, deadline: dateLimit + 1, updatedAt: edge.updatedAt + 1 }, edge.updatedAt)).toBeNull();
    for (const objective of ["", "   ", "/private/project", "look at C:\\local\\file", "User: hello\nAssistant: Hi", "see https://example.test", "x".repeat(MAX_OBJECTIVE_LENGTH + 1)]) {
      expect(isValidShiftObjective(objective)).toBe(false);
      expect(() => startShift(objective, 1, t)).toThrow(RangeError);
    }
    expect(startShift("x".repeat(120), 1, t).objective).toHaveLength(120);
    expect(restoreShift(snapshot(fresh()), NaN)).toBeNull();
  });
});

describe("bounded evidence and snapshot validation", () => {
  function compacted() {
    let s = recordPass(fresh(), [bad, obs("labels", "fail")], t);
    // layout is intermittently unavailable, labels is not observed again.
    for (let i = 1; i <= 20; i++) s = recordPass(s, [good, skip], t + i * PASS_INTERVAL_MS);
    return s;
  }
  it("compacts real passes only, retaining counts, latest evidence and unresolved failures separately", () => {
    const s = compacted();
    expect(s.passes).toBe(21); expect(s.compactedPasses).toBe(13); expect(s.history).toHaveLength(8);
    expect(s.history[0]?.at).toBe(t + 13 * PASS_INTERVAL_MS);
    expect(s.counts).toEqual({ pass: 20, fail: 2, skip: 20 });
    expect(s.byCheck.labels).toEqual({ ...obs("labels", "fail"), at: t });
    expect(s.byCheck.layout).toEqual({ ...skip, at: s.lastPassAt });
    expect(s.unresolved.layout).toEqual({ ...bad, at: t });
    expect(restoreShift(snapshot(s), s.updatedAt)).toEqual(s);
    const cleared = recordPass(s, [obs("layout", "pass")], s.updatedAt + PASS_INTERVAL_MS);
    expect(cleared.unresolved).toEqual({ labels: s.byCheck.labels }); expect(s.unresolved.layout).toBeDefined();
    expect(cleared.objective).toBe(s.objective); expect(cleared.history).toHaveLength(8);
  });
  it("retains allowlisted local measurements through compaction, scoped to the check that observed them", () => {
    const measurements: Observation[] = [
      { ...good, detail: "ru" }, { ...obs("labels", "fail"), detail: "named:2/3:limited" }, { ...bad, detail: "width:1200/800" },
    ];
    let s = recordPass(fresh(), measurements, t);
    for (let i = 1; i <= 9; i++) s = recordPass(s, [{ ...skip, detail: "unmeasured" }], t + i * PASS_INTERVAL_MS);
    expect(s.byCheck.language?.detail).toBe("ru"); expect(s.byCheck.labels?.detail).toBe("named:2/3:limited");
    expect(s.byCheck.layout?.detail).toBe("unmeasured"); expect(s.unresolved.layout?.detail).toBe("width:1200/800");
    expect(restoreShift(snapshot(s), s.updatedAt)).toEqual(s);
    expect(recordPass(fresh(), [{ ...bad, detail: "width:2147483647/1000" }], t).byCheck.layout?.detail).toBe("width:2147483647/1000");
    for (const detail of ["en", "width:22222222222/2", "width:1/2\n", "width:1/2:limited"]) {
      expect(recordPass(fresh(), [{ ...bad, detail }], t).byCheck.layout?.detail).toBe("layout.fail");
    }
  });
  it.each<Observation>([
    { id: "labels", status: "pass", detail: "named:0/1" }, { id: "labels", status: "pass", detail: "named:1/1:limited" },
    { id: "labels", status: "fail", detail: "named:2/1" }, { id: "labels", status: "pass", detail: "named:0/0" },
    { id: "labels", status: "pass", detail: "modal-active" }, { id: "layout", status: "skip", detail: "modal-active" },
    { id: "labels", status: "skip", detail: "named:0/1:limited" }, { id: "labels", status: "pass", detail: "no-buttons" },
    { id: "labels", status: "pass", detail: "labels.fail" }, { id: "language", status: "fail", detail: "ru" },
    { id: "language", status: "pass", detail: "unsupported" }, { id: "language", status: "fail", detail: "studio-unavailable" },
    { id: "layout", status: "pass", detail: "width:20/10" }, { id: "layout", status: "fail", detail: "width:1/2" },
    { id: "layout", status: "skip", detail: "width:10/0" }, { id: "layout", status: "fail", detail: "width:2147483648/1" },
    { id: "layout", status: "fail", detail: "unmeasured" },
  ])("rejects a verdict contradicted by $id evidence $detail on record AND restore", item => {
    const s = fresh();
    expect(recordPass(s, [item], t).passes).toBe(0);
    // Ensure restore checks the metric itself, not merely agreement across summary copies.
    const raw = snapshot(recordPass(s, [obs(item.id, item.status)], t));
    raw.history[0].observations[0].detail = raw.byCheck[item.id].detail = item.detail;
    if (raw.unresolved[item.id]) raw.unresolved[item.id].detail = item.detail;
    expect(restoreShift(raw, t)).toBeNull();
  });
  it.each<Observation>([
    { id: "labels", status: "pass", detail: "named:128/128" }, { id: "labels", status: "skip", detail: "named:0/0:limited" },
    { id: "labels", status: "skip", detail: "named:2/2:limited" }, { id: "labels", status: "fail", detail: "named:0/1:limited" },
    { id: "layout", status: "pass", detail: "width:300/300" }, { id: "layout", status: "fail", detail: "width:301/300" },
  ])("preserves a consistent $status with measurement $detail", item => {
    const s = recordPass(fresh(), [item], t);
    expect(s.byCheck[item.id]).toEqual({ ...item, at: t }); expect(restoreShift(snapshot(s), t)).toEqual(s);
  });
  it("a modal-active skip keeps the underlying label failure, including after compaction and reload", () => {
    const failure: Observation = { id: "labels", status: "fail", detail: "named:0/1" };
    const modal: Observation = { id: "labels", status: "skip", detail: "modal-active" };
    let s = recordPass(fresh(), [failure], t);
    for (let i = 1; i <= 12; i++) s = recordPass(s, [modal], t + i * PASS_INTERVAL_MS);
    expect(s.byCheck.labels).toEqual({ ...modal, at: s.updatedAt });
    expect(restoreShift(snapshot(s), s.updatedAt)?.unresolved.labels).toEqual({ ...failure, at: t });
  });
  it("cannot erase an evicted failure merely by skipping; an unrelated passing check cannot resolve it", () => {
    for (const others of [[], [good]]) {
      let s = recordPass(fresh(), [bad, ...others], t);
      for (let i = 1; i <= 12; i++) s = recordPass(s, [skip, ...others], t + i * PASS_INTERVAL_MS);
      expect(restoreShift(snapshot(s), s.updatedAt)?.unresolved.layout).toEqual({ ...bad, at: t });
      expect(restoreShift({ ...snapshot(s), unresolved: {} }, s.updatedAt)).toBeNull();
      const wrongTotals = { ...s.counts, fail: 0, skip: s.counts.skip + 1 };
      expect(restoreShift({ ...snapshot(s), counts: wrongTotals, unresolved: {} }, s.updatedAt)).toBeNull();
      // A later pass for THIS check must remain provable even when it too gets compacted, followed by skips.
      s = recordPass(s, [obs("layout", "pass")], s.updatedAt + PASS_INTERVAL_MS);
      for (let i = 0; i < 9; i++) s = recordPass(s, [skip], s.updatedAt + PASS_INTERVAL_MS);
      expect(s.unresolved).toEqual({}); expect(restoreShift(snapshot(s), s.updatedAt)).toEqual(s);
      expect(restoreShift({ ...snapshot(s), unresolved: { layout: { ...bad, at: t } } }, s.updatedAt)).toBeNull();
    }
  });
  it("rejects compacted evidence whose note count and timings cannot fit the evicted passes", () => {
    let s = recordPass(fresh(), [bad], t);
    for (let i = 1; i <= 10; i++) s = recordPass(s, [good], t + i * PASS_INTERVAL_MS);
    const raw = snapshot(s);
    // Three old passes (0, 5, 10 min) must fit before the oldest retained pass at 15 min.
    const shifted = { ...bad, at: t + 2 * minute };
    expect(restoreShift({ ...raw, byCheck: { ...raw.byCheck, layout: shifted }, unresolved: { layout: shifted } }, s.updatedAt)).toBeNull();
    const hiddenPass = { ...good, at: t };
    // All evicted language observations now claim to be skips. A latest old pass is contradictory.
    const withoutProof = { ...raw, counts: { pass: 8, skip: 2, fail: 1 }, byCheck: { ...raw.byCheck, labels: { ...hiddenPass, id: "labels", detail: "labels.pass" } } };
    expect(restoreShift(withoutProof, s.updatedAt)).toBeNull();
  });
  it("stores only closed check codes, not mutable caller data, DOM strings, paths or extra fields", () => {
    const input = { ...bad, detail: "private transcript /private/path", transcript: "private conversation" };
    const s = recordPass(fresh(), [input], t);
    expect(JSON.stringify(s)).not.toContain("private"); expect(s.history[0]?.observations).toEqual([bad]);
    input.status = "pass";
    expect(s.byCheck.layout).toEqual({ ...bad, at: t });
    const raw = snapshot(s), restored = restoreShift(raw, t)!;
    raw.history[0].observations[0].status = "skip"; raw.unresolved.layout.detail = "forged";
    expect(restored).toEqual(s);
  });
  it("upgrades complete legacy histories only, and never guesses what an evicted legacy run contained", () => {
    const s = stopShift(recordPass(fresh(), [good], t), t + 1);
    const legacy = { ...snapshot(s), version: 1 }; delete legacy.compacted;
    expect(restoreShift(legacy, s.deadline)).toEqual(s);
    const oldCompacted = { ...snapshot(compacted()), version: 1 }; delete oldCompacted.compacted;
    expect(restoreShift(oldCompacted, t)).toBeNull();
  });
  it("validates compacted per-verdict counts, check ids, cadence and metric details before replay", () => {
    const s = compacted(), raw = snapshot(s), orig = raw.compacted.layout;
    const withLayout = (slots: unknown) => ({ ...raw, compacted: { ...raw.compacted, layout: slots } });
    for (const broken of [withLayout({ ...orig, pass: orig.fail }), withLayout({ ...orig, fail: { ...orig.fail, count: 0 } }),
      withLayout({ ...orig, fail: { ...orig.fail, count: raw.compactedPasses + 1 } }),
      withLayout({ ...orig, fail: { ...orig.fail, detail: "unmeasured" } }), withLayout({ ...orig, fail: { ...orig.fail, at: s.updatedAt } }),
      withLayout({ ...orig, skip: { ...orig.skip, at: orig.fail.at } }), { ...raw, compacted: { other: orig } },
    ]) expect(restoreShift(broken, s.updatedAt)).toBeNull();
  });
  it("rejects malformed, oversized or contradictory snapshots without inventing repairs", () => {
    const s = recordPass(fresh(), [good, bad], t + minute), raw = snapshot(s), c = snapshot(compacted());
    for (const broken of [null, [], {}, "null", { ...raw, version: 99 }, { ...raw, status: "paused" },
      { ...raw, objective: "see /private/path" }, { ...raw, messages: [] }, { ...raw, startedAt: NaN },
      { ...raw, deadline: t + 180 * minute + 1 }, { ...raw, updatedAt: t - 1 }, { ...raw, status: "completed" },
      { ...raw, passes: 2 }, { ...raw, passes: Number.MAX_SAFE_INTEGER }, { ...raw, lastPassAt: t },
      { ...raw, history: Array(999).fill(raw.history[0]) }, { ...raw, history: [{ at: t + minute, observations: [bad, bad] }] },
      { ...raw, counts: { pass: 1, fail: 0, skip: 1 } }, { ...raw, byCheck: {} }, { ...raw, unresolved: {} },
      { ...raw, byCheck: { ...raw.byCheck, shell: raw.byCheck.language } },
      { ...raw, history: [{ at: raw.lastPassAt, observations: [{ ...bad, detail: "private" }, good] }] },
      { ...c, compactedPasses: c.compactedPasses + 1 }, { ...c, unresolved: { ...c.unresolved, layout: { ...bad, at: c.updatedAt } } },
    ]) expect(restoreShift(broken, t + 150 * minute)).toBeNull();
  });
});
