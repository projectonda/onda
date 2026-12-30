# Changelog

All notable changes to Onda. The project follows the principle that
**each feature is added behind a flag, never deleted** — a CHANGELOG
entry that talks about removing existing behavior should be very rare.

## [Unreleased]

### Added

* **The Piccione** (`src/onda/pigeon/`, `docs/v0.3-pigeon.md`):
  questions between two paired nodes on the home network. Pairing with a code;
  a question waits in "Domande per te" for a yes, a no or a not now, and none of
  them sends anything. After a yes the owner writes how it ended, sees the exact
  text and confirms: the answer is signed and stays on both nodes. The same
  question from a paired node gets it by itself, until its author withdraws it. No model and no memory take part, and nodes that are not
  paired get nothing. Off by default: `ONDA_PIGEON_ENABLED=true` opens port 7467.
* **"Remember" button** next to the owner's messages (`docs/v0.3-m3.md`, 3.8):
  saves the message as an entry of the project of the conversation, without a
  model. Pasted or quoted text is refused, unless it has its address: then it is
  a source. `memory.sqlite` goes to `user_version` 4; older versions still open it.
* **M3, chat with memory** (`src/onda/recall.py`, `src/onda/web/chat_memory.py`,
  `docs/v0.3-m3.md`): the answers take into account the interview, the facts
  about the owner and the entries of the project the question is about, shown
  above the answer and changeable. **Conversations are now kept on disk**, with
  a page to read, continue and delete them; after 15 minutes without messages a
  new one begins. What is deleted leaves the prompt, also where the assistant
  had repeated it in other words. Off with `ONDA_WEB_MEMORY_ENABLED=false`.
* **`ONDA_OLLAMA_NUM_CTX`** (8192): the context asked of Ollama when the web UI
  is on, instead of its default, which changes with version and memory.
* **M3, pages "I tuoi progetti" and "Cosa so di te"** (`src/onda/web/memory.py`,
  `docs/v0.3-m3.md`): create projects, add, correct, move and delete entries by
  hand; see and change the interview answers; see and delete the notes of
  `onda remember`. Deleted text is overwritten in the files. On with the
  web UI; `ONDA_WEB_MEMORY_ENABLED=false` turns them off. `memory.sqlite` gets new tables at the first start, and older versions
  still open it.
* **M3, store for projects, entries, links and conversations**
  (`src/onda/projects.py`, `docs/v0.3-m3.md`): new tables in `memory.sqlite`
  (`user_version` 2), readable by older versions. Deleted text is overwritten in the file
  and cannot be extracted again from older messages.

### Changed

* **A node no longer answers other nodes by itself.** Until now, with the network
  on, a question from any node was answered by the model with the whole memory in
  its prompt, and the owner was not asked. Now it is dropped without a reply: no
  model, no memory. There is no setting to go back. `onda ask` still sends, and
  nodes of older versions still answer it; `onda recv` is always empty.
* **Piccione, on a Mac: the page names the "Local Network" permission** when macOS
  says that there is no way to the other node, in the pairing and above the
  questions. Seen on a real Mac, where the entry already on was another Python's.
* **Piccione: the log says why a node was not reached** (`pigeon.pair_failed`,
  `pigeon.pair_refused`, `pigeon.unreachable`; `docs/v0.3-pigeon.md`). A pairing
  that failed left nothing in the log, and the other failures only a generic name.
* **The page asks for confirmation by itself**, not with the window of the browser
  (`window.confirm`): Comet does not open it, and "No", "Withdraw" and every
  "Delete" did nothing there. To delete a conversation there is now one question
  instead of two, with a box, off, for the entries that came from it.
