// @vitest-environment jsdom
import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DesktopClient } from "../../src/renderer/api/client";
import { textFor, type Copy } from "../../src/renderer/i18n";
import { useReview } from "../../src/renderer/studio/review";

// Representative git diff -M/-C output over ordinary local files; no git process or filesystem is needed.
const rename = "diff --git a/before.txt b/after.txt\nsimilarity index 100%\nrename from before.txt\nrename to after.txt\n";
const copy = "diff --git a/guide.txt b/guide copy.txt\nsimilarity index 100%\ncopy from guide.txt\ncopy to guide copy.txt\n";
const mode = "diff --git a/mode.sh b/mode.sh\nold mode 100644\nnew mode 100755\n";
const renameEdit = String.raw`diff --git a/guide notes.txt "b/caf\303\251 \"notes\".txt"
similarity index 90%
rename from guide notes.txt
rename to "caf\303\251 \"notes\".txt"
index 2e42adc..3d9bca7 100644
--- a/guide notes.txt
+++ "b/caf\303\251 \"notes\".txt"
@@ -9,4 +9,4 @@ A local guide.
 A local guide.
 A local guide.
 A local guide.
-A local guide.
+A revised phrase.
`;
const text = "diff --git a/guide.txt b/guide.txt\n--- a/guide.txt\n+++ b/guide.txt\n@@ -1 +1 @@\n-Old\n+New\n";
const simpleBinary = "diff --git a/icon.bin b/icon.bin\nindex 73ffeec..3dc38c6 100644\nBinary files a/icon.bin and b/icon.bin differ\n";
const created = "diff --git a/empty.txt b/empty.txt\nnew file mode 100644\nindex 0000000..e69de29\n";
const removed = "diff --git a/gone.txt b/gone.txt\ndeleted file mode 100644\nindex e69de29..0000000\n";
const unavailable = ["diff --git a/data.bin b/data.bin", "index 73ffeec75c69c87691babd76dc8bddb70e7eacb8..3dc38c6910851d11148da2f264e13af5be9130c3 100644",
  "GIT binary patch", "literal 11", "ScmZR`$xlwqQAkb6ECB!&7X#7&", "", "literal 11", "ScmZR`$xlwqQOL_LNd*8EV*}y<", "", ""].join("\n");
function setup() {
  const rpc = vi.fn(), ask = vi.fn(), notify = vi.fn<(message: Copy) => void>();
  const client = new DesktopClient({rpc, onEvent: vi.fn()});
  const {result} = renderHook(() => useReview(client, "local-test", () => {}, ask, () => {}, notify));
  return {result, rpc, ask, open: (patch: string) => act(() => result.current.importPatch(patch, "local.patch")),
    notice: (language: "en" | "ru" = "en") => textFor(notify.mock.lastCall![0], language)};
}
afterEach(cleanup);

it("preserves metadata-only renames, copies and mode changes in order, without inventing source lines", () => {
  const h = setup(); h.open(rename + copy + mode + text);
  expect(h.result.current.diffs.map(({path, previousPath, status}) => [path, previousPath, status])).toEqual([
    ["after.txt", "before.txt", "renamed"], ["guide copy.txt", "guide.txt", "copied"], ["mode.sh", undefined, "metadata"], ["guide.txt", undefined, "modified"],
  ]);
  const [r,c,m] = h.result.current.diffs;
  expect(r!.unified_diff).toContain("rename from before.txt\nrename to after.txt");
  expect(c!.unified_diff).toContain("copy from guide.txt\ncopy to guide copy.txt");
  expect(m!.unified_diff).toContain("old mode 100644\nnew mode 100755");
  expect([r,c,m].every(row => !row!.unified_diff?.includes("@@"))).toBe(true);
  expect(h.notice()).toBe("Opened local.patch · read-only");
  expect(h.result.current.diffOrigin).toBe("patch");
  act(() => {h.result.current.requestApply(h.result.current.diffs.map(row => row.path)); h.result.current.requestRollback();});
  expect(h.ask).not.toHaveBeenCalled(); expect(h.rpc).not.toHaveBeenCalled();
});

