**Test release. Not for everyday use.**

You need [Ollama](https://ollama.com/download) running with at least one model, on macOS 13 or later, or on Linux with systemd (64-bit Intel/AMD or ARM, glibc 2.28 or later). No `sudo`.

```sh
curl -fsSL https://github.com/projectonda/onda/releases/download/v@VERSION@/install.sh | sh
```

What it does, where things are, how to update: [docs/install.md](https://github.com/projectonda/onda/blob/v@VERSION@/docs/install.md). To remove it: `~/.local/bin/onda uninstall` (your data stays).

### New in this one

- **The Piccione on a Mac: allow "Local Network".** Without that permission of macOS the Mac receives but cannot connect, and pairing fails. The page now says so, and names the entry to turn on: System Settings → Privacy & Security → Local Network, "python3". An entry "python" already on may belong to another program.
- **The log says why another node was not reached.**

From the previous ones:

- **The Piccione: a question to another Onda on your home network.** Two nodes are paired with a code. The question waits for the person: yes, no or not now. After a yes they write how it ended, see exactly what will leave and confirm; the signed answer stays on both nodes. No model takes part. It is **off**: to turn it on, on both computers, add `ONDA_PIGEON_ENABLED=true` to `~/.onda/onda.env` and restart Onda. How it works and its limits: [docs/v0.3-pigeon.md](https://github.com/projectonda/onda/blob/v@VERSION@/docs/v0.3-pigeon.md).
- **A node no longer answers other nodes by itself**, whatever the settings.
- The QR code for the phone, the **"Remember" button** under each of your messages, **Your projects**, **What I know about you**, a chat that uses them, and conversations kept on your computer until you delete them.

- Not there yet: memory that writes itself after a conversation.

### What was tested

- These same files, by the automatic test, on Linux x86_64, Linux ARM, Intel Mac and Apple Silicon: install, first answer in chat, update, uninstall. The test uses a fake Ollama.
- By hand, with an earlier pre-release: from the command to the first answer in 2 minutes and 7 seconds, on an Intel Mac with `qwen2.5:3b`; the QR code with a real iPhone, once the setup was done.
- By hand, with `v0.3.0.dev4`, on a clean Debian 13.8 (Intel Core i3-7020U, 8 GB, Wi-Fi): from the command to the first answer in 2 minutes and 48 seconds with `qwen2.5:3b`; the QR code with the setup code, read by a real iPhone from the macOS Terminal.
- **The Piccione** by the automatic test, and by hand with `v0.3.0.dev5` between an Intel Mac and a Debian mini PC: pairing, question, yes, no, and the same question again. Pairing from the Mac failed until the "Local Network" permission was given. Not yet by hand: "not now", withdrawal, and the new message on a real Mac.
- **On Apple Silicon only the automatic test has run:** nobody has tried it by hand yet.

### Checking the files

`install.sh` checks the SHA-256 of everything it downloads; `SHA256SUMS` lists all the files here. They are signed with a GitHub build attestation:

```sh
gh attestation verify install.sh --repo projectonda/onda
```
