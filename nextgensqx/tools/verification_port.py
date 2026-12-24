"""Bounded Phase 0 filesystem/Git observation; no execution authority.

The command line supplies separate trusted candidate and original-source roots.
Record strings never select commands or repositories and never prove an identity.
"""
from __future__ import annotations

import hashlib
import os
import selectors
import stat
import subprocess
import time
from pathlib import Path, PurePosixPath


class VerificationError(Exception):
    """A bounded observation failed or contradicted its declared evidence."""


MAX_EVIDENCE_BYTES = 1024 * 1024
MAX_DIFF_BYTES = 32 * 1024 * 1024
MAX_SOURCE_BYTES = 4 * 1024 * 1024
MAX_GIT_METADATA_BYTES = 32 * 1024 * 1024
ZERO_SHA = "0" * 40


def relative_path(value: str, label: str = "path") -> str:
    path = PurePosixPath(value)
    if (not isinstance(value, str) or not value or path.is_absolute()
            or ".." in path.parts or value.endswith("/") or str(path) != value
            or "\x00" in value):
        raise VerificationError(f"{label}: unsafe relative path {value!r}")
    return value


def exact_sha(value: str, label: str) -> str:
    if not isinstance(value, str) or len(value) != 40 or any(c not in "0123456789abcdef" for c in value):
        raise VerificationError(f"{label}: expected an exact lowercase Git commit SHA")
    if value == ZERO_SHA:
        raise VerificationError(f"{label}: null object is not a commit")
    return value


def decode(value: bytes, label: str) -> str:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as error:
        raise VerificationError(f"{label}: not valid UTF-8") from error


def git(repository: Path, *arguments: str, binary: bool = False,
        limit: int = MAX_GIT_METADATA_BYTES):
    """Run a fixed query with independent bounded stdout and stderr readers."""
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > MAX_DIFF_BYTES:
        raise VerificationError("Git observation has no valid byte ceiling")
    command = ["git", "-C", str(repository), *arguments]
    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment)
    except OSError as error:
        raise VerificationError(f"Git observation failed: {arguments[0]}") from error
    output_fd, error_fd = process.stdout.fileno(), process.stderr.fileno()
    outputs, limits = {}, {output_fd: limit, error_fd: 65536}
    deadline = time.monotonic() + 30
    try:
        with selectors.DefaultSelector() as selector:
            for stream in (process.stdout, process.stderr):
                selector.register(stream, selectors.EVENT_READ)
            while selector.get_map():
                if time.monotonic() > deadline:
                    raise VerificationError(f"Git observation timed out: {arguments[0]}")
                for key, _ in selector.select(max(0, min(0.1, deadline - time.monotonic()))):
                    fd = key.fileobj.fileno()
                    chunk = os.read(fd, min(65536, limits[fd] - len(outputs.get(fd, b"")) + 1))
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    outputs[fd] = outputs.get(fd, b"") + chunk
                    if len(outputs[fd]) > limits[fd]:
                        raise VerificationError(f"Git observation exceeds byte cap: {arguments[0]}")
        code = process.wait(timeout=max(0.01, deadline - time.monotonic()))
    except (OSError, subprocess.SubprocessError) as error:
        raise VerificationError(f"Git observation failed: {arguments[0]}") from error
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
        process.stderr.close()
    if code:
        raise VerificationError(f"Git observation failed: {arguments[0]}")
    output = outputs.get(output_fd, b"")
    return output if binary else decode(output, "Git output")


def repository_root(repository: Path) -> Path:
    root = Path(repository)
    try:
        if not root.is_absolute() or not root.is_dir() or root.resolve() != root:
            raise VerificationError("repository path must be an explicit canonical worktree root")
        actual = Path(git(root, "rev-parse", "--show-toplevel").strip())
        if actual != root or actual.resolve() != root:
            raise VerificationError("repository path is not the actual worktree root")
        local = Path(git(root, "rev-parse", "--path-format=absolute", "--git-dir").strip())
        common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        if not local.is_dir() or not common.is_dir():
            raise VerificationError("repository has no usable Git object store")
    except OSError as error:
        raise VerificationError("repository root cannot be observed safely") from error
    return root


