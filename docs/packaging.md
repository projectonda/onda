# Debian package and system service (v0.3 M1)

Status: code complete; **not yet verified on hardware (see #13)**. The
target is the N150 (Debian 13 installed by the owner, reached over SSH). Until `scripts/verify_deb.sh`
has run there, nothing in this document counts as verified on real hardware.

## What the package installs

| Path | What |
|---|---|
| `/opt/onda/venv/` | self-contained Python 3.13 venv: `onda` + pinned dependencies (`packaging/deb/constraints.txt`) |
| `/opt/onda/BUILD-MANIFEST` | package version, build date, git commit, `pip freeze` |
| `/usr/bin/onda` | wrapper: loads `/etc/onda/onda.env`, then runs `/opt/onda/venv/bin/onda` |
| `/usr/lib/systemd/system/onda.service` | the service (see below) |
| `/etc/onda/onda.env` | configuration, dpkg conffile, `0640 root:onda` |
| `/var/lib/onda/<name>/` | node state: `identity.json`, `memory.sqlite`, `ipc.sock` (created at first start) |
| `/usr/share/doc/onda/copyright` | Apache-2.0 license text |

`postinst` creates the system user and group `onda` (home `/var/lib/onda`,
no login shell) and the state directory (`0750 onda:onda`).

The LLM runtime is not included. The service starts without it: the
backend is only contacted when a task arrives.

## Configuration

`/etc/onda/onda.env` is read by systemd (`EnvironmentFile=`) and by the
`/usr/bin/onda` wrapper. Plain `KEY=VALUE` lines only; the wrapper never
executes the file as shell.

- `ONDA_HOME_DIR=/var/lib/onda` moves node state out of `~/.onda`. This is
  the existing v0.1 setting; no new setting was added (decision below).
- `ONDA_START_ARGS` holds extra flags for `onda start`, e.g.
  `--transport-mode v2`. Settings can also be given as `ONDA_*` variables
  (`ONDA_PORT=9100`, `ONDA_TRANSPORT_MODE=v2`, ...); a flag in
  `ONDA_START_ARGS` wins over the matching variable. (Before issue #11 was
  fixed, `onda start` ignored `ONDA_NAME`, `ONDA_PORT`, `ONDA_HOST`,
  `ONDA_ENABLE_MDNS`, `ONDA_TRANSPORT_MODE` and `ONDA_LOG_LEVEL`, so only
  flags worked for those.)

After editing: `sudo systemctl restart onda`.

## Peer-to-peer network: off by default

Until v0.4 the package keeps the peer-to-peer network off (decision 3b in
`docs/v0.3-installer.md`): `ONDA_HOST=127.0.0.1` and
`ONDA_ENABLE_MDNS=false`. The identity (`did:key`) is still created, so the
node is ready for the network. The libp2p port (9001) listens on loopback
only and nothing is announced on the LAN. The web UI is not affected: it has
its own address, `ONDA_WEB_HOST`.

This holds for the default transport mode (`v1`). `--transport-mode v2` with
mDNS off does not work yet: the node announces itself once and stops (#46).

To turn the network on, set `ONDA_HOST=0.0.0.0` and `ONDA_ENABLE_MDNS=true`
in `/etc/onda/onda.env` and restart the service.

- *Upgrades:* `onda.env` is a conffile. If it was never edited, the upgrade
  installs the new one and **the network goes off**; if it was edited, dpkg
  asks, and keeping the old file leaves the network on.
- *Change the library defaults instead:* rejected, v0.1/v0.2 defaults stay
  as they are.
- *Flags in `ONDA_START_ARGS`:* rejected, an owner who adds a flag there
  would drop them without noticing.

## Using the CLI against the service

The daemon's IPC socket is created with mode `0600` (v0.1 behavior), owned
by `onda`. Client commands therefore run as that user:

```sh
sudo -u onda onda info
sudo -u onda onda peers
journalctl -u onda -f
```

## Web UI (v0.3)

The package enables the web UI on the LAN (`ONDA_WEB_ENABLED=true`,
`ONDA_WEB_HOST=0.0.0.0`, port 7466, plain HTTP: a known v0.3 limitation).
At first access the page asks for a one-time setup code:

```sh
sudo -u onda onda setup-code   # e.g. ABCD-EFGH; until the password is set
sudo -u onda onda passwd       # forgotten password: set a new one
```

The settings the first-boot wizard chooses (LLM backend, URL, model) are not
defined in `onda.env`: an `ONDA_*` line would override the wizard on every
boot. Details: `docs/v0.3-m2-web.md`.

## The service

`Restart=on-failure` (5 s), `User=onda`, logs to journald, enabled for
`multi-user.target`. Hardening: `NoNewPrivileges`, `ProtectSystem=strict`
(the whole filesystem read-only except `ReadWritePaths=/var/lib/onda`),
`ProtectHome`, `PrivateTmp`, `UMask=0007`. Local overrides go in
`systemctl edit onda`.

## Remove and purge

| Command | Service | `/etc/onda/onda.env` | `/var/lib/onda` | user `onda` |
|---|---|---|---|---|
| `apt remove onda` | stopped, unit removed | kept | **kept** | kept |
| `apt purge onda` | stopped, unit removed | removed | **kept** (a notice is printed) | kept |
| reinstall after remove | enabled + started again, same identity | kept | reused | reused |

Deleting `/var/lib/onda` loses the node's identity (DID) and memory, so the
package never does it; the admin must delete it by hand.

## Building the .deb

On Debian 13 amd64 (the N150 itself or any trixie machine), as a normal user:

```sh
sudo apt install python3.13-venv python3.13-dev build-essential dpkg-dev libgmp-dev git
make deb            # = packaging/deb/build.sh -> dist/onda_0.3.0~m1-1_amd64.deb
```

The build creates the venv in a temp dir, installs the onda wheel with the
pinned constraints, rewrites the build path to `/opt/onda/venv`, recompiles
bytecode with the final path, and fails if the build path still appears
anywhere in the package. Native library dependencies of the wheels (e.g.
`libgmp` for `fastecdsa`) become `Depends:` through `dpkg-shlibdeps`.
Network access to PyPI is needed at build time, not at install time.

Package version: `0.3.0~m1-1`, set in `packaging/deb/build.sh`
(`--version`). The Python package inside says `0.3.0.dev3` until the v0.3.0
release (`pyproject.toml` and `onda.__version__`).

## Verifying (M1 PASS)

```sh
make verify-deb SSH=user@n150.local            # from the workstation
# or, on the target itself:
sudo scripts/verify_deb.sh --phase pre ./onda_0.3.0~m1-1_amd64.deb
sudo systemctl reboot
sudo scripts/verify_deb.sh --phase post
```

The target must be a clean Debian 13 amd64 install (onda never installed).
If the .deb was built on the same machine, building does not touch
`/opt/onda`, `/etc/onda` or `/var/lib/onda`, so the target is still clean.
The 11 checks are listed at the top of `scripts/verify_deb.sh`; the script
prints a PASS/FAIL table and exits non-zero on any FAIL.

## Decisions and alternatives considered

**Shipping a prebuilt venv in the .deb** (chosen).
- *postinst runs `pip install` from PyPI*: rejected. Install needs network
  and the result depends on what PyPI serves that day.
- *dh-virtualenv*: rejected for now. It adds a build dependency and a
  debhelper source package for what one script does. Worth revisiting if we
  move to a full `debian/` source package for a Debian archive.
- *Debian `python3-*` packages*: rejected. `libp2p` and several of its
  dependencies are not packaged in Debian.
- Trade-off: the package is large (all dependencies inside, tens of MB) and
  tied to Debian's Python 3.13 minor version (`Depends: python3.13`).

**`ONDA_HOME_DIR` instead of a new `ONDA_DATA_DIR`.** The existing setting
already moves all node state, so a second knob for the same thing would
only add precedence rules. No change to `src/` was needed for M1.

**Purge keeps `/var/lib/onda`.** Debian policy allows purge to delete data,
but here the data is the node's identity: losing it by typing `purge`
instead of `remove` is too easy. Trade-off: purge does not return the
machine to a pristine state; the notice says what is left.

**`onda.env` is `0640 root:onda`.** Later milestones will put secrets in it
(e.g. API keys); it is never world-readable, not even between unpack and
`postinst` (shipped `0640`, group set by `postinst`).

**Maintainer scripts written by hand** with the same `deb-systemd-helper`
logic that `dh_installsystemd` generates: an admin's `systemctl disable`
survives upgrades, and remove + reinstall re-enables the service.

**IPC socket access through `sudo -u onda`.** Opening the socket to the
`onda` group would need a change in `src/onda/ipc.py` (mode `0600` today).
Not needed for M1; to be decided with the web UI (M3).