it.each([["rename", "renamed"], ["copy", "copied"]])("keeps Git %s paths (space, Unicode octal and escaped quote) and all changed lines", (header, status) => {
  const h = setup(); h.open(renameEdit.replace(/rename (from|to)/g, `${header} $1`));
  expect(h.result.current.diffs).toHaveLength(1);
  expect(h.result.current.diffs[0]).toMatchObject({path:'café "notes".txt', previousPath:"guide notes.txt", status});
  expect(h.result.current.diffs[0]!.unified_diff).toContain("@@ -9,4 +9,4 @@\n A local guide.\n A local guide.\n A local guide.\n-A local guide.\n+A revised phrase.\n");
});

it("accepts an exact per-file binary summary for plain, quoted, created and deleted files, not binary content", () => {
  const quoted = String.raw`diff --git "a/caf\303\251 logo.bin" "b/caf\303\251 logo.bin"
index 73ffeec..3dc38c6 100644
Binary files "a/caf\303\251 logo.bin" and "b/caf\303\251 logo.bin" differ
`;
  const added = "diff --git a/added.bin b/added.bin\nnew file mode 100644\nindex 0000000..f9e371f\nBinary files /dev/null and b/added.bin differ\n";
  const deleted = "diff --git a/plain.bin b/plain.bin\ndeleted file mode 100644\nindex 45127e0..0000000\nBinary files a/plain.bin and /dev/null differ\n";
  const h=setup(); h.open(simpleBinary + quoted + added + deleted);
  expect(h.result.current.diffs.map(row => [row.path,row.status])).toEqual([["icon.bin","metadata"],["café logo.bin","metadata"],["added.bin","metadata"],["plain.bin","metadata"]]);
  for (const row of h.result.current.diffs) { expect(row.unified_diff).toMatch(/^Binary files .+ differ$/m); expect(row.unified_diff).not.toContain("@@"); }
  expect(h.notice()).toBe("Opened local.patch · read-only");
});

it("opens Git’s three-line create/delete records without hunks or write access", () => {
  const h = setup(); h.open(created);
  expect(h.result.current.diffs).toMatchObject([{path:"empty.txt", status:"added"}]);
  expect(h.notice()).toBe("Opened local.patch · read-only");
  h.open(text + removed + created);
  expect(h.result.current.diffs.map(row => [row.path, row.status])).toEqual([
    ["guide.txt", "modified"], ["gone.txt", "deleted"], ["empty.txt", "added"],
  ]);
  for (const row of h.result.current.diffs.slice(1)) {
    expect(row.unified_diff).toContain("file mode 100644"); expect(row.unified_diff).not.toContain("@@");
  }
  expect(h.notice()).toBe("Opened local.patch · read-only");
  act(() => { h.result.current.requestApply(["empty.txt", "gone.txt"]); h.result.current.requestRollback(); });
  expect(h.ask).not.toHaveBeenCalled(); expect(h.rpc).not.toHaveBeenCalled();
});

it("keeps the following Index diff separate from a hunkless Git record", () => {
  const h = setup(); h.open(created + "Index: guide.txt\n" + text.slice(text.indexOf("--- ")));
  expect(h.result.current.diffs.map(row => [row.path, row.status])).toEqual([["empty.txt", "added"], ["guide.txt", "modified"]]);
  expect(h.notice()).toBe("Opened local.patch · read-only");
});

it("keeps independently supported create/delete metadata but reports a Git binary body as partial", () => {
  const h = setup();
  const body = unavailable.slice(unavailable.indexOf("GIT binary patch"));
  h.open(created.replace("e69de29", "3dc38c6") + body + removed + body);
  expect(h.result.current.diffs.map(row => [row.path, row.status])).toEqual([["empty.txt", "added"], ["gone.txt", "deleted"]]);
  for (const row of h.result.current.diffs) expect(row.unified_diff).not.toMatch(/GIT binary patch|literal|ScmZR|@@|0 bytes/);
  expect(h.notice()).toMatch(/partial preview; unsupported sections: 2/);
});

it("does not promote incomplete, contradictory or misleading hunkless file metadata", () => {
  const bad = [
    created.split("index ")[0]!, created.replace("100644", "100644junk"), removed.replace("100644", "100888"),
    created.replace("0000000..e69de29", "e69de29..0000000"), removed.replace("e69de29", "0000000"),
    created.replace("e69de29", "not-a-hash"), created.replace("e69de29", "e69de29 junk"),
    created.replace("index ", "deleted file mode 100755\nindex "), created + "index 0000000..fffffff\n",
    created.replace("b/empty.txt", "b/other.txt"), created + "Binary files /dev/null and b/other.bin differ\n",
    created + "unrecognized body\n", created.replace("0000000", "00000000"),
  ];
  const h = setup(); h.open(bad.join("") + text);
  expect(h.result.current.diffs.map(row => row.path)).toEqual(["guide.txt"]);
  expect(h.notice()).toContain(`partial preview; unsupported sections: ${bad.length}`);
});

