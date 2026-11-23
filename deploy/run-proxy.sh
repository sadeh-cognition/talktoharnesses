#!/usr/bin/env bash
# Run the proxy image on this machine, serving http://127.0.0.1:$TTH_PORT/api/v1/.
#
#   deploy/run-proxy.sh [start]  build tth-proxy:$TAG from this tree and (re)start the
#                                container when its image or its run settings changed
#   deploy/run-proxy.sh stop     stop it gracefully: turns in flight keep running in
#                                their sandboxes for the next start to reattach to
#   deploy/run-proxy.sh logs     follow its output
#
# It mounts what deploy/README.md ("Running the proxy in a container") lists: the
# Docker socket, each TTH_SANDBOX_MOUNT_ROOTS entry and the directory of every
# harness login found (at their own paths), and TTH_DATA_DIR at /var/lib/tth. API
# key variables are passed on; a key wins over the login.
#
# The env file host/settings.py reads (TTH_ENV_FILE, else AGENTBAHN_ENV_FILE, else
# ~/.config/agentbahn/env, else .env here) is read first, without overriding this
# shell, and mounted for the proxy to load the same way. The image's own layout
# (TTH_DB_PATH and the other data paths, a blank TTH_DATABASE_URL: the image has
# no PostgreSQL driver, TTH_DEBUG=0) and telemetry (off: the image has no
# OpenTelemetry SDK) win over the file.
#
# The first start with an empty TTH_DATA_DIR takes over the state of the proxy that
# ran on the host before: it copies its database (TTH_DB_PATH, else host/db.sqlite3)
# and removes the scope containers and networks its sandbox state directory
# (TTH_SANDBOX_STATE_DIR, else ~/.local/state/talktoharnesses/sandboxes) names; their
# volumes stay, so sessions resume in the same scopes.
#
# Environment (all optional):
#   TAG                      image tag (dev)
#   TTH_CONTAINER            container and host name (tth); the proxy names its
#                            worker after the host name, so a recreated container
#                            keeps it
#   TTH_GATEWAY_NETWORK      network the proxy and the scope gateways share (tth)
#   TTH_PORT                 loopback port (8010)
#   TTH_DATA_DIR             database, log, keys and sandbox state
#                            ($HOME/.local/state/tth); not in a mount root
#   TTH_SANDBOX_MOUNT_ROOTS  colon-separated project roots ($HOME/dev)
#   TTH_SANDBOX_<KIND>_AUTH_FILE  a login elsewhere than the conventional path
#   TTH_TOKEN_USERNAME       user whose API token is written to
#                            $TTH_DATA_DIR/token/<user> (local)
#   TTH_SECRET_KEY, TALKTOHARNESSES_JWT_SIGNING_KEY (or their _FILE forms)
#                            passed on (a file is mounted at its own path); unset,
#                            the container generates them in $TTH_DATA_DIR/secrets
#   TTH_SANDBOX_IMAGE_TAG, TTH_SCOPE_NAMESPACE, TTH_SANDBOX_PIDS_LIMIT
#                            passed on when set (deploy/README.md)
#   DOCKER_HOST              the daemon's Unix socket (else the current Docker
#                            context's, else /var/run/docker.sock)
set -euo pipefail
cd "$(dirname "$0")/.."
repo=$PWD

fail() {
    echo "run-proxy: $*" >&2
    exit 1
}

