#!/bin/sh
set -eu
umask 077
file=/run/gatehouse/db-password
if [ ! -s "$file" ]; then
    head -c 48 /dev/urandom | base64 > "$file.tmp"
    chown 10001:10001 "$file.tmp"
    chmod 0400 "$file.tmp"
    mv "$file.tmp" "$file"
fi
export GATEHOUSE_BOOTSTRAP_PASSWORD="$(cat "$file")"
export POSTGRES_PASSWORD="$(head -c 48 /dev/urandom | base64)"
exec docker-entrypoint.sh postgres
