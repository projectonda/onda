# PR-Agent's GitHub Action runtime, pinned by digest.
#
# The upstream action (The-PR-Agent/pr-agent) builds FROM the rolling tag
# `pragent/pr-agent:github_action`, so pinning the action's commit SHA would
# not pin the code that runs. This file pins the release image instead; the
# digest is the one GitHub's build attestation ties to the v0.51.0 tag
# (`gh attestation verify oci://index.docker.io/pragent/pr-agent@sha256:...
# --repo The-PR-Agent/pr-agent`). Dependabot (docker ecosystem) proposes
# updates to tag and digest together.
FROM pragent/pr-agent:0.51.0-github_action@sha256:94c7134dc1d6addde4e3d62738d6076996e3cf0ef561fc5e15eb72d46667e2dd