* **Version is now `0.3.0.dev6`**, for the seventh pre-release.
* **`onda info` says if the network is on** (`network`: "off: reachable from this
  computer only, not announced"). The `enable_internet`, `enable_lan`, ... flags
  are shown only in transport mode `v2`, the only one that reads them: in `v1`
  they said `true` and opened nothing.
* **Installer and page: go on from the phone with a QR code**
  (`docs/install.md`): in the terminal and on the page, with the setup code
  only until the setup is completed; installer messages in Italian on an
  Italian system; the page names commands that exist on that installation.
* **Installer: repairs an installation without its `current` link**
  (`packaging/install/install.sh`): it stopped at "port already in use",
  because the port was used by that same Onda.
* **Intel Mac: no more OpenSSL warning at every command**
  (`packaging/release/build-openssl-macos.sh`): our OpenSSL lacked a part that
  `cryptography` looks for at start; built like the upstream wheels now.
* **Automatic PR review: no more empty or skipped reviews**
  (`.github/workflows/pr-review.yml`, `.pr_agent.toml`, `docs/pr-review.md`):
  higher output limit for the cheaper model, V4 Pro when a model gives no
  answer, more time for the job, and a merge of `main` no longer hides a
  failed review.
* **.deb: peer-to-peer network off by default** until v0.4
  (`packaging/deb/onda.env`, `docs/packaging.md`): `ONDA_HOST=127.0.0.1` and
  `ONDA_ENABLE_MDNS=false`. The identity is still created; the web UI stays on
  the LAN. An unedited `onda.env` is replaced on upgrade, which turns the
  network off there too.
* **Chat page after the first real test** (`src/onda/web/`,
  `docs/v0.3-chat.md`): the conversation comes first, with engine and "New
  conversation" in a menu; an engine fixed by a flag or `ONDA_*` variable is
  shown as such, and only choices that take effect are offered; the owner's
  system prompt asks for no needless refusals or lecturing.
* **Version is now `0.3.0.dev0`** in `pyproject.toml` and `onda.__version__`
  (it still said 0.1.0, #3).
* **Cheaper automatic PR reviews** (`.github/workflows/pr-review.yml`,
  `docs/pr-review.md`): PRs that change only documentation are not reviewed,
  and reviews after a push use DeepSeek V4 Flash instead of V4 Pro.
* **Lint/typecheck baseline** (#8): fixed the pre-existing ruff and mypy
  (strict) errors so `make lint` and `make typecheck` are clean. No behavior
  change; `MessageType` stays `(str, Enum)` (StrEnum evaluated in #7).
* **`peer_request_timeout_s` default raised from 60 s to 600 s** (new setting,
  `ONDA_PEER_REQUEST_TIMEOUT_S`; landed with the M0 squash, commit `a3d31c1`):
  CPU inference of 7B models takes ~2 min per answer; 60 s made the requester
  give up before the responder finished. To be revisited in v0.4 with
  asynchronous replies.
* **.deb pins: cryptography 48.0.0 → 51.0.1 with pyopenssl 26.2.0 → 26.5.1**
  (`packaging/deb/constraints.txt`): pyopenssl 26.5.1 requires
  cryptography ≥ 49, so the two move together (replaces Dependabot #24).
  Dependabot now groups them, and ignores fastecdsa and zeroconf bumps that
  libp2p 0.6.0 cannot accept (`==2.3.2`, `<0.148`) until libp2p is upgraded
  (closes the impossible #26 and #27).

### Fixed

* **Chat: the page scrolled at every piece of an answer**
  (`src/onda/web/static/app.js`, `docs/v0.3-chat.md`): now at most once for each
  frame, after the new text has been drawn, and only if there is more to show.
  Meant for the black screen seen in Safari on an iPhone, **to be verified**
  there. Who scrolls up, even a little, is no longer taken back down.
* **Chat: the line with the answer time was cut** on a phone, under "Write to
  Onda" (`src/onda/web/static/`): now it is part of that box.
* **Installer on Linux:** it no longer says that Onda runs only while you are
  logged in, when `loginctl enable-linger` is already on.
* **`make deb` failed on a clean machine** (`packaging/deb/build.sh`): the list of
  packages for `BUILD-MANIFEST` was asked of a `pip` that already pointed to
  `/opt/onda`, which exists only where the package is installed.
* **LLM guard: malformed hosts are refused** (`src/onda/llm_guard.py`,
  `docs/v0.3-m2.md`): a bad `ONDA_OPENAI_COMPAT_URL` such as `http://a..b/v1`
  stopped the node at start, and names such as `a..localhost` or
  `127.0.0.1%x` counted as loopback. Both are now blocked and logged. `idna`,
  already installed by httpx, is now a declared dependency.
* **Installer: the QR code in the terminal could not be read** by a real iPhone
  (`src/onda/phone.py`, `docs/install.md`): now it is drawn with spaces on a
  coloured background only, with the border of the standard. It takes about
  twice the height: in a window too small it is not shown, and the installer
  says how large the window must be. Address and setup code are always right
  under it.

### Added

* **Pre-releases published by the release workflow**
  (`.github/workflows/release.yml`, `packaging/release/publish.sh`,
  `docs/release.md`): only when asked, by hand, on `main`, after every install
  test of the run has passed. Final releases stay manual.
* **One-command installer on top of Ollama** (item 4 of
  `docs/v0.3-installer.md`; `packaging/install/install.sh`,
  `src/onda/local_install.py`, `docs/install.md`): macOS and Linux, in the
  home folder, without sudo; starts at login; run again, it updates and goes
  back if the new version does not start. `onda uninstall` removes the program
  and keeps the data unless `--delete-data` is given. It works from the first
  release that includes it.
* **Release files for the one-command installer** (`packaging/release/`,
  `.github/workflows/release.yml`, `docs/release.md`): wheels for the
  dependencies that have none (Intel Mac included), one lock file with hashes
  per system, checksums and a build attestation. Nothing is published
  automatically.
* **"Later" for the interview, and the setup code in the link** (item 2 of
  `docs/v0.3-installer.md`; `src/onda/web/`): the wizard can go on without the
  interview, which the chat offers again; a link ending in `#setup=CODE` fills
  in the setup code and removes it from the address.
* **Minimal chat in the web UI** (v0.3, before the installer; decision 1a of
  `docs/v0.3-installer.md`; `src/onda/web/chat.py`, `docs/v0.3-chat.md`):
  after the wizard, the home page is a chat with the chosen engine, answered
  in streaming (NDJSON over `POST /api/chat`, behind the login). One
  conversation kept in RAM, nothing written to disk, no memory or profile in
  the prompt yet (M3). New `LLMBackend.stream_chat` (default built on
  `complete`, so v0.2 backends keep working; Ollama and OpenAI-compatible
  servers stream, with the endpoint guard before every request and size
  limits). New settings `ONDA_WEB_CHAT_ENABLED` (default on, only with the
  web UI) and `ONDA_WEB_CHAT_MAX_TOKENS` (1024).
* **First-boot wizard in the web UI** (v0.3 M2 web part 2,
  `src/onda/web/wizard.py`, `src/onda/web/static/`, `src/onda/wizard_config.py`,
  `docs/v0.3-m2-web.md`): from the phone, after the setup code and the
  password: language, the 8-question interview, the AI engine (RAM/CPU shown;
  Ollama and llama.cpp detected on loopback; another address only after the
  owner confirms a warning, stored word for word; public addresses still need
  `ONDA_ALLOW_REMOTE_LLM`), a timed test question and a summary. Pages in
  Italian and English, no external resource. The engine choice is stored in
  `<node_dir>/wizard.json` and applies only where CLI flags and `ONDA_*`
  variables are silent (D5); the node swaps its LLM backend without a restart.
  A node without `wizard.json` behaves as before.
* **Web UI server and access control** (v0.3 M2 web part 1, `src/onda/web/`,
  `docs/v0.3-m2-web.md`): Starlette on hypercorn's trio worker inside the
  node's nursery, behind `ONDA_WEB_ENABLED` (off in the library, on in the
  .deb) and the optional extra `onda[web]`; port 7466 (`ONDA_WEB_PORT`).
  argon2id password (at least 10 characters, common passwords and the node
  name refused), one-time setup code for the first access
  (`onda setup-code`), `onda passwd`, sessions in `HttpOnly`
  `SameSite=Strict` cookies with only their hash stored (`auth.sqlite`,
  0600), throttling of wrong passwords and codes, strict security headers,
  Host check against DNS rebinding, CSRF checks. Plain HTTP on the LAN is a
  documented v0.3 limitation.
* **Continuous integration** (`.github/workflows/ci.yml`): GitHub Actions
  runs `make test-no-llm`, `make lint` and `make typecheck` on Python 3.12
  and 3.13 for every pull request and every push to `main`. The README badge
  now shows the CI result instead of a static test count; the README also
  states that v0.3 is in development and that the .deb awaits hardware
  verification (#13).
* **CI tests the shipped dependency versions; actions pinned; Dependabot**
  (`.github/workflows/ci.yml`, `.github/dependabot.yml`): the CI matrix runs
  every check twice per Python version, with the newest dependencies and with
  the exact versions the .deb ships (`packaging/deb/constraints.txt`). The
  GitHub actions are pinned to full commit SHAs (version in a comment).
  Dependabot proposes weekly updates for the actions and for
  `constraints.txt`.
* **Automatic PR review** (`.github/workflows/pr-review.yml`, `.pr_agent.toml`,
  `docs/pr-review.md`): PR-Agent reviews every pull request from this
  repository with a model through OpenRouter (review only; correctness,
  security, missing tests, protocol consistency). Minimal permissions, never
  run for fork PRs, image pinned by digest and updated by Dependabot. The
  model is one line in `.pr_agent.toml`.
* **Local LLM guard and `openai_compat` backend** (v0.3 M2-A,
  `src/onda/llm_guard.py`, `docs/v0.3-m2.md`): `ONDA_LLM_BACKEND=openai_compat`
  for any OpenAI-compatible server. Endpoint tiers: loopback always
  allowed; private LAN after a per-host confirmation; public only with
  `ONDA_ALLOW_REMOTE_LLM=true` plus a confirmation. Checked at start and
  before every request; redirects refused. `ONDA_ENFORCE_LOCAL_LLM` extends
  the guard to Ollama (off in the library, on in the .deb).
* **Memory provenance** (M2-B): `source` column (`self` / `peer:<did>` /
  `remote_llm:<host>`), schema versioned with `PRAGMA user_version`;
  automatic additive migration with a `memory.sqlite.bak-v0` backup; v0.2
  queries keep working and v0.2 inserts get `source=self`.
* **First-boot interview and profile store** (M2-C, `src/onda/interview.py`,
  `src/onda/profile.py`): questionnaire v1 (8 questions, city optional) in
  `<node_dir>/profile.sqlite` (0600, created lazily); IPC `profile.get`,
  `profile.next`, `profile.answer`. The profile is never put in the prompt
  used to answer other nodes.
* **Debian package and systemd service** (v0.3 M1, `packaging/deb/`,
  `docs/packaging.md`): `.deb` for Debian 13 amd64 with a self-contained venv
  in `/opt/onda`, system user `onda`, state in `/var/lib/onda/<name>/`
  (via the existing `ONDA_HOME_DIR`), config in `/etc/onda/onda.env`
  (`0640 root:onda`), hardened `onda.service` logging to journald.
  `apt remove` and `apt purge` keep `/var/lib/onda`. LLM runtime not
  included. `scripts/verify_deb.sh` checks the 11 M1 criteria over SSH.
  **Verified on hardware** on 2026-12-26, 11 of 11 (#13). Static packaging tests run on
  every dev machine. No change to `src/`.
* **Golden wire tests** (`tests/test_golden_envelopes.py`,
  `tests/golden/`): three envelopes (TaskRequest, TaskResponse, encrypted
  TaskRequest) signed with deterministic `TEST_ONLY_SEED` keys, generated from
  main at `dfecc78` (v0.2 wire format). Every PR must keep serialized bytes,
  signatures and the encrypted vector identical, protecting network
  compatibility with v0.2 nodes.

### Fixed

* **`onda start` and the client commands ignored `ONDA_*` variables** (#11,
  since v0.1): option defaults were always passed as explicit settings, so
  `ONDA_NAME`, `ONDA_PORT`, `ONDA_HOST`, `ONDA_ENABLE_MDNS`,
  `ONDA_ENABLE_ENCRYPTION`, `ONDA_TRANSPORT_MODE`, the v2 transport switches
  and `ONDA_LOG_LEVEL` had no effect from the CLI. Now only options given on
  the command line override the environment; with no `ONDA_*` variables set,
  the result is identical to before (the CLI defaults equal the settings
  defaults). `--help` output is unchanged. `--log-level` is now also stored
  in the settings (it only configured logging before).
* **`settings_factory` test fixture** (#15): defaulted to `port=0`, which
  `OndaSettings` rejects; now a valid port.
* **IPC socket bind/listen race** (pre-existing since v0.1): the daemon bound
  `ipc.sock` and called `listen()` afterwards, so a client that saw the file
  could get `ECONNREFUSED`; this made `test_two_nodes_exchange_signed_task`
  fail in about 3-8 % of runs. The socket is now bound on a temporary name
  (`ipc.tmp`, same directory), set to `0600`, put in listen mode and only
  then renamed atomically onto `ipc.sock`, so the path never exists before
  it accepts connections (it is also never briefly more permissive than
  `0600`). The integration test now waits for a successful connection,
  not for the file. `tests/test_ipc_socket.py` covers the start-up order.

## [0.2.0] — 2026-05-09

### Added — multi-transport stack

* **Transport abstraction** (`src/onda/network/`):
  - `Transport` ABC with the per-protocol contract (discover / connect /
    send / receive / `is_available`).
  - `PeerEndpoint` aggregating one peer's reachable address per transport.
  - `TransportManager` with priority-based selection, fallback on
    transport errors, and DID-keyed deduplication of peers.

* **Concrete transports** (`src/onda/transports/`):
  - `internet.py` — libp2p TCP + manual bootstrap, conforming to the new
    ABC. Uses the same shared libp2p host as `lan.py`.
  - `lan.py` — libp2p over zeroconf-discovered peers (mDNS).
  - `bluetooth.py` — custom GATT service over BLE, both peripheral
    (advertising via `bless`) and central (scanning via `bleak`) roles.
    Pure-Python fragment / reassemble logic in `_ble_framing.py` so the
    bytes-level invariants are CI-testable without hardware.
  - `wifi_direct.py` — `pywifi`-based scan for Onda-prefixed SSIDs;
    transport remains scan-only by default. Reports
    `is_available() = False` on macOS (Apple's user-space lacks
    programmatic Wi-Fi Direct).
  - `proximity.py` + `_mailbox.py` — store-and-forward layer with
    end-to-end NaCl-box encryption (X25519 derived from `did:key`),
    UUID-based anti-loop, hop-limit and TTL-based abuse limits, and
    SQLite-backed persistence at `~/.onda/<name>/proximity_mailbox.sqlite`.
  - `mock.py` — `MockBus` + `MockTransport` for CI tests; topology is
    explicit so tests can simulate "A sees B, B sees C, A doesn't see C".

* **Protocol** (`src/onda/protocol.py`):
  - New `MessageType.PROXIMITY_CARRIER` and `ProximityCarrierBody`. The
    inner envelope stays encrypted end-to-end inside; relays only see
    metadata.

* **Settings** (`src/onda/config.py`):
  - `transport_mode: "v1" | "v2"` (default `"v1"` — ADD-ONLY).
  - `enable_internet`, `enable_lan`, `enable_bluetooth`,
    `enable_wifi_direct`, `enable_proximity`.
  - `transport_priority` (list of transport names; default
    "fastest first, sneakernet last").
  - `proximity_ttl_seconds`, `proximity_max_hops`,
    `proximity_max_mailbox_rows` for the S&F layer.

* **Node** (`src/onda/node.py`):
  - `_run_v2()` and `_build_transport_v2()` parallel paths. The v0.1
    `_run_v1()` is unchanged.
  - `_on_envelope_v2()` knows how to unwrap PROXIMITY_CARRIER envelopes
    and re-dispatch the decrypted inner task as if directly received.

* **CLI** (`src/onda/cli.py`):
  - `--transport-mode v1|v2`, `--enable-bluetooth`, `--enable-wifi-direct`,
    `--enable-proximity`. Existing v0.1 flags work identically.
  - `peers` output extended in v2: shows per-transport endpoints per peer.
  - `info` output extended in v2: shows `active_transports` and the
    per-transport enable flags.

* **Tests**:
  - `test_transport_base.py`, `test_mock_transport.py`, `test_manager.py`
  - `test_ble_framing.py` (pure-Python fragment / reassemble)
  - `test_wifi_direct.py` (mocked pywifi interface)
  - `test_proximity.py` (canonical A→B→C three-node walkthrough)

* **Docs**:
  - `docs/transports.md` — per-transport behavior, limits, platforms.
  - `docs/network-architecture.md` — block diagram + multi-hop byte flow.
  - `docs/pi_setup.md` — step-by-step real-hardware demo on Raspberry Pi.

* **Examples**:
  - `examples/demo_cable_cut_lan.sh` — two daemons discover each other
    via mDNS without any bootstrap multiaddr ("cable-cut" demo).
  - `examples/demo_proximity_three_nodes.py` — pure-Python S&F walkthrough.

* **Optional install extras**: `onda[ble]`, `onda[wifi-direct]`,
  `onda[all-transports]`. The `dev` extra includes them all.

### Changed

* `pytest` config switched from `asyncio_mode = "auto"` to
  `asyncio_mode = "strict"` + `trio_mode = "true"` so `pytest-trio` and
  `pytest-asyncio` cooperate. Existing tests are sync and unaffected.

### Unchanged (ADD-ONLY)

* `src/onda/transport.py` (the v0.1 `LibP2PTransport`) is byte-for-byte
  identical. v0.1 daemons still run with `transport_mode = "v1"` (default).

## [0.1.0] — 2026-05-07

Initial reference implementation. See README for the v0.1 feature set.
