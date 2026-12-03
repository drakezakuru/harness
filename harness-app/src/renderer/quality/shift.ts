// Pure state for one explicitly started, local Studio review. No timer or persistence lives here.
export const PASS_INTERVAL_MS = 5 * 60_000;
export const MAX_OBJECTIVE_LENGTH = 120;
const MAX_MINUTES = 180, HISTORY_LIMIT = 8;
const checks = ["language", "labels", "layout"] as const;
export type CheckId = typeof checks[number];
const results = ["pass", "fail", "skip"] as const;
type Result = typeof results[number];
export type Observation = Readonly<{ id: CheckId; status: Result; detail: string }>;
type Evidence = Observation & { readonly at: number };
type EvidenceMap = Partial<Record<CheckId, Evidence>>;
type Counts = Record<Result, number>;
// At most nine slots. The last pass and last fail for a check prove whether it is still open, even after later skips.
type Bucket = Readonly<{ count: number; at: number; detail: string }>;
type Slots = Partial<Record<Result, Bucket>>;
type Prefix = Partial<Record<CheckId, Readonly<Slots>>>;
type Pass = Readonly<{ at: number; observations: readonly Observation[] }>;
export type QualityShift = Readonly<{
  version: 2; status: "active" | "stopped" | "completed"; objective: string;
  startedAt: number; deadline: number; updatedAt: number; lastPassAt: number | null;
  passes: number; compactedPasses: number; compacted: Readonly<Prefix>; history: readonly Pass[];
  counts: Readonly<Counts>; byCheck: Readonly<EvidenceMap>; unresolved: Readonly<EvidenceMap>;
}>;

