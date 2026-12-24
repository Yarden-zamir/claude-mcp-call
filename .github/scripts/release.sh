#!/usr/bin/env bash
# Release the tested tip of main: version commit, tag and GitHub release.
#
# Runs after the tests of each push to main, and does nothing when no shipped file changed since the last tag.
# It writes tag=vX.Y.Z to $GITHUB_OUTPUT when the Homebrew formula must follow. A rerun of a push that stopped
# half way continues with the tag that push made.
set -euo pipefail

shipped=(src examples config.schema.json .homebrew pyproject.toml) # what the package or the formula installs

nothing() {
    echo "Nothing to release: $1"
    exit 0
}

main_tip() {
    git fetch --quiet --tags origin +refs/heads/main:refs/remotes/origin/main
    git rev-parse origin/main
}

head="$(git rev-parse HEAD)"
tip="$(main_tip)"
last="$(git for-each-ref --count=1 --sort=-v:refname --format='%(refname:short)' 'refs/tags/v*')"

if git merge-base --is-ancestor HEAD "$last"; then
    # The tag is on this commit (version set by hand) or on the version commit right after it (a rerun).
    if [ "$head" != "$(git rev-parse "$last^{commit}")" ] && [ "$head" != "$(git rev-parse "$last^1")" ]; then
        nothing "$last already holds this push"
    fi
    tag="$last"
elif [ "$tip" != "$head" ]; then
    nothing "main moved on, the run of the newer push releases this one too"
elif git diff --quiet "$last" HEAD -- "${shipped[@]}"; then
    nothing "no shipped file changed since $last"
else
    version="$(uv version --short)"
    # A version above the last tag was set by hand: release exactly that one.
    if [ "$(printf '%s\n' "${last#v}" "$version" | sort -V | tail -n1)" = "${last#v}" ]; then
        subjects="$(git log --no-merges --format=%s "$last..HEAD" -- "${shipped[@]}")"
        bodies="$(git log --no-merges --format=%b "$last..HEAD" -- "${shipped[@]}")"
        if grep -qE '^[a-z]+(\([^)]*\))?!:' <<<"$subjects" || grep -qE '^BREAKING[ -]CHANGE:' <<<"$bodies"; then
            level="major"
        elif grep -qE '^feat(\([^)]*\))?:' <<<"$subjects"; then
            level="minor"
        else
            level="patch"
        fi
        uv version --bump "$level" --no-sync
        version="$(uv version --short)"
        git config user.name "$GITHUB_ACTOR"
        git config user.email "$GITHUB_ACTOR_ID+$GITHUB_ACTOR@users.noreply.github.com"
        git commit --quiet --message "chore: release v$version" -- pyproject.toml uv.lock
    fi
    tag="v$version"
    git tag "$tag"
    # Atomic: a push to main that arrived in the meantime rejects the tag too.
    if ! git push --atomic origin HEAD:refs/heads/main "refs/tags/$tag"; then
        [ "$(main_tip)" != "$head" ] || exit 1
        nothing "main moved on, the run of the newer push releases this one too"
    fi
fi

if ! gh release view "$tag" >/dev/null 2>&1; then
    previous="$(git describe --tags --abbrev=0 "$tag^")"
    git log --no-merges --invert-grep --grep='^chore: release v' --format='- %s (%h)' "$previous..$tag" |
        gh release create "$tag" --verify-tag --title "$tag" --notes-file -
fi
echo "tag=$tag" >>"$GITHUB_OUTPUT"
