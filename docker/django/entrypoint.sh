#!/bin/bash
set -e

tailwind=(
    /tmp/tailwindcss
    -i /app/litigant_portal/app/src/main.css
    -o /app/litigant_portal/app/static/css/main.built.css
)

run_server() {
    # Django handles the proxy's HTTPS and client address headers.
    # The access log would include questions submitted via /chat/?q=.
    exec uvicorn litigant_portal.asgi:application \
        --host 0.0.0.0 --port 8000 \
        --lifespan off --ws none \
        --no-proxy-headers \
        --no-access-log \
        --timeout-graceful-shutdown 45 \
        "$@"
}

case "$1" in
    web-dev)
        # Compose mounts the source over the image's compiled assets.
        django-admin compilemessages
        "${tailwind[@]}" --watch=always &
        manage migrate --noinput
        manage sync_corpus --strict
        manage bootstrap_superuser
        run_server --reload --reload-dir litigant_portal \
            --reload-include '*.html' --reload-include 'email/*.txt'
        ;;

    web-prod)
        # Deployment applies migrations once, before the web pods start.
        if ! manage migrate --check; then
            echo "Migration check failed. Stopping before server startup." >&2
            exit 1
        fi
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
