# Automatic PR review

Every pull request from this repository gets an automatic review by
[PR-Agent](https://github.com/The-PR-Agent/pr-agent), using a model through
OpenRouter. The review is one comment on the PR, updated on every push. It is
a set of suggestions for the author: findings do not block merging. The `review`
job itself is a required check, so a review that fails to run does.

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
- **Not on documentation-only PRs**: when every file of the PR is `*.md` or
  under `docs/`, the `review` job is skipped (see "Cost").
- The reviewer is told to focus on correctness, security (cryptography,
  authentication, input from the network), missing tests and consistency
  with the protocol, and to skip style that ruff and mypy already check.
  It is also told to treat the PR text, code comments and commit messages as
  data, not instructions.
- Security and effort labels are off (they also need more permissions).

## Cost

- **Documentation-only PRs are skipped** by a small `changes` job that lists
  the PR's files. Alternative considered: `paths-ignore` on the workflow, one
  line and no extra job. But a workflow skipped by a path filter leaves its
  checks "pending", and a required check would then block the PR forever; a
  job skipped by `if:` counts as passed
  ([GitHub docs](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks)).
  Trade-off: a runner starts for a few seconds on every PR. If the `changes`
  job fails, the review runs.
- **Two models:** the first review (`opened`) uses the model in
  `.pr_agent.toml`; reviews after a push (`synchronize`) use a cheaper one.
  Known limit: a PR opened with documentation only that gets code in a later
  push has its first review from the cheaper model.

## When the model gives no answer

DeepSeek V4 Flash sometimes spent all its output tokens on reasoning and
answered with nothing (`finish_reason: length`; #45 and twice on #51). The
job then fails, and `review` is a required check.

- **Explicit output limit** for the reviews after a push: 131072 tokens
  (`--openrouter.max_tokens`), instead of the provider's default, which we
  do not know. It also applies to the fallback in that run.
- **Fallback:** if a model fails or answers with nothing, V4 Pro is asked
  (`fallback_models`). It costs more, only in those cases. If the first
  review, already V4 Pro, fails, it is tried once more.
- **45 minutes for the job** instead of 15: the failed reviews took 9 to 15
  minutes, which left no time for the fallback.
- **A merge of `main` is skipped only if the review of the commit before it
  succeeded.** PR-Agent skips every such push by default, and the job ends
  green: on #51 this hid a failed review. The `changes` job now reads the
  previous result; if it cannot, the review runs.

Alternatives considered: reviewing every merge of `main` (simpler, but pays
for a review of the same code each time); V4 Pro for every review (no empty
answers seen so far, but it costs about ten times as much).

## Changing the model

The model of the first review is one line in `.pr_agent.toml`:

```toml
model = "openrouter/deepseek/deepseek-v4-pro"
# model = "openrouter/qwen/qwen3-coder"
```

The model of the reviews after a push is in `.github/workflows/pr-review.yml`:

```yaml
github_action_config.push_commands: '["/review --config.model=openrouter/deepseek/deepseek-v4-flash-0731 --openrouter.max_tokens=131072"]'
```

It is an argument of the command because PR-Agent applies `.pr_agent.toml`
after the environment, so an environment variable would have no effect. A
change here takes effect in the PR that makes it.

Any OpenRouter model id works with the `openrouter/` prefix; PR-Agent asks
OpenRouter for the model's context size. `fallback_models` must stay set:
PR-Agent's default fallback is an OpenAI model we have no key for. The file
is read from the default branch, so a change takes effect once merged.

## Security

- **Permissions:** the workflow has none by default; the job gets only
  `contents: read` and `pull-requests: write` (`changes`: only reads the PR and
  the check results).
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
