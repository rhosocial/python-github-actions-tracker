#!/bin/sh
# docker/init.d/21-pat-dockerfiles.sh
#
# First-boot operational script: register or rotate the second fine-grained PAT
# that scopes vistart/Dockerfiles (the image-building repository), which the
# rhosocial-scoped token from 20-pat.sh cannot reach. Runs after 20-pat.sh;
# a deployment that supplies credentials another way stays a no-op here.
#
# This is deployment data, not image logic. docker-compose.yml mounts
# ./docker/init.d at /docker-entrypoint-init.d and passes these variables from
# docker/stack.env:
#
#   GHAT_BOOTSTRAP_PAT_DOCKERFILES         the token itself
#   GHAT_BOOTSTRAP_PAT_DOCKERFILES_FILE    a file holding the token (preferred)
#   GHAT_BOOTSTRAP_PAT_DOCKERFILES_NAME    credential alias, default `dockerfiles`
#   GHAT_BOOTSTRAP_PROBE_REPO_DOCKERFILES  repo used to verify Actions write
#
# With neither PAT nor PAT_FILE set the script is a no-op.
#
# `credential pat ensure` verifies the token with GitHub before writing: a fresh
# database gets a new row, an existing one is rotated in place (id and repository
# bindings preserved). --token-file / --token-stdin keep the value off the
# process list, and the token is never echoed.
set -eu

name="${GHAT_BOOTSTRAP_PAT_DOCKERFILES_NAME:-dockerfiles}"
probe="${GHAT_BOOTSTRAP_PROBE_REPO_DOCKERFILES:-}"
file="${GHAT_BOOTSTRAP_PAT_DOCKERFILES_FILE:-}"
token="${GHAT_BOOTSTRAP_PAT_DOCKERFILES:-}"

if [ -z "$file" ] && [ -z "$token" ]; then
    echo "github-actions-tracker init: no Dockerfiles PAT configured; leaving credentials untouched"
    exit 0
fi

echo "github-actions-tracker init: ensuring credential pat/$name"
set -- rhosocial-github-actions-tracker credential pat ensure --name "$name"
if [ -n "$probe" ]; then
    set -- "$@" --probe-repo "$probe"
fi

if [ -n "$file" ]; then
    set -- "$@" --token-file "$file"
    "$@"
else
    printf '%s\n' "$token" | "$@" --token-stdin
fi