it("counts a mixed-transport binary body as unsupported without stripping CR from adjacent LF hunks", () => {
  const h = setup();
  h.open((rename + unavailable.slice(unavailable.indexOf("index "))).replaceAll("\n", "\r\n") + text.replace("+New\n", "+New\r\n"));
  expect(h.result.current.diffs.map(row => row.path)).toEqual(["after.txt", "guide.txt"]);
  expect(h.result.current.diffs[0]!.unified_diff).not.toContain("literal");
  expect(h.result.current.diffs[1]!.unified_diff).toContain("-Old\n+New\r\n");
  expect(h.notice()).toMatch(/partial preview; unsupported sections: 1/);
});

it("accepts a whole CRLF export, validates summaries per file and removes exactly one transport CR", () => {
  const h = setup();
  const wrong = simpleBinary.replace("b/icon.bin differ", "b/another.bin differ");
  const sourceCR = text.replace("-Old\n", "-Old\r\n");
  h.open((wrong + simpleBinary + created + unavailable + sourceCR).replaceAll("\n", "\r\n"));
  expect(h.result.current.diffs.map(row => [row.path, row.status])).toEqual([
    ["icon.bin", "metadata"], ["empty.txt", "added"], ["guide.txt", "modified"],
  ]);
  expect(h.result.current.diffs[0]!.unified_diff).toContain("Binary files a/icon.bin and b/icon.bin differ\n");
  expect(h.result.current.diffs[2]!.unified_diff).toContain("\n-Old\r\n+New\n");
  expect(h.notice()).toMatch(/partial preview; unsupported sections: 2/);
});

it("keeps source CRs in a patch with LF headers rather than treating it as a CRLF export", () => {
  const h = setup(); h.open(text.replace("-Old\n+New\n", "-Old\r\n+New\r\n") + simpleBinary);
  expect(h.result.current.diffs[0]!.unified_diff).toContain("\n-Old\r\n+New\r\n");
  expect(h.notice()).toBe("Opened local.patch · read-only");
});

it("does not borrow another file’s binary marker, interpret hunk content as metadata, or silently omit Git binary payloads", () => {
  const misleading = "diff --git a/a.bin b/a.bin\nBinary files a/icon.bin and b/icon.bin differ\n";
  const h = setup(); h.open(misleading + simpleBinary + unavailable + text.replace("+New", "+Binary files a/a.bin and b/a.bin differ"));
  expect(h.result.current.diffs.map(row => row.path)).toEqual(["icon.bin", "guide.txt"]);
  expect(h.notice()).toMatch(/read-only.*unsupported sections: 2/i); expect(h.notice("ru")).toMatch(/только чтение.*разделов: 2/i);
  h.open(unavailable); expect(h.notice()).toMatch(/no supported changes/i);
  expect(h.result.current.diffs.map(row => row.path)).toEqual(["icon.bin", "guide.txt"]);
});

it("shows recognized rename metadata without suggesting that its unsupported binary payload was displayed", () => {
  const h = setup();
  h.open(rename + unavailable.slice(unavailable.indexOf("index ")) + text);
  expect(h.result.current.diffs.map(row => [row.path,row.status])).toEqual([["after.txt","renamed"],["guide.txt","modified"]]);
  expect(h.result.current.diffs[0]!.unified_diff).not.toContain("literal");
  expect(h.notice()).toMatch(/partial preview; unsupported sections: 1/);
});

it("does not promote prose, a header alone or a half-specified mode change to a metadata row", () => {
  const h = setup(); h.open("Binary files a/icon.bin and b/icon.bin differ\nrename from report.md\nrename to guide.md\n");
  expect(h.result.current.diffs).toEqual([]); expect(h.notice()).toBe("The file contains no unified diff changes.");
  h.open("diff --git a/mode.sh b/mode.sh\nold mode 100644\n" + "diff --git a/a b/a\n" + text);
  expect(h.result.current.diffs.map(row => row.path)).toEqual(["guide.txt"]);
  expect(h.notice()).toMatch(/unsupported sections/i);
});
