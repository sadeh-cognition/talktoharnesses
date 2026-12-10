#!/usr/bin/env bash
# Entrypoint of the tth-proxy container (deploy/proxy.Dockerfile).
#
# Started as root, it adopts the host user's identity and drops privileges:
#   HOST_UID / HOST_GID (default 1000) own the mounted projects and credential
#     files; images the proxy builds embed the same ids, so what agents write in
#     a project stays the host user's. An existing GID or UID is reused.
#   The Docker socket's group is added, so that user can drive the daemon.
#   TTH_HOME (default /home/tth) is the user's writable home (docker/buildx state).
#   The data directories (those of TTH_DB_PATH and TTH_LOG_FILE, TTH_SANDBOX_STATE_DIR,
#   TTH_SECRETS_DIR and TTH_LOGIN_DIR, which keeps the logins made through the API;
#   the image puts them under /var/lib/tth, and a blank value keeps that default)
#   are created and handed to that user.
# Started as another user (docker run --user), it skips that setup and runs as is.
# Either way, serve and manage generate a random key once into
# $TTH_SECRETS_DIR/<variable name> unless TTH_SECRET_KEY(_FILE) or
# TALKTOHARNESSES_JWT_SIGNING_KEY(_FILE) is set (blank counts as unset, as in
# host/settings.py). The settings find it there (docker exec sessions too), so
# tokens survive restarts; they refuse to fall back to the local development keys.
#
# Subcommands, run as that user from /app:
#   serve [UVICORN ARGS]  (default) refuse to start unless every TTH_SANDBOX_MOUNT_ROOTS
#                         entry exists, migrate, write the API token of
#                         $TTH_TOKEN_USERNAME (default agentbahn) to $TTH_TOKEN_OUTPUT_FILE
#                         when set, then serve on 0.0.0.0:$TTH_PORT (default 8010)
#   images [KIND ...]     build tth-<kind> (default all) and the gateway image, tagged
#                         $TTH_SANDBOX_IMAGE_TAG (default latest)
#   manage ARGS...        python host/manage.py ARGS
#   anything else         runs as a command
set -euo pipefail

APP=/app

fail() {
    echo "tth-proxy: $*" >&2
    exit 1
}

