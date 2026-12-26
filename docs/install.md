# Installing Onda with one command

For macOS 13 or later (Intel and Apple Silicon) and Linux with systemd (64-bit
Intel/AMD or ARM, glibc 2.28 or later). You need
[Ollama](https://ollama.com/download) running with at least one model.

> This works from the first release that includes the installer. Until then,
> install from source (see the README).

```bash
curl -fsSL https://github.com/projectonda/onda/releases/latest/download/install.sh | sh
```

It asks which model to use, if you have several, and whether the page should
open from your phone too. Then the browser opens: choose a password and write
the first message. If you said yes to the phone, the terminal and the page
show a QR code: scan it and go on from there instead. In the terminal the QR code
needs a window of about 74 columns by 42 rows, more than the usual 80 by 24:
enlarge it before you start. Without it, type on the phone the address and the
setup code shown in the last lines. The messages are in
Italian when the system is, otherwise in English. No administrator password is ever asked: **do not use
`sudo`.**

To read the script first, download it, open it, and run `sh install.sh`.

## Options

```bash
curl -fsSL .../install.sh | sh -s -- --lan --model qwen2.5:3b
```

| Option | Effect |
|---|---|
| `--model NAME` | use this Ollama model |
| `--lan` | the page also opens from other devices on your network, such as your phone. Not encrypted: only on a network you trust |
| `--local` | the page opens on this computer only (default) |
| `--no-open` | do not open the browser |

## Where things are

| Path | What |
|---|---|
| `~/.local/share/onda` | the program, with its own Python |
| `~/.local/bin/onda` | the `onda` command |
| `~/.onda/onda.env` | configuration; your changes are kept |
| `~/.onda/default` | identity, memory, password |
| `~/Library/LaunchAgents/com.projectonda.onda.plist` (macOS), `~/.config/systemd/user/onda.service` (Linux) | starts Onda when you log in |

If the page does not open, look at the log: `tail -n 50 ~/.onda/onda.log` on
macOS, `journalctl --user -u onda -n 50` on Linux. On Linux Onda stops when
you log out; `loginctl enable-linger` keeps it on.

The peer-to-peer network is off until v0.4: only the page listens.

## Update

Run the same command again. Identity, memory, password and configuration stay.
If the new version does not start, the previous one is put back.

## Uninstall

```bash
onda uninstall                 # removes the program, keeps your data
onda uninstall --delete-data   # also deletes identity and memory, for ever
```

(`~/.local/bin/onda uninstall` if the command is not found.) Ollama and its
models are never touched. Installing again finds the data that was kept.

## What is checked

`install.sh` holds the SHA-256 of every file it downloads from the release,
and those hold the SHA-256 of every library downloaded from PyPI; one
difference stops the install. uv downloads Python itself and checks it with
the hashes built into uv. The script itself is protected only by HTTPS and
GitHub; whoever wants more can check it with the build attestation:

```bash
gh attestation verify install.sh --repo projectonda/onda
```

## Choices and alternatives

- *Homebrew, pipx, a system Python:* rejected; each would be one more thing to
  install first, and `fastecdsa` has no wheel for them.
- *A signed macOS app:* after v0.3; it needs an Apple developer account.
- *Keeping uv and a manifest of the files* (as in the plan): not needed. An
  update downloads uv again, and everything to remove is in one folder.
- *Service logic in shell:* only the checks and the downloads are in shell;
  the rest is Python (`src/onda/local_install.py`), which has tests.
- *Update in place:* rejected. Each version has its own folder and a link says
  which one is in use, so a failed update can go back.
- *One question for the phone, default no:* the page is plain HTTP (decision
  D4), so opening it to the network is a choice of the owner.
- *The QR code holds the setup code* only until the setup is completed, then
  only the address. The page draws it with the code it received from the
  installer; the server never gives the code out, because before the setup
  anybody on the network can open the page. It goes after `#`, which browsers
  do not send. `segno` draws it: pure Python, no dependencies. *Alternatives:*
  a JavaScript library (code to copy into the repository and keep updated), an
  online service (it would see the code).
- *The QR code in the terminal* is made of spaces on a coloured background, two
  for each module. Half blocks (two rows of modules in each line) take half the
  height, but a real iPhone did not read them from the macOS Terminal
  (2026-12-26): probably the space between the lines breaks them. *Alternatives:*
  a smaller border (the standard asks for 4 modules), a cut code in a small window
  (it cannot be read).
- *Adding `~/.local/bin` to the PATH:* no, it would edit the owner's shell
  files. The last lines show the full path of the command when it is needed.
- *Settings of the terminal (`ONDA_*` variables):* ignored by the installer.
  The service would not see them, and the result would differ from what was
  tested.
