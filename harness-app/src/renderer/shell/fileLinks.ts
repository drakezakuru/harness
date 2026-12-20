export interface FileLineRef {
  path: string;
  line?: number;
}

const FILE_LINE_RE = /^([A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,12})(?::(\d{1,6}))?$/;

/** Parse a safe relative file/line reference (rejects traversal, schemes, and absolute paths). */
export function parseFileLineRef(raw: string): FileLineRef | null {
  const trimmed = raw.trim();
  if (!trimmed || trimmed.startsWith("/") || trimmed.includes("..") || trimmed.includes("://")) {
    return null;
  }
  const match = FILE_LINE_RE.exec(trimmed);
  const path = match?.[1];
  if (!path) return null;
  const line = match[2] ? Number(match[2]) : undefined;
  return {
    path,
    ...(line !== undefined && Number.isFinite(line) && line > 0 ? { line } : {}),
  };
}
