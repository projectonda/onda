# Release files

Status: item 3 of `docs/v0.3-installer.md`. The workflow
`.github/workflows/release.yml` builds everything the one-command installer
downloads. It can publish them as a **pre-release**, only if asked to; a final
release stays a manual step.

## What comes out

One artifact, `release`:

| File | What |
|---|---|
| `onda-*.whl` | Onda |
| `fastecdsa-*.whl` | one per system, with GMP inside (no upstream wheel for Python 3.13) |
| `cryptography-*.whl`, `argon2_cffi_bindings-*.whl` | Intel Mac only (no upstream wheel any more) |
| `python_baseconv-*.whl`, `varint-*.whl` | pure Python, published upstream only as source |
| `install.sh` | the installer, with the hash of every file it downloads |
| `uv-<system>.gz`, `UV-LICENSE-*` | uv, taken from its PyPI wheels |
| `requirements-<system>.txt` | every package with version and hash |
| `gmp-*.tar.xz`, `GMP-COPYING*` | source and licences of the bundled GMP (LGPL) |
| `SHA256SUMS` | hashes of all of the above |

Systems: Linux x86_64 and arm64 (glibc 2.28 or later), macOS Intel and Apple
Silicon. Python 3.13 only, which the installer brings with it.

Versions are the .deb's (`packaging/deb/constraints.txt`): one set to test and
to keep secure. The script fails if a package is not pinned there.

## Checks in the workflow

On each system, on a clean runner with no usable compiler: install with
`--require-hashes`, wheels only; sign, verify, encrypt and hash with the
compiled libraries (`packaging/release/smoke.py`); import libp2p and the web
UI; an altered hash stops the install. Then `packaging/install/e2e.py` runs
the real `install.sh` with launchd or systemd and a fake Ollama: errors that
must write nothing, install, first answer in chat, update, uninstall.

The Apple Silicon `fastecdsa` is built on an Intel runner, because GitHub often
has no Apple Silicon one free (it cancels the job after 15 minutes). Its
install test needs a real one: if none is available that job fails, the files
are not signed, and the workflow must be run again. The other systems are
tested anyway.

## Making a pre-release

Actions → *release files* → *Run workflow* on `main`, with *Publish* ticked.
When every install test has passed and the files are signed, the `publish` job
creates the tag `v<version>` on that commit and uploads those same files
(`packaging/release/publish.sh`, description in `prerelease-notes.md`). It
refuses a final version (`0.3.0`) and a tag that already exists. It is the
only job with write access to the repository.

If one test fails or GitHub has no free Mac, nothing is published: use
*Re-run failed jobs*. If `main` gets a new commit meanwhile, GitHub may refuse
to create the tag; start a new run.

## Making a final release

1. Actions → *release files* → *Run workflow* on `main`. This run also signs
   the files with a GitHub build attestation.
2. Download the `release` artifact and check it:
   `sha256sum -c SHA256SUMS` and
   `gh attestation verify onda-*.whl --repo projectonda/onda`.
3. Create the tag and the GitHub release with those files (maintainer only).
   The tag must be `v` + the version (`v0.3.0`): `install.sh` downloads from
   there. Not a *pre-release*: the command in `docs/install.md` follows
   GitHub's "latest", which skips those.

## Updating

- **cryptography:** when the pin changes, read in its changelog which OpenSSL
  the upstream wheels use, and set the same version and its hash in
  `packaging/release/build-openssl-macos.sh`. Until then Intel Macs would get
  the new cryptography with the old OpenSSL.
- **GMP:** version and hash in `packaging/release/build-gmp.sh`.

## Alternatives considered

- *Hashes of the source archives in the repository:* rejected. They would
  have to be updated by hand at every bump, and the lock files already trust
  PyPI's index for all the other packages.
- *Older `cryptography` on Intel Macs:* rejected (decision 5c).
- *Distro GMP on Linux* (as in the first test): works, but two GMP versions
  would mean two sources to publish.
- *Static GMP:* smaller, but the LGPL asks that the user can replace it.
- *Publishing from the workflow:* at first rejected, because it needs write
  access. Now accepted for pre-releases: only the last job has that access,
  only when started by hand on `main`, and what is published is exactly what
  was tested, with no copy through someone's computer. Not for final releases.
- *Publishing when a tag is pushed:* rejected, the tag would exist before the
  tests had passed.
