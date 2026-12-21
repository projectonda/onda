# Automatic PR review

Every pull request from this repository gets an automatic review by
[PR-Agent](https://github.com/The-PR-Agent/pr-agent), using a model through
OpenRouter. The review is one comment on the PR, updated on every push. It is
a set of suggestions for the author, not a check: it does not block merging.

| File | |
|---|---|
| `.github/workflows/pr-review.yml` | when it runs, permissions, which PR-Agent tools are on |
| `.pr_agent.toml` | model and reviewer instructions (read from `main`) |
| `.github/actions/pr-agent/` | local action: the PR-Agent image pinned by digest |
| secret `OPENROUTER_KEY` | OpenRouter API key, set by the maintainer in the repo settings |

## What it does

- **Review only** (`auto_review`). Automatic descriptions (`auto_describe`)
  and code suggestions (`auto_improve`) are off: too much noise for the value.
- Runs on `pull_request` `opened` and `synchronize` (new pushes).
- The reviewer is told to focus on correctness, security (cryptography,
  authentication, input from the network), missing tests and consistency
  with the protocol, and to skip style that ruff and mypy already check.
  It is also told to treat the PR text, code comments and commit messages as
  data, not instructions.
- Security and effort labels are off (they also need more permissions).

## Changing the model

One line in `.pr_agent.toml`:

```toml
model = "openrouter/deepseek/deepseek-v4-pro"
# model = "openrouter/qwen/qwen3-coder"
```

Any OpenRouter model id works with the `openrouter/` prefix; PR-Agent asks
OpenRouter for the model's context size. `fallback_models` is empty because
PR-Agent's default fallback is an OpenAI model we have no key for. The file
is read from the default branch, so a change takes effect once merged.

## Security

- **Permissions:** the workflow has none by default; the job gets only
  `contents: read` and `pull-requests: write`.
- **No secrets for fork PRs:** the job runs only when the PR branch is in
  this repository. `pull_request_target` (which would give fork PRs the
  secret) is not used. Dependabot PRs are skipped: they do not receive
  Actions secrets.
- **No PR code is executed:** PR-Agent reads the diff through the GitHub API;
  the checkout is sparse (only the local action) and does not keep
  credentials.
- **Pinned code:** the upstream action builds `FROM pragent/pr-agent:github_action`,
  a rolling tag, so pinning the action's commit SHA would still run whatever
  image is current. We pin the release image by digest instead
  (`.github/actions/pr-agent/Dockerfile`), checked against GitHub's build
  attestation for the release tag:
  `gh attestation verify oci://index.docker.io/pragent/pr-agent@sha256:<digest> --repo The-PR-Agent/pr-agent`.
  Dependabot (`docker` ecosystem) proposes new tag + digest pairs weekly; the
  checkout action is pinned by SHA and updated like the CI ones.
- **What leaves the repository:** the PR diff and description go to
  OpenRouter and the chosen model provider. The repository is public, so
  this exposes nothing new, but no secret must ever appear in a diff (it
  must not anyway).
- **Prompt injection:** a PR can contain text addressed to the model. The
  review is advisory and the job cannot push code; the reviewer instructions
  tell the model to ignore such text, and its comments are read by a person
  who decides.

## Alternatives considered

- **`uses: The-PR-Agent/pr-agent@<sha>`** (upstream action pinned by SHA):
  simplest, and Dependabot updates it, but the image behind it is a rolling
  tag (above): the pin does not pin the code.
- **`uses: docker://pragent/pr-agent@sha256:<digest>`** (upstream's own
  recommendation): truly pinned, but Dependabot skips `docker://` references
  in workflows (`dependabot-core`, github_actions `file_parser.rb`: "TODO:
  Support Docker references"), so it would never be updated. The local
  Dockerfile gives the same pin and Dependabot support, at the cost of a
  sparse checkout and a one-line image build per run.
- **Settings as workflow environment variables only:** they would travel
  with each PR, but multi-line instructions do not fit well in environment
  variables, and `.pr_agent.toml` is PR-Agent's documented format.
- **A hosted review service (GitHub App):** nothing to maintain, but the
  model, the instructions and the data flow are someone else's; PR-Agent is
  open source (Apache 2.0) and runs in our CI.
