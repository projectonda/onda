# "Superpowers": a bigger model when the local one is not enough

Status: **plan only** (Leonardo, 2026-12-25). No code, and none before v0.3 is
out: cloud models are out of scope for v0.3 (`CLAUDE.md`). Numbers checked on
2026-12-25.

The local model stays the default and is enough to use Onda. A superpower is an
extra the owner turns on, one question at a time.

## Phase 1: ask a model on the internet

A choice of model like the one of OpenRouter, reusing what exists: the
`openai_compat` backend, the endpoint guard (`llm_guard`: public only with
`ONDA_ALLOW_REMOTE_LLM=true` plus a confirmation), and the provenance value
`remote_llm:<host>`.

**Rule: only the public part of the question leaves, never the memory.**

- Not sent: interview, facts about the owner, project entries, older messages,
  names of the projects.
- *This needs a path of its own.* Today a backend receives the whole prompt,
  memory included. The request for outside must be built from the text of the
  question alone, by a function that cannot see the memory, with a test like the
  one for the prompt of other nodes.
- *Who decides what is public?* Not a model: it would be wrong sometimes, and
  once is enough. Proposal: Onda shows the exact text that will leave, the owner
  corrects it and sends it. **To be decided by Leonardo.**
- The answer comes back marked as external. It is somebody else's text: it never
  becomes a `stated` entry (`docs/v0.3-m3.md`, 3.7).
- What cannot be avoided, and the page must say: the service sees the question,
  the network address and the account that pays.

*Candidate:* Qwen4-35B-A3B, open weights. It does not fit the 8 GB of the mini PC:
the files for local use are about 19 to 36 GB, and the smallest ones lose quality.
On OpenRouter it is listed at $0.02 per million tokens read and $0.15 per million
written. The list also has a variant marked `tee` (the provider says that it
runs in protected hardware): to be studied, a promise we cannot check
is not a guarantee.

*Alternatives:* one provider without an intermediary (fewer parties see the
question, less choice); sending the memory too, for better answers (rejected by
the rule above).

## Phase 2: rent a GPU for the node

The owner rents a machine with a GPU, and an open model runs there for them
alone. Nobody in between reads the questions as a service, but whoever owns the machine
could: the rule of phase 1 holds until decided otherwise.

To be studied: cost by the hour and automatic switch-off (a forgotten machine is
paid all the same), an encrypted and authenticated connection, which address the
guard sees (public tier), start-up time.

## Last phase: LoRA on one's own data

Stays in the last phase of the "Aumento" (v0.7 or later). A model trained on the
memory contains it: deleting an entry would no longer delete it everywhere,
against what M3 guarantees. To be solved before starting.
