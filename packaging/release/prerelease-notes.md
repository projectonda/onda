**Test release. Not for everyday use.**

You need [Ollama](https://ollama.com/download) running with at least one model, on macOS 13 or later, or on Linux with systemd (64-bit Intel/AMD or ARM, glibc 2.28 or later). No `sudo`.

```sh
curl -fsSL https://github.com/projectonda/onda/releases/download/v@VERSION@/install.sh | sh
```

What it does, where things are, how to update: [docs/install.md](https://github.com/projectonda/onda/blob/v@VERSION@/docs/install.md). To remove it: `~/.local/bin/onda uninstall` (your data stays).

### New in this one

- **The QR code in the terminal is drawn in another way**: a real iPhone could not read the previous one. It is larger: enlarge the window to at least 74 columns by 42 rows before you start. In a smaller one the installer shows the address and the setup code to type instead.

From the previous ones: the **"Remember" button** under each of your messages, **Your projects**, **What I know about you**, a chat that uses them, and conversations kept on your computer until you delete them.

- Not there yet: memory that writes itself after a conversation.

### What was tested

- These same files, by the automatic test, on Linux x86_64, Linux ARM, Intel Mac and Apple Silicon: install, first answer in chat, update, uninstall. The test uses a fake Ollama.
- By hand, with an earlier pre-release: from the command to the first answer in 2 minutes and 7 seconds, on an Intel Mac with `qwen2.5:3b`; the QR code with a real iPhone, once the setup was done.
- By hand, with the previous pre-release, on a clean Debian 13.8 (Intel N150): 5 minutes and 11 seconds, over the goal of 5; the QR code in the terminal could not be read.
- **Not yet verified:** the new QR code with a real iPhone; the time on a clean Debian with this version. **On Apple Silicon only the automatic test has run:** nobody has tried it by hand yet.

### Checking the files

`install.sh` checks the SHA-256 of everything it downloads; `SHA256SUMS` lists all the files here. They are signed with a GitHub build attestation:

```sh
gh attestation verify install.sh --repo projectonda/onda
```
