**Test release. Not for everyday use.**

You need [Ollama](https://ollama.com/download) running with at least one model, on macOS 13 or later, or on Linux with systemd (64-bit Intel/AMD or ARM, glibc 2.28 or later). No `sudo`.

```sh
curl -fsSL https://github.com/projectonda/onda/releases/download/v@VERSION@/install.sh | sh
```

What it does, where things are, how to update: [docs/install.md](https://github.com/projectonda/onda/blob/v@VERSION@/docs/install.md). To remove it: `~/.local/bin/onda uninstall` (your data stays).

### What was tested

- These same files, by the automatic test, on Linux x86_64, Linux ARM, Intel Mac and Apple Silicon: install, first answer in chat, update, uninstall. The test uses a fake Ollama.
- By hand, with the previous pre-release: from the command to the first answer in 2 minutes and 7 seconds, on an Intel Mac with `qwen2.5:3b`.
- **Not yet verified:** the same on a clean Debian; the QR code with a real phone. **On Apple Silicon only the automatic test has run:** nobody has tried it by hand yet.

### Checking the files

`install.sh` checks the SHA-256 of everything it downloads; `SHA256SUMS` lists all the files here. They are signed with a GitHub build attestation:

```sh
gh attestation verify install.sh --repo projectonda/onda
```
