import { FILE_HEADERS_ONLY, formatPatch, parsePatch, type StructuredPatch } from "diff";
import { CopyError } from "../i18n";
import type { DiffEntry } from "./types";

// jsdiff recognizes a binary summary from its prefix, but doesn't retain or format the line.
// Check the actual marker in *this file's extended headers* against jsdiff's own quoted names.
function binarySummary(p: StructuredPatch, section: string): string | undefined {
  const names = formatPatch({oldFileName:p.oldFileName, newFileName:p.newFileName, oldHeader:"", newHeader:"", hunks:[]}, FILE_HEADERS_ONLY).split("\n");
  const old = p.isCreate ? "/dev/null" : names[0]!.slice(4);
  const next = p.isDelete ? "/dev/null" : names[1]!.slice(4);
  const expected = `Binary files ${old} and ${next} differ`;
  let found = false;
  for (const line of section.split("\n")) {
    if (/^(?:--- |\+\+\+ |@@ |Index: |diff -r |GIT binary patch\r?$)/.test(line)) break;
    if (line.startsWith("Binary files ")) {
      if (found || line !== expected) return undefined;
      found = true;
    }
  }
  return found ? expected : undefined;
}

// jsdiff accepts mode prefixes and discards index lines. Require the actual three-line
// record for the same regular file; neither a blob ID nor the lack of hunks is a size.
function hunklessFile(p: StructuredPatch, headers: string): DiffEntry | undefined {
  const old = p.oldFileName;
  if (!old?.startsWith("a/") || old.length === 2 || p.newFileName !== "b/" + old.slice(2)
    || !!p.isCreate === !!p.isDelete || p.isRename || p.isCopy) return;
  const mode = p.isCreate ? p.newMode : p.oldMode;
  if (mode !== "100644" && mode !== "100755") return;
  const prefix = formatPatch(p, FILE_HEADERS_ONLY);
  if (!headers.startsWith(prefix)) return;
  const index = /^index ([0-9a-f]{7,64})\.\.([0-9a-f]{7,64})\n*$/.exec(headers.slice(prefix.length));
  if (!index) return;
  const [, before, after] = index;
  if (before!.length !== after!.length || /^0+$/.test(before!) !== !!p.isCreate || /^0+$/.test(after!) !== !!p.isDelete) return;
  return {path:old.slice(2), status:p.isCreate ? "added" : "deleted", unified_diff:`${prefix}index ${before}..${after}\n`};
}

/** Display projection only. The file-size limit precedes both parsing and per-section inspection. */
export function importedRows(text: string): {rows: DiffEntry[]; skipped: number} {
  if (new Blob([text]).size > 2 * 1024 * 1024) throw new CopyError("The file exceeds 2 MiB.", "Файл превышает 2 МиБ.");
  const rows: DiffEntry[] = [];
  let skipped = 0, gitSkipped = false;
  try {
    // Only a whole-document conversion supplies a transport CR on *every* LF.
    // In a native LF patch a CR before a hunk line's LF belongs to the source.
    if (text.includes("\r\n") && !/(?:^|[^\r])\n/.test(text)) text = text.replaceAll("\r\n", "\n");
    const patches = parsePatch(text);
    // jsdiff splits physical lines on LF. Use the same boundaries (not JS's broader /^/m).
    const payloadMarker = /(?:^|\n)GIT binary patch(?:\r?\n|$)/;
    const hasPayload = payloadMarker.test(text);
    const sections = hasPayload || patches.some(p => p.isBinary || p.isCreate || p.isDelete)
      ? Array.from(text.matchAll(/(^|\n)diff --git /g), m => m.index! + m[1]!.length) : [];
    let git = -1;
    for (const p of patches) {
      if (p.isGit) git++;
      let section = p.isGit && sections[git] !== undefined ? text.slice(sections[git], sections[git + 1]) : "";
      // jsdiff also starts a new file at an Index or Mercurial header in a mixed patch.
      const nextNonGit = section.search(/\n(?:Index:[^\S\n]|diff(?: -r \w+)+[^\S\n])/);
      if (nextNonGit >= 0) section = section.slice(0, nextNonGit);
      const old = p.oldFileName, next = p.newFileName;
      const moved = p.isGit && (p.isRename || p.isCopy);
      const modeOnly = p.isGit && !p.isCreate && !p.isDelete && p.oldMode && p.newMode && p.oldMode !== p.newMode
        && /^[0-7]{6}$/.test(p.oldMode) && /^[0-7]{6}$/.test(p.newMode);
      const binary = p.isBinary && old && next && !p.hunks.length && section ? binarySummary(p, section) : undefined;
      const payload = hasPayload ? section.search(payloadMarker) : -1;
      if (p.isGit && (p.isCreate || p.isDelete) && !p.hunks.length && !p.isBinary) {
        const file = hunklessFile(p, payload < 0 ? section : section.slice(0, payload));
        if (file) {
          rows.push(file);
          if (payload >= 0) skipped++;
          continue;
        }
      }
      if (!old || !next || (!p.hunks.length && !moved && !modeOnly && !binary)) {
        skipped++; if (p.isGit) gitSkipped = true;
        continue;
      }
      // An independently recognized rename/mode or text hunk remains visible even if binary content is unavailable.
      if (payload >= 0 || (p.isBinary && !binary)) skipped++;
      const deleted = next === "/dev/null";
      const path = (deleted ? old : next).replace(/^[ab]\//, "");
      const status = moved ? (p.isRename ? "renamed" : "copied") : !p.hunks.length ? "metadata"
        : deleted ? "deleted" : old === "/dev/null" ? "added" : "modified";
      rows.push({path, status, ...(moved ? {previousPath:old.replace(/^a\//, "")} : {}),
        unified_diff:formatPatch(p, FILE_HEADERS_ONLY) + (binary ? binary + "\n" : "")});
    }
  } catch {
    throw new CopyError("Invalid patch. Check the file headers and hunk line counts.", "Некорректный патч. Проверьте заголовки файлов и число строк в блоках изменений.");
  }
  if (!rows.length) {
    if (gitSkipped) throw new CopyError("This Git patch contains no supported changes to display.", "В этом Git-патче нет поддерживаемых изменений для просмотра.");
    throw new CopyError("The file contains no unified diff changes.", "В файле нет изменений в формате unified diff.");
  }
  return {rows, skipped};
}
