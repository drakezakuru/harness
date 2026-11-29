# Frozen desktop profile test inputs

Exact complete historical staged sources, captured read-only from CHI1. This fixture is not a deployment or operational approval. `manifest.json` binds every file to its original SHA-256. Tests parse and execute only the selected definitions; they never execute installer/controller top-level code. Whole-source pin/profile checks retain their original coverage.

Bundled Python snapshots use a `.py.txt` filename so they remain data files. Manifest keys and `source_sha256` values retain the original historical `.py` paths and bytes. Tests use `.py.txt` only for the bundled fixture; an external `SWARM_DESKTOP_PROFILE_STAGE` continues to read its `.py` files.