docker_socket() {
    local host=${DOCKER_HOST:-unix:///var/run/docker.sock}
    [[ $host == unix://* ]] || return 0
    echo "${host#unix://}"
}

# A data directory is handed over recursively, so it must be the proxy's own: not
# / or a system directory (TTH_LOG_FILE=/var/log/tth.log would chown /var/log),
# and not one holding a project root.
dedicated() {
    local variable=$1 dir root roots
    dir=$(realpath -m "$2")
    case $dir in
    / | /app | /app/* | /bin | /boot | /dev | /dev/* | /etc | /etc/* | /home | /lib | /lib32 | \
        /lib64 | /libx32 | /media | /mnt | /opt | /proc | /proc/* | /root | /run | /sbin | \
        /srv | /sys | /sys/* | /tmp | /usr | /usr/* | /var | /var/backups | /var/cache | \
        /var/lib | /var/local | /var/lock | /var/log | /var/mail | /var/opt | /var/run | \
        /var/spool | /var/tmp)
        fail "$variable must be in a directory of its own, not $dir: the entrypoint hands" \
            "that directory to HOST_UID, recursively"
        ;;
    esac
    IFS=: read -ra roots <<<"${TTH_SANDBOX_MOUNT_ROOTS:-}"
    for root in "${roots[@]}"; do
        [[ -z $root ]] && continue
        root=$(realpath -m "$root")
        if [[ $root == "$dir" || $root == "$dir"/* ]]; then
            fail "$variable must be in a directory of its own, not $dir, which holds the" \
                "project root $root"
        fi
    done
}

# Hand a directory to the service user; recursively only when it is not theirs yet.
# One that cannot change (a read-only mount such as /run/secrets) stays as it is:
# what the server must write there then fails with its own message.
own() {
    local variable=$1 dir=$2 owner=$3
    dedicated "$variable" "$dir"
    mkdir -p "$dir" 2>/dev/null || [[ -d $dir ]] || fail "$variable: cannot create $dir"
    if [[ $(stat -c %u:%g "$dir") != "$owner" ]] && ! chown -R "$owner" "$dir" 2>/dev/null; then
        echo "tth-proxy: warning: cannot hand $dir ($variable) to $owner; leaving it as is" >&2
    fi
}

# The image's data layout; a blank variable keeps its default, since Compose
# files pass optional values as KEY: ${KEY:-}. Exported for host/settings.py.
data_defaults() {
    : "${TTH_DB_PATH:=/var/lib/tth/db/db.sqlite3}"
    : "${TTH_SANDBOX_STATE_DIR:=/var/lib/tth/sandboxes}"
    : "${TTH_LOG_FILE:=/var/lib/tth/log/backend.log}"
    : "${TTH_SECRETS_DIR:=/var/lib/tth/secrets}"
    : "${TTH_LOGIN_DIR:=/var/lib/tth/logins}"
    export TTH_DB_PATH TTH_SANDBOX_STATE_DIR TTH_LOG_FILE TTH_SECRETS_DIR TTH_LOGIN_DIR
}

# A random key in $TTH_SECRETS_DIR/$1, unless the variable $1 or its _FILE form is
# set to something other than blanks. Runs as the service user, who owns the file.
generate_secret() {
    local name=$1 file_name="${1}_FILE" path="$TTH_SECRETS_DIR/$1"
    local value=${!name:-} file=${!file_name:-}
    if [[ -n ${value//[[:space:]]/} || -n ${file//[[:space:]]/} || -s $path ]]; then
        return 0
    fi
    if ! mkdir -p -m 0700 "$TTH_SECRETS_DIR" 2>/dev/null || [[ ! -w $TTH_SECRETS_DIR ]]; then
        fail "user $(id -u) cannot write $TTH_SECRETS_DIR to generate $name; set $name or" \
            "${name}_FILE, or start the container as root so the entrypoint prepares it"
    fi
    (umask 077 && python -c 'import secrets; print(secrets.token_urlsafe(48))' >"$path")
}

generate_secrets() {
    generate_secret TTH_SECRET_KEY
    generate_secret TALKTOHARNESSES_JWT_SIGNING_KEY
}

setup_as_root() {
    local uid=${HOST_UID:-1000} gid=${HOST_GID:-1000}
    [[ $uid =~ ^[0-9]+$ && $gid =~ ^[0-9]+$ ]] || fail "HOST_UID and HOST_GID must be numeric ids"
    [[ $uid != 0 ]] || fail "HOST_UID must be the host user that owns the projects, not root"

    local socket groups=$gid
    socket=$(docker_socket)
    if [[ -n $socket ]]; then
        [[ -S $socket ]] ||
            fail "no Docker socket at $socket; mount it: -v /var/run/docker.sock:$socket"
        groups="$gid,$(stat -c %g "$socket")"
    fi

    getent group "$gid" >/dev/null || groupadd --gid "$gid" tth
    local home=${TTH_HOME:-/home/tth} user
    user=$(getent passwd "$uid" | cut -d: -f1 || true)
    if [[ -z $user ]]; then
        useradd --uid "$uid" --gid "$gid" --home-dir "$home" --no-create-home \
            --shell /bin/bash tth
        user=tth
    fi
    mkdir -p "$home"
    chown "$uid:$gid" "$home"
    chmod 0700 "$home"

    local owner="$uid:$gid" dir
    own TTH_DB_PATH "$(dirname "$TTH_DB_PATH")" "$owner"
    own TTH_SANDBOX_STATE_DIR "$TTH_SANDBOX_STATE_DIR" "$owner"
    own TTH_LOG_FILE "$(dirname "$TTH_LOG_FILE")" "$owner"
    own TTH_SECRETS_DIR "$TTH_SECRETS_DIR" "$owner"
    own TTH_LOGIN_DIR "$TTH_LOGIN_DIR" "$owner"
    if [[ -n ${TTH_TOKEN_OUTPUT_FILE:-} ]]; then
        dir=$(dirname "$TTH_TOKEN_OUTPUT_FILE")
        dedicated TTH_TOKEN_OUTPUT_FILE "$dir"
        mkdir -p "$dir"
        chown "$owner" "$dir"
    fi
    chmod 0700 "$TTH_SECRETS_DIR" "$TTH_LOGIN_DIR" 2>/dev/null || true

    local drop=(setpriv "--reuid=$uid" "--regid=$gid" "--groups=$groups" --)
    local identity=(env "HOME=$home" "USER=$user" "LOGNAME=$user")
    if [[ -n $socket ]] && ! "${drop[@]}" "${identity[@]}" docker version >/dev/null 2>&1; then
        fail "user $uid cannot reach the Docker daemon through $socket" \
            "(owner $(stat -c %u:%g "$socket"), mode $(stat -c %a "$socket"))"
    fi
    exec "${drop[@]}" "${identity[@]}" "$0" "$@"
}

check_mount_roots() {
    [[ -n ${TTH_SANDBOX_MOUNT_ROOTS:-} ]] ||
        fail "set TTH_SANDBOX_MOUNT_ROOTS to the project directories, mounted at the same paths"
    local roots root
    IFS=: read -ra roots <<<"$TTH_SANDBOX_MOUNT_ROOTS"
    for root in "${roots[@]}"; do
        [[ -z $root ]] && continue
        [[ -d $root ]] || fail "TTH_SANDBOX_MOUNT_ROOTS entry $root does not exist in the" \
            "container; mount it at the same path: -v $root:$root"
    done
}

run() {
    cd "$APP"
    local command=${1:-serve}
    [[ $# -gt 0 ]] && shift
    case $command in
    serve)
        check_mount_roots
        generate_secrets
        python host/manage.py migrate --noinput
        if [[ -n ${TTH_TOKEN_OUTPUT_FILE:-} ]]; then
            # The token's user may sign harness kinds in and out through the API
            # unless TTH_PROVIDER_LOGINS=0, which leaves its permissions as they are.
            local grant=()
            [[ ${TTH_PROVIDER_LOGINS:-1} == 0 ]] || grant=(--allow-provider-logins)
            python host/manage.py talktoharnesses_issue_token \
                --username "${TTH_TOKEN_USERNAME:-agentbahn}" \
                --output-file "$TTH_TOKEN_OUTPUT_FILE" "${grant[@]}"
        fi
        exec uvicorn host.asgi:application --host 0.0.0.0 --port "${TTH_PORT:-8010}" "$@"
        ;;
    images)
        exec deploy/build-splits.sh "${TTH_SANDBOX_IMAGE_TAG:-latest}" "$@"
        ;;
    manage)
        generate_secrets
        exec python host/manage.py "$@"
        ;;
    *)
        exec "$command" "$@"
        ;;
    esac
}

data_defaults
if [[ $(id -u) == 0 ]]; then
    setup_as_root "$@"
fi
run "$@"
