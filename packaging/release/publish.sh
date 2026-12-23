#!/usr/bin/env bash
# Publish the files in DIR as a GitHub pre-release, creating its tag. Run by
# the `publish` job of .github/workflows/release.yml (docs/release.md):
#
#   GH_TOKEN=... GH_REPO=owner/name COMMIT=<sha> publish.sh DIR
#
# Only versions such as 0.3.0.dev0 or 0.3.0rc1: a final release is a decision
# of the maintainer and is made by hand.
set -euo pipefail

dir="$1"
notes="$(cd "$(dirname "$0")" && pwd)/prerelease-notes.md"

(cd "$dir" && sha256sum --quiet -c SHA256SUMS)
version="$(sed -n 's/^VERSION="\([0-9A-Za-z.]*\)"$/\1/p' "$dir/install.sh")"
[[ "$version" =~ ^[0-9]+(\.[0-9]+)*(a|b|rc|\.dev)[0-9]+$ ]] || {
    echo "'$version' is not a pre-release version: publish it by hand" >&2
    exit 1
}
tag="v$version"
# Never move a tag or replace the files of a release people may have used.
# matching-refs answers [] when there is none; any other failure stops here.
existing="$(gh api "repos/$GH_REPO/git/matching-refs/tags/$tag" --jq '.[].ref')"
if grep -Fxq "refs/tags/$tag" <<<"$existing"; then
    echo "the tag $tag already exists: raise the version" >&2
    exit 1
fi

text="$(mktemp)"
sed "s/@VERSION@/$version/g" "$notes" >"$text"
# gh uploads to a draft and publishes it at the end: never half a release.
gh release create "$tag" "$dir"/* --prerelease --latest=false \
    --target "$COMMIT" --title "Onda $version" --notes-file "$text"
