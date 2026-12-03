import { lstatSync, readdirSync, realpathSync, type Stats } from "node:fs";
import { basename, dirname, isAbsolute, join } from "node:path";

const LEGACY_ELECTRON_NAMES = ["Harness Desktop", "harness-desktop"] as const;
const DATA_ENTRIES = [["shell.json", "file"], ["owner.json", "file"], ["sessions", "directory"], ["bin", "directory"]] as const;
type EntryType = (typeof DATA_ENTRIES)[number][1];

function metadata(path: string): Stats | undefined {
  try {
    return lstatSync(path);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
  }
}

function unsafeData(): never {
  throw new Error("Desktop data contains an unsafe path or permissions");
}

function checkEntry(entry: Stats, uid: number, type: EntryType): void {
  const validType = type === "file" ? entry.isFile() && entry.nlink === 1 : entry.isDirectory();
  const required = type === "file" ? 0o400 : 0o700;
  if (!validType || entry.uid !== uid || (entry.mode & 0o022) || (entry.mode & required) !== required) unsafeData();
}

function checkedParent(parent: string, uid: number): string {
  // Resolve platform aliases (e.g. /var on macOS), not a desktop profile or its contents.
  const missing: string[] = [];
  while (!metadata(parent)) {
    missing.unshift(basename(parent));
    parent = dirname(parent);
  }
  const base = realpathSync(parent);
  for (let path = base; ; path = dirname(path)) {
    const entry = lstatSync(path);
    // /tmp may contain an already-owned config base, but don't create one in a shared directory.
    const stickyAncestor = path !== base && entry.uid === 0 && (entry.mode & 0o1000) !== 0;
    if (!entry.isDirectory() || (entry.uid !== uid && entry.uid !== 0) || ((entry.mode & 0o022) && !stickyAncestor)) unsafeData();
    if (dirname(path) === path) break;
  }
  return join(base, ...missing);
}

function hasDesktopState(path: string, uid: number): boolean {
  const root = metadata(path);
  if (!root) return false;
  checkEntry(root, uid, "directory");
  let found = false;
  for (const [name, type] of DATA_ENTRIES) {
    const child = join(path, name);
    const entry = metadata(child);
    if (!entry) continue;
    checkEntry(entry, uid, type);
    found = true;
    if (name === "bin") {
      const executable = metadata(join(child, "harness"));
      if (executable) checkEntry(executable, uid, "file");
    } else if (name === "sessions") {
      const dirs = [child];
      while (dirs.length) {
        const dir = dirs.pop()!;
        for (const leaf of readdirSync(dir)) {
          const subpath = join(dir, leaf);
          const subentry = lstatSync(subpath);
          checkEntry(subentry, uid, subentry.isDirectory() ? "directory" : "file");
          if (subentry.isDirectory()) dirs.push(subpath);
        }
      }
    }
  }
  return found;
}

/** Use the legacy app data in place, not the Chromium profile. Keeping session paths intact
 * avoids split history, stale absolute checkpoint references and copying executable/key data. */
export function resolveDesktopDataDir(userData: string, useLegacySibling = true): string {
  if (!isAbsolute(userData)) unsafeData();
  const uid = process.geteuid?.();
  // The release targets POSIX. Do not auto-adopt another directory when ownership cannot be checked.
  if (uid === undefined) return userData;
  const parent = checkedParent(dirname(userData), uid);
  const current = join(parent, basename(userData));
  if (hasDesktopState(current, uid) || !useLegacySibling) return current;
  for (const name of LEGACY_ELECTRON_NAMES) {
    const legacy = join(parent, name);
    if (legacy !== current && hasDesktopState(legacy, uid)) return legacy;
  }
  return current;
}

/** A configured Sqwidix setting wins; an empty value behaves as unset. */
export function desktopEnv(setting: "CLI" | "DEV_URL" | "OWNER_API_BASE"): string | undefined {
  return process.env[`SQWIDIX_${setting}`] || process.env[`HARNESS_${setting}`] || undefined;
}