def canonical_ref(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("refs/heads/") or len(value) <= 11:
        raise VerificationError("source/candidate ref must be a full canonical refs/heads/ name")
    result = git(Path.cwd(), "check-ref-format", value)
    if result:
        raise VerificationError("Git ref syntax check produced unexpected output")
    return value


def resolve_commit(repository: Path, revision: str, label: str) -> str:
    command = revision + "^{commit}"
    if git(repository, "cat-file", "-t", command).strip() != "commit":
        raise VerificationError(f"{label}: commit object cannot be resolved")
    object_id = git(repository, "rev-parse", "--verify", command).strip()
    return exact_sha(object_id, label)


def ancestor(repository: Path, first: str, second: str, label: str):
    try:
        result = subprocess.run(["git", "-C", str(repository), "merge-base", "--is-ancestor", first, second],
                                capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise VerificationError(f"{label}: Git ancestry observation failed") from error
    if result.returncode:
        raise VerificationError(f"{label}: base is not an ancestor or ancestry could not be resolved")


def resolved_default(repository: Path):
    symbolic = git(repository, "symbolic-ref", "refs/remotes/origin/HEAD").strip()
    if not symbolic.startswith("refs/remotes/origin/") or len(symbolic) <= 20:
        raise VerificationError("actual origin/HEAD is not a canonical remote ref")
    return symbolic, resolve_commit(repository, symbolic, "actual origin/HEAD")


def null_entries(data: bytes, label: str):
    if data and b"\x00" not in data:
        raise VerificationError(f"{label}: Git result lacks machine-readable NUL framing")
    pieces = data.split(b"\x00")
    if pieces[-1]:
        raise VerificationError(f"{label}: unterminated Git path record")
    return pieces[:-1]


def path_bytes(raw: bytes, label: str) -> str:
    return relative_path(decode(raw, label), label)


def parse_raw_inventory(data: bytes):
    tokens = null_entries(data, "candidate raw inventory")
    if len(tokens) % 2:
        raise VerificationError("candidate raw inventory has unmatched path")
    inventory = []
    for position in range(0, len(tokens), 2):
        fields = tokens[position].split()
        if len(fields) != 5 or not fields[0].startswith(b":") or fields[4] not in {b"A", b"D", b"M", b"T"}:
            raise VerificationError("candidate raw inventory has malformed or unsupported mode/status")
        modes = [decode(fields[0][1:], "old mode"), decode(fields[1], "new mode")]
        objects = [decode(fields[2], "old object"), decode(fields[3], "new object")]
        if any(len(item) != 6 or any(c not in "01234567" for c in item) for item in modes):
            raise VerificationError("candidate raw inventory has malformed mode")
        if any(len(item) != 40 or any(c not in "0123456789abcdef" for c in item) for item in objects):
            raise VerificationError("candidate raw inventory has malformed object id")
        status = fields[4].decode("ascii")
        for index, null_expected in [(0, status == "A"), (1, status == "D")]:
            if (objects[index] == ZERO_SHA) != null_expected or (modes[index] == "000000") != null_expected:
                raise VerificationError("candidate raw inventory has inconsistent null/object mode")
        inventory.append({"path": path_bytes(tokens[position + 1], "candidate path"),
                          "old_mode": modes[0], "new_mode": modes[1],
                          "old_sha": objects[0], "new_sha": objects[1], "status": status})
    paths = [item["path"] for item in inventory]
    if paths != sorted(set(paths)):
        raise VerificationError("candidate full inventory is not unique/deterministically ordered")
    return inventory


def raw_inventory(repository: Path, base: str, candidate: str):
    return parse_raw_inventory(git(repository, "diff-tree", "--root", "-r", "--raw", "-z", "--full-index",
                                   "--abbrev=40", "--no-renames", "--no-commit-id", base, candidate, "--", binary=True))


def candidate_tree(repository: Path, candidate: str):
    tree = {}
    for row in null_entries(git(repository, "ls-tree", "-r", "-z", "--full-tree", candidate, "--", binary=True),
                            "candidate tree"):
        metadata, separator, raw_path = row.partition(b"\t")
        fields = metadata.split()
        if not separator or len(fields) != 3:
            raise VerificationError("candidate tree has malformed metadata")
        path = path_bytes(raw_path, "candidate tree path")
        if path in tree:
            raise VerificationError("candidate tree contains a duplicate path")
        tree[path] = tuple(decode(field, "candidate tree metadata") for field in fields)
    return tree


def diff_inventory(repository: Path, base: str, candidate: str):
    """One unfiltered inventory and one matching binary patch; no pathspec filters."""
    base = exact_sha(base, "candidate base")
    candidate = exact_sha(candidate, "candidate")
    if resolve_commit(repository, base, "candidate base") != base or resolve_commit(repository, candidate, "candidate") != candidate:
        raise VerificationError("candidate/base identity differs from the pinned commit")
    if base == candidate:
        raise VerificationError("candidate must differ from its immutable base")
    ancestor(repository, base, candidate, "candidate range")
    repository = repository_root(repository)
    inventory = raw_inventory(repository, base, candidate)
    if not inventory:
        raise VerificationError("candidate full inventory is empty")
    tree = candidate_tree(repository, candidate)
    for entry in inventory:
        if entry["status"] == "D":
            if entry["path"] in tree:
                raise VerificationError("deleted candidate path is still present in its tree")
        else:
            observed = tree.get(entry["path"])
            if observed is None or (observed[0], observed[2]) != (entry["new_mode"], entry["new_sha"]):
                raise VerificationError("candidate tree does not match its complete mode/object inventory")
            expected_type = "blob" if entry["new_mode"] in {"100644", "100755", "120000"} else "commit" if entry["new_mode"] == "160000" else ""
            if observed[1] != expected_type:
                raise VerificationError("candidate tree has an unsupported object type/mode")
    patch = git(repository, "diff-tree", "--root", "-r", "--binary", "-z", "--full-index",
                "--abbrev=40", "--no-renames", "--no-commit-id", "--no-ext-diff", "--no-textconv",
                base, candidate, "--", binary=True, limit=MAX_DIFF_BYTES)
    return inventory, patch


def _stat_identity(value: os.stat_result):
    return (value.st_dev, value.st_ino, stat.S_IFMT(value.st_mode), value.st_nlink,
            value.st_size, value.st_mtime_ns, value.st_ctime_ns, value.st_uid, value.st_gid)


class EvidenceStore:
    """Single-link owned files, no-follow descriptors, stable bounded readbacks."""

    def __init__(self):
        self._snapshots = {}

    @staticmethod
    def _identity(value: os.stat_result, root_device: int, root_uid: int, label: str):
        if not stat.S_ISREG(value.st_mode):
            raise VerificationError(f"{label}: artifact is not an owned regular file (symlinks rejected)")
        if value.st_nlink != 1 or value.st_uid != root_uid or value.st_dev != root_device:
            raise VerificationError(f"{label}: live evidence must be a single-link owned file on the root device")
        return _stat_identity(value)

    def _read_once(self, root: Path, reference: str, label: str, max_bytes: int):
        reference = relative_path(reference, label)
        if reference == "nextgensqx/post_phase4" or reference.startswith("nextgensqx/post_phase4/"):
            raise VerificationError(f"{label}: excluded future records cannot be Phase 0 live evidence")
        pieces = PurePosixPath(reference).parts
        prefix = ("nextgensqx",) if pieces[:1] == ("nextgensqx",) else (".runtime", "nextgensqx")
        if pieces[:len(prefix)] != prefix or len(pieces) <= len(prefix):
            raise VerificationError(f"{label}: evidence is outside nextgensqx/ or .runtime/nextgensqx/")
        if pieces[len(prefix)] == "post_phase4":
            raise VerificationError(f"{label}: excluded future records cannot be Phase 0 live evidence")
        if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or not 1 <= max_bytes <= MAX_EVIDENCE_BYTES:
            raise VerificationError(f"{label}: evidence requires a bounded explicit pre-open byte cap")
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise VerificationError(f"{label}: safe no-follow descriptor traversal unavailable")
        descriptors = []
        try:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK)
            descriptors.append(root_fd)
            root_stat = os.fstat(root_fd)
            root_device, root_uid = root_stat.st_dev, root_stat.st_uid
            if root_uid != os.geteuid():
                raise VerificationError(f"{label}: evidence root is not owned by the effective verifier")
            current = root_fd
            for part in pieces[:-1]:
                current = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
                descriptors.append(current)
                directory = os.fstat(current)
                if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != root_uid or directory.st_dev != root_device:
                    raise VerificationError(f"{label}: artifact ancestor is not an owned no-symlink directory")
            before = os.stat(pieces[-1], dir_fd=current, follow_symlinks=False)
            identity = self._identity(before, root_device, root_uid, label)
            if before.st_size > max_bytes:
                raise VerificationError(f"{label}: evidence exceeds the explicit pre-open byte cap")
            descriptor = os.open(pieces[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
            descriptors.append(descriptor)
            first = os.fstat(descriptor)
            first_identity = self._identity(first, root_device, root_uid, label)
            if first_identity != identity or first.st_size > max_bytes:
                raise VerificationError(f"{label}: pre-open/descriptor identity, cap or timestamp changed")
            chunks = bytearray()
            while True:
                chunk = os.read(descriptor, min(65536, max_bytes - len(chunks) + 1))
                if not chunk:
                    break
                chunks.extend(chunk)
                if len(chunks) > max_bytes:
                    raise VerificationError(f"{label}: bounded read exceeded its byte cap")
            after_identity = self._identity(os.fstat(descriptor), root_device, root_uid, label)
            if after_identity != identity or len(chunks) != before.st_size:
                raise VerificationError(f"{label}: early EOF or post-open identity/size/timestamp changed")
            return bytes(chunks), after_identity
        except (OSError, ValueError) as error:
            raise VerificationError(f"{label}: owned regular artifact cannot be opened safely; symlinks/races/read failures are rejected") from error
        finally:
            for descriptor in reversed(descriptors):
                try:
                    os.close(descriptor)
                except OSError:
                    pass

    def read(self, root: Path, reference: str, label: str, max_bytes: int = MAX_EVIDENCE_BYTES):
        key = (str(root), reference)
        data, identity = self._read_once(Path(root), reference, label, max_bytes)
        confirmed, confirmed_identity = self._read_once(Path(root), reference, label, max_bytes)
        digest = hashlib.sha256(data).hexdigest()
        if confirmed_identity != identity or confirmed != data or hashlib.sha256(confirmed).hexdigest() != digest:
            raise VerificationError(f"{label}: final evidence readback is not identical/stable")
        snapshot = (data, identity, digest)
        if key in self._snapshots and self._snapshots[key] != snapshot:
            raise VerificationError(f"{label}: evidence changed between helper observations")
        self._snapshots[key] = snapshot
        return data

    def finalize(self):
        for (root, reference), (data, identity, digest) in tuple(self._snapshots.items()):
            fresh, fresh_identity = self._read_once(Path(root), reference, "final live evidence", max(1, len(data)))
            if fresh_identity != identity or fresh != data or hashlib.sha256(fresh).hexdigest() != digest:
                raise VerificationError("final live evidence readback identity, bytes or digest changed")


class SourceAuthority:
    """Trusted CLI source checkout, canonical ref, observed HEAD and ancestry."""

    def __init__(self, repository: Path, source_ref: str, base_sha: str, expected_head_sha: str):
        self.root = repository_root(Path(repository))
        self.ref = canonical_ref(source_ref)
        exact_sha(base_sha, "trusted source base")
        exact_sha(expected_head_sha, "trusted source HEAD")
        self.base = resolve_commit(self.root, base_sha, "trusted source base")
        self.head = resolve_commit(self.root, self.ref, "resolved source ref/HEAD")
        if self.base != base_sha or self.head != expected_head_sha:
            raise VerificationError("trusted source base/HEAD differs from the pinned identity")
        # This is the observed head of the selected source ref, not an
        # interchangeable current checkout HEAD. The separate trusted CLI root
        # remains an authority input even when it shares candidate objects.
        self.default_ref, self.default_head = resolved_default(self.root)
        if self.ref == self.default_ref or self.ref == "refs/heads/" + self.default_ref.removeprefix("refs/remotes/origin/"):
            raise VerificationError("source ref must not resolve to the actual default branch")
        ancestor(self.root, self.base, self.head, "source base/ref ancestry")
        ancestor(self.root, self.base, self.default_head, "source base/default ancestry")
        self._observed = {}
        self._snapshot = (self.ref, self.base, self.head, self.default_ref, self.default_head)

    def blob(self, path: str, revision: str | None = None):
        path = relative_path(path, "source path")
        revision = self.head if revision is None else exact_sha(revision, "source object revision")
        if revision not in {self.base, self.head}:
            raise VerificationError("source object must be read only from the pinned base or source HEAD")
        rows = null_entries(git(self.root, "ls-tree", "-z", revision, "--", path, binary=True), "source Git object")
        if len(rows) != 1:
            raise VerificationError(f"source path {path}: missing or ambiguous object")
        metadata, separator, raw_path = rows[0].partition(b"\t")
        fields = metadata.split()
        if not separator or len(fields) != 3 or path_bytes(raw_path, "source object path") != path:
            raise VerificationError("source object has malformed or mismatched metadata")
        mode, kind, object_id = (decode(field, "source object metadata") for field in fields)
        if mode not in {"100644", "100755"} or kind != "blob":
            raise VerificationError(f"source path {path}: not a regular non-symlink Git blob")
        output = git(self.root, "cat-file", "blob", object_id, binary=True, limit=MAX_SOURCE_BYTES)
        if len(output) > MAX_SOURCE_BYTES:
            raise VerificationError("source object exceeds the bounded byte cap")
        if git(self.root, "cat-file", "-t", object_id).strip() != "blob":
            raise VerificationError("source object type is not a blob")
        key = (revision, path, object_id)
        digest = hashlib.sha256(output).hexdigest()
        if key in self._observed and self._observed[key] != (output, digest):
            raise VerificationError("source object changed between observations")
        self._observed[key] = (output, digest)
        return output

    def absent(self, path: str):
        path = relative_path(path, "absence source path")
        if git(self.root, "ls-tree", "-z", self.base, "--", path, binary=True):
            raise VerificationError(f"source path {path}: named path exists but declared absent")

    def finalize(self):
        current = (self.ref, resolve_commit(self.root, self.ref, "source ref final"), *resolved_default(self.root))
        expected = (self.ref, self.head, self.default_ref, self.default_head)
        if current != expected or resolve_commit(self.root, self.base, "source base final") != self.base:
            raise VerificationError("final trusted source ref, HEAD, base or default observation changed")
        for revision, path, _ in self._observed:
            self.blob(path, revision)
