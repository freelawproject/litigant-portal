#!/bin/bash
set -e

tailwind=(
    /tmp/tailwindcss
    -i /app/litigant_portal/app/src/main.css
    -o /app/litigant_portal/app/static/css/main.built.css
)

logs=(--no-access-log --log-level warning)

run_server() {
    # Only web processes use Django's connection pool.
    export LP_WEB_PROCESS=1
    # Django handles the proxy's HTTPS and client address headers.
    exec uvicorn litigant_portal.asgi:application \
        --host 0.0.0.0 --port 8000 \
        --lifespan off --ws websockets-sansio --ws-max-size 125 \
        --no-proxy-headers \
        --timeout-graceful-shutdown 45 \
        "${logs[@]}" "$@"
}

run_processes() {
    run_server "$@" &
    web=$!
    manage chat_worker &
    worker=$!

    stop_processes() {
        kill -TERM "$web" "$worker" 2>/dev/null || true
        wait "$web" "$worker" 2>/dev/null || true
    }

    trap 'stop_processes; exit 0' TERM INT
    rc=0
    wait -n "$web" "$worker" || rc=$?
    # Losing either child leaves this replica unable to serve its turns.
    stop_processes
    if [[ "$rc" == 0 ]]; then
        rc=1
    fi
    exit "$rc"
}

case "$1" in
    web-dev)
        # Compose mounts the source over the image's compiled assets.
        django-admin compilemessages
        "${tailwind[@]}" --watch=always &
        manage migrate --noinput
        manage sync_corpus --strict
        manage bootstrap_superuser
        if [[ "${DEPLOYMENT_ENV:-}" == dev ]]; then
            logs=(--access-log)
        fi
        run_processes --reload --reload-dir litigant_portal \
            --reload-include '*.html' --reload-include 'email/*.txt'
        ;;

    web-prod)
        # Deployment applies migrations once, before the web pods start.
        if ! manage migrate --check; then
            echo "Migration check failed. Stopping before server startup." >&2
            exit 1
        fi
        run_processes
        ;;

    web-only)
        run_server
        ;;

    test)
        "${tailwind[@]}" --minify
        manage collectstatic --noinput --clear
        exec tox "${@:2}"
        ;;

    *)
        exec "$@"
        ;;
esac
