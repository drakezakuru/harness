import { describe, expect, it } from "vitest";
import { SequenceTracker } from "../src/main/cycle/normalizer";

const event = (seq: number, fields: Record<string, unknown> = {}) => ({
  v: 1, cycle: "c-ordered", session: "s-ordered", agent: "root", ts: "fixture",
  seq, event_id: `event-${seq}`, event: "step", ...fields,
});

describe("P014 ordered sidecar ingress", () => {
  it("buffers 1,3,3,2 and releases the missing result once in order", () => {
    const tracker = new SequenceTracker();
    const third = event(3, { event: "question", question_id: "current" });
    expect(tracker.push(event(1))).toEqual([event(1)]);
    expect(tracker.push(third)).toEqual([]);
    expect(tracker.push(third)).toEqual([]);
    expect(tracker.currentSeq).toBe(1);
    expect(tracker.hasGap).toBe(true);
    expect(tracker.push(event(2))).toEqual([event(2), third]);
    expect(tracker.currentSeq).toBe(3);
    expect(tracker.hasGap).toBe(false);
    expect(tracker.push(third)).toEqual([]);
  });

  it("anchors only forward to an authoritative snapshot and rejects conflicting pending events", () => {
    const tracker = new SequenceTracker();
    tracker.push(event(1));
    tracker.push(event(3));
    expect(() => tracker.push(event(3, { event_id: "other" }))).toThrow();
    expect(tracker.recover(2)).toEqual([event(3)]);
    expect(() => tracker.recover(1)).toThrow();
    expect(tracker.push(event(4))).toEqual([event(4)]);
  });

  it("rejects reused event IDs at another position and bounds the pending buffer", () => {
    const tracker = new SequenceTracker();
    tracker.push(event(1));
    expect(() => tracker.push(event(3, { event_id: "event-1" }))).toThrow();
    tracker.push(event(3));
    expect(() => tracker.push(event(4, { event_id: "event-3" }))).toThrow();
    for (let seq = 4; seq < 67; seq++) tracker.push(event(seq));
    expect(() => tracker.push(event(67))).toThrow(/buffer/);
  });
});