# host/settings.py's choice of env file.
env_file() {
    local override=${TTH_ENV_FILE:-${AGENTBAHN_ENV_FILE:-}}
    if [[ -n $override ]]; then
        override=${override/#\~/$HOME}
        [[ -f $override ]] && realpath "$override"
        return 0
    fi
    if [[ -f $HOME/.config/agentbahn/env ]]; then
        realpath "$HOME/.config/agentbahn/env"
    elif [[ -f $repo/.env ]]; then
        echo "$repo/.env"
    fi
}

# KEY=VALUE lines as python-dotenv reads them (export prefix, quotes, comments);
# variables already set win.
load_env_file() {
    local line key value
    while IFS= read -r line || [[ -n $line ]]; do
        line=${line#"${line%%[![:space:]]*}"}
        [[ -z $line || $line == \#* ]] && continue
        line=${line#export }
        [[ $line == *=* ]] || continue
        key=${line%%=*}
        key=${key%"${key##*[![:space:]]}"}
        [[ $key =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
        [[ -n ${!key+set} ]] && continue
        value=${line#*=}
        value=${value#"${value%%[![:space:]]*}"}
        if [[ $value =~ ^\"(.*)\"([[:space:]]*#.*)?[[:space:]]*$ || $value =~ ^\'(.*)\'([[:space:]]*#.*)?[[:space:]]*$ ]]; then
            value=${BASH_REMATCH[1]}
        else
            value=${value%%[[:space:]]#*}
            value=${value%"${value##*[![:space:]]}"}
        fi
        export "$key=$value"
    done <"$1"
}

env=$(env_file)
if [[ -n $env ]]; then
    load_env_file "$env"
fi

tag=${TAG:-dev}
image=tth-proxy:$tag
name=${TTH_CONTAINER:-tth}
network=${TTH_GATEWAY_NETWORK:-tth}
port=${TTH_PORT:-8010}
data=${TTH_DATA_DIR:-$HOME/.local/state/tth}
roots=${TTH_SANDBOX_MOUNT_ROOTS:-$HOME/dev}
user=${TTH_TOKEN_USERNAME:-local}
url=http://127.0.0.1:$port/api/v1/

case ${1:-start} in
start) ;;
stop)
    docker stop --time 45 "$name" >/dev/null
    echo "Stopped $name."
    exit 0
    ;;
logs) exec docker logs -f "$name" ;;
*)
    echo "usage: $0 [start|stop|logs]" >&2
    exit 2
    ;;
esac

docker_host=${DOCKER_HOST:-$(docker context inspect -f '{{.Endpoints.docker.Host}}' 2>/dev/null || true)}
docker_host=${docker_host:-unix:///var/run/docker.sock}
[[ $docker_host == unix://* ]] ||
    fail "the proxy container drives the daemon through its Unix socket, not $docker_host"
socket=${docker_host#unix://}
[[ -S $socket ]] || fail "no Docker socket at $socket"

# Everything the container needs is checked before a running one is touched.
data=$(realpath -m "$data")
IFS=: read -ra root_list <<<"$roots"
for root in "${root_list[@]}"; do
    [[ -n $root ]] || continue
    [[ -d $root ]] || fail "TTH_SANDBOX_MOUNT_ROOTS entry does not exist: $root"
    real=$(realpath "$root")
    if [[ $data == "$real" || $data == "$real"/* || $real == "$data"/* ]]; then
        # A sandbox mounting it would reach the proxy's database and keys.
        fail "TTH_DATA_DIR ($data) must lie outside the mount root $root"
    fi
done

# Without the default provenance attestation, whose timestamps give every build
# a new image id, an unchanged tree keeps its image and the container keeps running.
TAG=$tag BUILDX_NO_DEFAULT_ATTESTATIONS=1 docker buildx bake --load proxy
image_id=$(docker image inspect -f '{{.Id}}' "$image")

args=(-v "$socket:/var/run/docker.sock" -v "$data:/var/lib/tth")
# Values passed by name stay out of the arguments; they change the fingerprint only.
values=()
declare -A mounted=()
mount_dir() {
    [[ -n ${mounted[$1]:-} ]] && return 0
    mounted[$1]=1
    args+=(-v "$1:$1")
}
pass() {
    args+=(-e "$1")
    values+=("$1=${!1}")
}
for root in "${root_list[@]}"; do
    [[ -n $root ]] && mount_dir "$root"
done

# One line per kind: kind|auth file variable|login under $HOME|API key variables
table=$(docker run --rm --entrypoint python "$image" -m talktoharnesses.remote.credential_table)
[[ -n $table ]] || fail "$image printed no credential table"
logins=()
while IFS='|' read -r kind variable login keys; do
    auth=${!variable:-$HOME/$login}
    if [[ -f $auth ]]; then
        # The directory, not the file: the gateway rotates the login in place.
        mount_dir "$(dirname "$auth")"
        args+=(-e "$variable=$auth")
        logins+=("$kind")
    fi
    IFS=, read -ra key_list <<<"$keys"
    for key in "${key_list[@]}"; do
        if [[ -n ${!key:-} ]]; then
            pass "$key"
        fi
    done
done <<<"$table"
for variable in TTH_SECRET_KEY TALKTOHARNESSES_JWT_SIGNING_KEY; do
    file_variable=${variable}_FILE
    if [[ -n ${!file_variable:-} ]]; then
        file=${!file_variable}
        file=$(realpath -m "${file/#\~/$HOME}")
        [[ -f $file ]] || fail "$file_variable names no file: ${!file_variable}"
        args+=(-v "$file:$file:ro" -e "$file_variable=$file")
        values+=("$file_variable=$(sha256sum <"$file")")
    elif [[ -n ${!variable:-} ]]; then
        pass "$variable"
    fi
done
for variable in TTH_SANDBOX_IMAGE_TAG TTH_SCOPE_NAMESPACE TTH_SANDBOX_PIDS_LIMIT; do
    if [[ -n ${!variable:-} ]]; then
        args+=(-e "$variable=${!variable}")
    fi
done
if [[ -n $env ]]; then
    args+=(-v "$env:/etc/tth/env:ro" -e TTH_ENV_FILE=/etc/tth/env)
    values+=("env=$(sha256sum <"$env")")
fi
args+=(
    # The socket's path in the container, over a DOCKER_HOST the env file may set.
    -e DOCKER_HOST=unix:///var/run/docker.sock
    -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)"
    -e TTH_SANDBOX_MOUNT_ROOTS="$roots"
    -e TTH_GATEWAY_NETWORK="$network"
    -e TTH_ALLOWED_HOSTS="$name,localhost,127.0.0.1"
    -e TTH_TOKEN_USERNAME="$user"
    -e TTH_TOKEN_OUTPUT_FILE="/var/lib/tth/token/$user"
)
# host.docker.internal names this machine: the MCP relay sends loopback servers
# there, since in the container 127.0.0.1 is the container itself.
run=(
    --name "$name" --hostname "$name" --network "$network"
    --restart unless-stopped
    -p "127.0.0.1:$port:8010"
    --add-host host.docker.internal:host-gateway
    "${args[@]}"
)
fingerprint=$(printf '%s\0' "$image_id" "${run[@]}" "${values[@]}" | sha256sum | cut -c1-32)

current=$(docker inspect -f '{{.State.Running}} {{index .Config.Labels "tth.run"}}' "$name" 2>/dev/null || true)
if [[ $current == "true $fingerprint" ]]; then
    echo "The proxy already runs this image with these settings: $url"
    exit 0
fi
if [[ -n $current ]]; then
    # Gracefully, so shutdown releases the worker lease and leaves the turns in
    # flight running in their sandboxes; the new container reattaches to them.
    docker stop --time 45 "$name" >/dev/null
    docker rm "$name" >/dev/null
elif curl --fail --silent --max-time 1 "${url}health" >/dev/null; then
    fail "something else already serves $url; stop it first (make backend used to run" \
        "the proxy on the host)"
fi

mkdir -p "$data"
docker network inspect "$network" >/dev/null 2>&1 || docker network create "$network" >/dev/null

# The first start takes over the state of the proxy that ran on the host.
if [[ ! -e $data/db/db.sqlite3 ]]; then
    legacy_db=${TTH_DB_PATH:-$repo/host/db.sqlite3}
    legacy_db=${legacy_db/#\~/$HOME}
    if [[ -n ${TTH_DATABASE_URL:-} ]]; then
        echo "  TTH_DATABASE_URL is set, so the host proxy keeps its data in PostgreSQL;"
        echo "  the container uses its own SQLite file and starts from $legacy_db"
        echo "  if it exists, which may be older than the PostgreSQL data."
    fi
    if [[ -f $legacy_db ]]; then
        echo "Copying the host proxy's database $legacy_db into $data/db ..."
        mkdir -p "$data/db"
        docker run --rm --entrypoint python --user "$(id -u):$(id -g)" \
            -v "$(dirname "$(realpath "$legacy_db")"):/legacy" -v "$data/db:/data" "$image" -c '
import sqlite3, sys
source = sqlite3.connect("/legacy/" + sys.argv[1])
target = sqlite3.connect("/data/db.sqlite3.part")
source.backup(target)
target.close()
' "$(basename "$legacy_db")"
        mv "$data/db/db.sqlite3.part" "$data/db/db.sqlite3"
        if [[ -z ${TALKTOHARNESSES_JWT_SIGNING_KEY:-}${TALKTOHARNESSES_JWT_SIGNING_KEY_FILE:-} ]]; then
            echo "  Tokens the host proxy issued were signed with its development key and no"
            echo "  longer verify. Reissue a client's token, for example Agentbahn's:"
            echo "    docker exec $name /app/deploy/proxy-entrypoint.sh manage \\"
            echo "      talktoharnesses_issue_token --username agentbahn \\"
            echo "      --output-file /var/lib/tth/token/agentbahn"
        fi
    fi
    legacy_state=${TTH_SANDBOX_STATE_DIR:-$HOME/.local/state/talktoharnesses/sandboxes}
    legacy_state=$(realpath -m "${legacy_state/#\~/$HOME}")
    if [[ -d $legacy_state && $legacy_state != "$data/sandboxes" ]]; then
        removed=0
        for scope in "$legacy_state"/tth-scope-*; do
            [[ -d $scope && ! -L $scope ]] || continue
            label=tth.sandbox=$(basename "$scope")
            mapfile -t containers < <(docker ps -aq --filter "label=$label")
            if ((${#containers[@]})); then
                docker rm -f "${containers[@]}" >/dev/null
            fi
            mapfile -t networks < <(docker network ls -q --filter "label=$label")
            if ((${#networks[@]})); then
                docker network rm "${networks[@]}" >/dev/null
            fi
            removed=$((removed + 1))
        done
        if ((removed)); then
            echo "Removed the containers of $removed scopes the host proxy left; their volumes"
            echo "  stay. Its state directory $legacy_state can be deleted."
        fi
    fi
fi

docker run -d "${run[@]}" --label "tth.run=$fingerprint" "$image" >/dev/null

for _ in $(seq 180); do
    if curl --fail --silent --max-time 1 "${url}health" >/dev/null; then
        echo "The proxy serves $url"
        echo "  API token: $data/token/$user"
        echo "  logins:    ${logins[*]:-none (log in with a harness CLI, then run this again)}"
        echo "  env file:  ${env:-none}"
        echo "  logs:      $0 logs"
        exit 0
    fi
    if [[ $(docker inspect -f '{{.State.Running}}' "$name") != true ]]; then
        docker logs --tail 40 "$name" >&2
        fail "the proxy container stopped during startup"
    fi
    sleep 1
done
fail "the proxy did not answer ${url}health within 180 seconds; see: $0 logs"
