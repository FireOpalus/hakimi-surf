#!/usr/bin/env bash
set -euo pipefail

# git archive stops at gitlinks. Export the commit each parent recorded, even
# when a developer has checked out a different (or dirty) module working tree.
export_tree() {
    local repo=$1 revision=$2 destination=$3 root_link=${4:-} entry header path pin child
    mkdir -p "$destination"
    if [[ -z "$root_link" ]]; then
        # Exclude ordinary files and the empty directory Git emits for a gitlink.
        git -C "$repo" archive "$revision" -- . ':(exclude,literal)clients/sanctuary' |
            tar -x -C "$destination"
    else
        git -C "$repo" archive "$revision" | tar -x -C "$destination"
    fi
    while IFS= read -r -d '' entry; do
        header=${entry%%$'\t'*}
        [[ $header == '160000 commit '* ]] || continue
        pin=${header##* }
        path=${entry#*$'\t'}
        if [[ -z "$root_link" && ( "$path" == clients/sanctuary || "$path" == clients/sanctuary/* ) ]]; then
            continue
        fi
        child="$repo/$path"
        if [[ ! -e "$child/.git" ]] || ! git -C "$child" cat-file -e "$pin^{commit}" 2>/dev/null; then
            # Initialize only this server-side root, including missing grandchildren.
            git --literal-pathspecs submodule update --init --recursive -- "${root_link:-$path}" >&2
        fi
        export_tree "$child" "$pin" "$destination/$path" "${root_link:-$path}"
    done < <(git -C "$repo" ls-tree -rz "$revision")
}

revision=$(git rev-parse --verify --end-of-options "${1:?expected a Git revision}^{commit}")
context=${2:-.}
context=${context%/}
context=${context#./}
case "$context" in
    .) ;;
    clients) exec git archive --format=tar "$revision:clients" -- . ':(exclude,literal)sanctuary' ;;
    clients/sanctuary|clients/sanctuary/*)
        echo 'clients/sanctuary is a Mac-only checkout' >&2
        exit 1 ;;
    ''|/*|*//*|..|../*|*/..|*/../*|./*|*/.|*/./*)
        echo 'expected a canonical server build context' >&2
        exit 1 ;;
    *) exec git archive --format=tar "$revision:$context" ;;
esac
staging=$(mktemp -d)
trap 'rm -r -- "$staging"' EXIT
export_tree . "$revision" "$staging"
if [[ -f "$staging/scripts/platform_checkout.py" ]]; then
    PYTHONDONTWRITEBYTECODE=1 python3 "$staging/scripts/platform_checkout.py" check
fi
tar -c -C "$staging" .