const uint = (v: unknown): v is number => typeof v === "number" && Number.isSafeInteger(v) && v >= 0;
const timestamp = (v: unknown): v is number => uint(v) && v <= 8_640_000_000_000_000; // Maximum representable Date.
const duration = (v: number) => Number.isInteger(v) && v > 0 && v <= MAX_MINUTES;
// A purpose is a short display label, not a file reference, command, URL or pasted transcript.
export function isValidShiftObjective(s: unknown): s is string {
  return typeof s === "string" && s.length <= MAX_OBJECTIVE_LENGTH && s.trim().length > 0 &&
    /^[\p{L}\p{M}\p{N} ,.!?;:'"«»“”‘’()–—-]*$/u.test(s) &&
    !/(?:[\p{L}\p{N}]\.[\p{L}\p{N}]|(?:^|\s)(?:user|assistant|system|пользователь|ассистент)\s*:)/iu.test(s);
}
const en = /^work[ \t]+(?:for[ \t]+)?([1-9]\d{0,2})(?:[ \t]*(hours?|hrs?|h|minutes?|mins?|m))?(?:[ \t]*:[ \t]*(.+))?$/iu;
const ru = /^работай[ \t]+(?:на[ \t]+)?([1-9]\d{0,2})(?:[ \t]*(часа|часов|час|ч|минуты|минуту|минута|минут|мин))?(?:[ \t]*:[ \t]*(.+))?$/iu;
export function parseShiftCommand(text: string): { minutes: number; objective: string } | null {
  if (text.length > MAX_OBJECTIVE_LENGTH + 64 || /[\r\n\u2028\u2029]/u.test(text)) return null;
  const match = en.exec(text.trim()) ?? ru.exec(text.trim());
  if (!match) return null;
  const minutes = Number(match[1]) * (/^[hч]/iu.test(match[2] ?? "") ? 60 : 1);
  const objective = (match[3] ?? "").trim();
  return duration(minutes) && (!objective || isValidShiftObjective(objective)) ? { minutes, objective } : null;
}

function zero(): Counts { return { pass: 0, fail: 0, skip: 0 }; }
export function startShift(objective: string, minutes: number, now: number): QualityShift {
  const deadline = now + minutes * 60_000;
  if (!isValidShiftObjective(objective) || !duration(minutes) || !timestamp(now) || !timestamp(deadline)) throw new RangeError("Invalid quality shift");
  return { version: 2, status: "active", objective: objective.trim(), startedAt: now, deadline, updatedAt: now,
    lastPassAt: null, passes: 0, compactedPasses: 0, compacted: {}, history: [], counts: zero(), byCheck: {}, unresolved: {} };
}

/** Supply effective epoch milliseconds. Callers can combine wall time and monotonic elapsed time within one session. */
export function reconcileShift(shift: QualityShift, now: number): QualityShift {
  if (!timestamp(now)) throw new RangeError("Invalid review time");
  if (shift.status !== "active" || now <= shift.updatedAt) return shift;
  return now >= shift.deadline ? { ...shift, updatedAt: shift.deadline, status: "completed" } : { ...shift, updatedAt: now };
}
export function stopShift(shift: QualityShift, now: number): QualityShift {
  const current = reconcileShift(shift, now);
  return current.status === "active" ? { ...current, status: "stopped" } : current;
}

const object = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
function shape(v: unknown, ...keys: string[]): v is Record<string, unknown> {
  return object(v) && Object.keys(v).length === keys.length && keys.every(k => Object.hasOwn(v, k));
}
const check = (id: unknown): id is CheckId => id === "language" || id === "labels" || id === "layout";
const result = (s: unknown): s is Result => s === "pass" || s === "fail" || s === "skip";
// `undefined`: not a retained detail (use the anonymous code). `null`: recognized but impossible evidence.
function measuredVerdict(id: CheckId, detail: string): Result | null | undefined {
  if (detail.length > 32) return undefined;
  if (detail === "studio-unavailable") return "skip";
  if (detail === "modal-active") return id === "labels" ? "skip" : null;
  if (id === "language") {
    if (detail === "en" || detail === "ru") return "pass";
    if (detail === "missing" || detail === "unsupported") return "fail";
  }
  if (id === "labels") {
    if (detail === "no-buttons") return "skip";
    const m = /^named:(\d{1,6})\/(\d{1,6})(:limited)?$/u.exec(detail);
    if (m) {
      const named = Number(m[1]), seen = Number(m[2]);
      if (named > seen || seen > 128 || (!seen && !m[3])) return null;
      return named < seen ? "fail" : m[3] ? "skip" : "pass";
    }
  }
  if (id === "layout") {
    if (detail === "unmeasured") return "skip";
    const m = /^width:(\d{1,10})\/(\d{1,10})$/u.exec(detail);
    if (m) {
      const width = Number(m[1]), viewport = Number(m[2]);
      if (!width || !viewport || Math.max(width, viewport) > 0x7fffffff) return null;
      return width > viewport ? "fail" : "pass";
    }
  }
  return results.find(status => detail === `${id}.${status}`);
}
function observation(v: unknown): Observation | null {
  if (!object(v) || !check(v.id) || !result(v.status) || typeof v.detail !== "string") return null;
  const { id, status, detail } = v, expected = measuredVerdict(id, detail);
  if (expected !== undefined && expected !== status) return null;
  return { id, status, detail: expected === undefined ? `${id}.${status}` : detail };
}
function observations(raw: unknown, strict = false): Observation[] | null {
  if (!Array.isArray(raw) || raw.length < 1 || raw.length > checks.length) return null;
  const items: Observation[] = [];
  for (const v of raw) {
    const item = observation(v);
    if (!item || items.some(o => o.id === item.id) || (strict && (!shape(v, "id", "status", "detail") || v.detail !== item.detail))) return null;
    items.push(item);
  }
  return items;
}
// Skip updates the latest observation but cannot resolve a previous failure. Only a real pass can.
function tally(pass: Pass, counts: Counts, latest: EvidenceMap, open: EvidenceMap) {
  for (const item of pass.observations) {
    counts[item.status]++;
    const entry = { ...item, at: pass.at };
    latest[item.id] = entry;
    if (item.status === "fail") open[item.id] = entry;
    else if (item.status === "pass") delete open[item.id];
  }
}
export function recordPass(shift: QualityShift, input: readonly Observation[], now: number): QualityShift {
  const s = reconcileShift(shift, now);
  if (s.status !== "active" || now < s.updatedAt || (s.lastPassAt !== null && now - s.lastPassAt < PASS_INTERVAL_MS)) return s;
  const items = observations(input);
  if (!items) return s;
  const pass = { at: now, observations: items }, counts = { ...s.counts }, byCheck = { ...s.byCheck }, unresolved = { ...s.unresolved };
  tally(pass, counts, byCheck, unresolved);
  const history = [...s.history, pass], passes = s.passes + 1;
  const evicted = history.length > HISTORY_LIMIT ? history.shift() : undefined;
  const compacted = evicted ? compact(s.compacted, evicted) : s.compacted;
  return { ...s, history, counts, byCheck, unresolved, lastPassAt: now, passes, compacted, compactedPasses: passes - history.length };
}
function compact(prefix: Readonly<Prefix>, evicted: Pass): Prefix {
  const next = { ...prefix };
  for (const { id, status, detail } of evicted.observations) {
    const slots = prefix[id], count = (slots?.[status]?.count ?? 0) + 1;
    next[id] = { ...slots, [status]: { count, at: evicted.at, detail } };
  }
  return next;
}

function evidenceMap(v: unknown): EvidenceMap | null {
  if (!object(v)) return null;
  const map: EvidenceMap = {};
  for (const [id, raw] of Object.entries(v)) {
    if (!check(id) || !shape(raw, "id", "status", "detail", "at") || !uint(raw.at)) return null;
    const item = observation(raw);
    if (!item || item.id !== id || item.detail !== raw.detail) return null;
    map[id] = { ...item, at: raw.at };
  }
  return map;
}
const same = (a?: Evidence, b?: Evidence) => a?.at === b?.at && a?.status === b?.status && a?.detail === b?.detail;

/** Decode the bounded prefix separately: a counter has its own check, verdict and latest real witness. */
function readPrefix(raw: unknown, passes: number, start: number, boundary: number): Prefix | null {
  if (!object(raw)) return null;
  const prefix: Prefix = {}, times = new Set<number>();
  let total = 0;
  for (const [id, entries] of Object.entries(raw)) {
    if (!check(id) || !object(entries) || Object.keys(entries).length === 0) return null;
    const slots: Slots = {}, deadlines: Bucket[] = [];
    for (const [status, b] of Object.entries(entries)) {
      if (!result(status) || !shape(b, "count", "at", "detail") || !uint(b.count) || b.count < 1 || b.count > passes ||
        !timestamp(b.at) || b.at < start || boundary - b.at < PASS_INTERVAL_MS || typeof b.detail !== "string" || measuredVerdict(id, b.detail) !== status) return null;
      slots[status] = { count: b.count, at: b.at, detail: b.detail };
      deadlines.push(slots[status]); times.add(b.at); total += b.count;
    }
    // One check contributes at most one observation per pass. All earlier verdict counts must fit by their last sighting.
    let seen = 0, previous = -1;
    for (const b of deadlines.sort((a, b) => a.at - b.at)) {
      seen += b.count;
      if (b.at === previous || seen > passes || seen > 1 + Math.floor((b.at - start) / PASS_INTERVAL_MS)) return null;
      previous = b.at;
    }
    prefix[id] = slots;
  }
  if (total < passes || times.size > passes) return null;
  // Every evicted pass was nonempty, so the latest prefix witness must belong to the LAST evicted pass.
  let previous = start - PASS_INTERVAL_MS, capacity = 0;
  for (const at of [...times].sort((a, b) => a - b)) {
    if (at - previous < PASS_INTERVAL_MS) return null;
    capacity += Math.floor((at - previous) / PASS_INTERVAL_MS); previous = at;
  }
  return passes <= capacity ? prefix : null;
}

function consistent(s: QualityShift): boolean {
  const counts = zero(), latest: EvidenceMap = {}, open: EvidenceMap = {};
  for (const id of checks) {
    const slots = s.compacted[id];
    if (!slots) continue;
    for (const status of results) {
      const b = slots[status];
      if (!b) continue;
      counts[status] += b.count;
      const evidence = { id, status, at: b.at, detail: b.detail };
      if (!latest[id] || latest[id].at < b.at) latest[id] = evidence;
      if (status === "fail" && (!slots.pass || slots.pass.at < b.at)) open[id] = evidence;
    }
  }
  for (const pass of s.history) tally(pass, counts, latest, open);
  return results.every(status => counts[status] === s.counts[status]) &&
    checks.every(id => same(latest[id], s.byCheck[id]) && same(open[id], s.unresolved[id]));
}

/** Decode a versioned JSON snapshot by value. Extra fields, inconsistent clocks and invented evidence fail closed. */
export function restoreShift(raw: unknown, now: number): QualityShift | null {
  if (!timestamp(now) || !object(raw)) return null;
  const keys = ["version", "status", "objective", "startedAt", "deadline", "updatedAt", "lastPassAt",
    "passes", "compactedPasses", "history", "counts", "byCheck", "unresolved"];
  // V1 has no verifiable prefix; only upgrade when all original observations are present.
  if (raw.version === 1 ? (raw.compactedPasses !== 0 || !shape(raw, ...keys)) : (raw.version !== 2 || !shape(raw, ...keys, "compacted"))) return null;
  const { status, objective, startedAt, deadline, updatedAt, lastPassAt, passes, compactedPasses, counts } = raw;
  if ((status !== "active" && status !== "stopped" && status !== "completed") ||
    !isValidShiftObjective(objective) || objective !== objective.trim() || !timestamp(startedAt) || !timestamp(deadline) ||
    !duration((deadline - startedAt) / 60_000) || !uint(updatedAt) || updatedAt < startedAt || updatedAt > deadline ||
    (status === "completed") !== (updatedAt === deadline) || !uint(passes) ||
    passes > Math.ceil((deadline - startedAt) / PASS_INTERVAL_MS) || !Array.isArray(raw.history) ||
    raw.history.length !== Math.min(passes, HISTORY_LIMIT) || compactedPasses !== passes - raw.history.length ||
    !shape(counts, "pass", "fail", "skip") || !uint(counts.pass) || !uint(counts.fail) || !uint(counts.skip) ||
    counts.pass + counts.fail + counts.skip > passes * checks.length) return null;

  const history: Pass[] = [];
  let earliest = startedAt + compactedPasses * PASS_INTERVAL_MS;
  for (const pass of raw.history) {
    if (!shape(pass, "at", "observations") || !uint(pass.at) || pass.at < earliest || pass.at > updatedAt || pass.at >= deadline) return null;
    const items = observations(pass.observations, true);
    if (!items) return null;
    history.push({ at: pass.at, observations: items }); earliest = pass.at + PASS_INTERVAL_MS;
  }
  const last = history.at(-1)?.at ?? null, byCheck = evidenceMap(raw.byCheck), unresolved = evidenceMap(raw.unresolved);
  const compacted = readPrefix(raw.version === 1 ? {} : raw.compacted, compactedPasses, startedAt, history[0]?.at ?? startedAt);
  if (lastPassAt !== last || !byCheck || !unresolved || !compacted) return null;
  const s: QualityShift = { version: 2, status, objective, startedAt, deadline, updatedAt, lastPassAt: last, passes, compactedPasses,
    compacted, history, counts: { pass: counts.pass, fail: counts.fail, skip: counts.skip }, byCheck, unresolved };
  return consistent(s) ? reconcileShift(s, now) : null;
}
