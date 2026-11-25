#!/usr/bin/env bash
# Pull the sandbox toolbox image straight into the dind daemon: no host-side
# pull, no save/load tarball. Layers are incremental (dind's /var/lib/docker is
# persisted in the sandbox-dind-data volume) and dind selects its native arch
# from the manifest, so arm64 Macs get arm64 layers once the image is multi-arch.
#
# Env:
#   SANDBOX_PULL_ENV_FILE  env file holding SANDBOX_TOOLBOX_IMAGE (default backend/.env,
#                          relative to the repo root)
#   AWS_PROFILE            honoured by `aws` for a private ECR registry; unset = ambient
#                          credential chain
set -euo pipefail
trap 'echo "error: line $LINENO: \`$BASH_COMMAND\` failed (rc=$?)" >&2' ERR

cd "$(dirname "$0")/.."

# backend/.env is the pydantic env file, the single source of truth for the image ref.
readonly ENV_FILE="${SANDBOX_PULL_ENV_FILE:-backend/.env}"
# Private ECR host (standard, FIPS, dual-stack); the region comes from the host so the login
# always matches the registry.
readonly ECR_HOST_RE='^[0-9]{12}\.dkr(\.ecr(-fips)?|-ecr)\.([a-z0-9-]+)\.(amazonaws\.com(\.cn)?|on\.aws)$'
readonly KEY_RE='^[[:space:]]*(export[[:space:]]+)?([^=#[:space:]]+)[[:space:]]*(=(.*))?$'
readonly DQ_RE='^"([^"]*)"[[:space:]]*(#.*)?$'
readonly SQ_RE="^'([^']*)'[[:space:]]*(#.*)?\$"
readonly BOM=$'\357\273\277'

trim() {
  local s="$1"
  s="${s#"${s%%[![:space:]]*}"}"
  s="${s%"${s##*[![:space:]]}"}"
  printf '%s' "$s"
}

# pydantic-settings matches env file keys case-insensitively.
is_image_key() {
  local rc=0 was=0
  shopt -q nocasematch && was=1
  shopt -s nocasematch
  [[ "$1" == SANDBOX_TOOLBOX_IMAGE ]] || rc=1
  (( was )) || shopt -u nocasematch
  return "$rc"
}

# Reads the ref the way python-dotenv (pydantic-settings' loader) does for the shapes an image
# ref takes: leading BOM, optional `export`, any key case, last line wins (a bare `KEY` clears
# it), ` # comment` cut from an unquoted value, a quoted value kept verbatim and ignored when
# followed by anything but a comment. Escapes inside quotes are not handled.
read_image() {
  local line key raw trimmed value="" first=1
  [[ -e "$ENV_FILE" ]] || return 0
  if [[ ! -f "$ENV_FILE" || ! -r "$ENV_FILE" ]]; then
    echo "error: $ENV_FILE is not a readable file (set SANDBOX_PULL_ENV_FILE)" >&2
    return 1
  fi
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ -n "$first" ]]; then
      line="${line#"$BOM"}"
      first=""
    fi
    [[ "$line" =~ $KEY_RE ]] || continue
    key="${BASH_REMATCH[2]}"
    raw="${BASH_REMATCH[4]}"
    is_image_key "$key" || continue
    # Cut the comment before trimming: `KEY= # note` is empty, `KEY=#x` is the value `#x`.
    trimmed="$(trim "$raw")"
    if [[ "$trimmed" == [\"\']* ]]; then
      if [[ "$trimmed" =~ $DQ_RE || "$trimmed" =~ $SQ_RE ]]; then
        value="${BASH_REMATCH[1]}"
      fi
    else
      value="$(trim "${raw%%[[:space:]]#*}")"
    fi
  done < "$ENV_FILE" || return 1
  printf '%s' "$value"
}

IMAGE="$(read_image)"
readonly IMAGE
# The backend may interpolate `${VAR}` (python-dotenv); any `$` is refused so this script never
# pulls a different ref than the backend runs.
if [[ "$IMAGE" == *'$'* ]]; then
  echo "error: SANDBOX_TOOLBOX_IMAGE in $ENV_FILE contains '\$': write the image ref literally" >&2
  exit 1
fi
# The backend keeps spaces inside quotes; no valid image ref has any.
if [[ "$IMAGE" == *[[:space:]]* ]]; then
  echo "error: SANDBOX_TOOLBOX_IMAGE in $ENV_FILE contains whitespace: '$IMAGE'" >&2
  exit 1
fi
# `make fresh` runs this before the operator has picked an image: nothing to pull is not an error.
if [[ -z "$IMAGE" ]]; then
  echo "==> SANDBOX_TOOLBOX_IMAGE is not set in $ENV_FILE, nothing to pull."
  exit 0
fi

# As Docker parses it, a ref has a registry host when the part before the first '/' contains a
# '.' or ':' or is `localhost`. Anything else (name:tag, org/img:tag) is a locally built image
# loaded straight into dind: login/pull would mis-parse the tag as a port, so only inspect it.
readonly REGISTRY="${IMAGE%%/*}"
if [[ "$IMAGE" != */* || ( "$REGISTRY" != *.* && "$REGISTRY" != *:* \
  && "$REGISTRY" != localhost ) ]]; then
  echo "==> $IMAGE is a local image (no registry host), skipping login/pull."
  if ! docker compose exec -T dind docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "error: $IMAGE not found in dind. Build it with" \
      "\`docker build -f agent/Dockerfile -t $IMAGE backend/\`, then load it:" \
      "\`docker save $IMAGE | docker compose exec -T dind docker load\`" >&2
    exit 1
  fi
  echo "==> $IMAGE already present in dind."
  exit 0
fi

if [[ "$REGISTRY" =~ $ECR_HOST_RE ]]; then
  region="${BASH_REMATCH[3]}"
  echo "==> Logging dind into $REGISTRY (region $region, AWS profile: ${AWS_PROFILE:-ambient})"
  aws ecr get-login-password --region "$region" \
    | docker compose exec -T dind docker login --username AWS --password-stdin "$REGISTRY"
fi

echo "==> Pulling $IMAGE"
docker compose exec -T dind docker pull "$IMAGE"
