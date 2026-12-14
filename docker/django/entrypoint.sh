#!/bin/bash
set -e

# Docker entrypoint for Litigant Portal
# Commands: web-dev, web-prod, test

run_migrations() {
    echo "Running migrations ..."
    manage migrate --noinput
}

run_check_migrations() {
    echo "Checking migrations ..."
    manage migrate --check
}

run_bootstrap_superuser() {
    echo "Bootstrapping superuser ..."
    manage bootstrap_superuser
}

run_sync_corpus() {
    echo "Syncing corpus ..."
    manage sync_corpus --strict
}

run_collectstatic() {
    echo "Collecting static files ..."
    manage collectstatic --noinput --clear
}

run_compilemessages() {
    echo "Compiling translation messages ..."
    manage compilemessages
}

run_dev_server() {
    echo "Starting Tailwind watcher and development server..."
    /tmp/tailwindcss \
        -i /app/litigant_portal/app/src/main.css \
        -o /app/litigant_portal/app/static/css/main.built.css \
        --watch=always & manage runserver 0.0.0.0:8000
}

run_prod_server() {
    # Django handles the proxy's HTTPS and client address headers.
    exec uvicorn litigant_portal.asgi:application \
        --host 0.0.0.0 --port 8000 \
        --lifespan off --ws none \
        --no-proxy-headers \
        --timeout-graceful-shutdown 45
}

case "$1" in
    web-dev)
        echo "Starting development server ..."
        run_compilemessages
        run_collectstatic
        run_migrations
        run_sync_corpus
        run_bootstrap_superuser
        run_dev_server
        ;;

    web-prod)
        # Static files, migrations, corpus sync and the superuser are deploy
        # steps, so several pods can start at once. The check is read-only
        # and stops a pod from serving an unmigrated database.
        run_compilemessages
        run_check_migrations
        run_prod_server
        ;;

    test)
        /tmp/tailwindcss \
            -i /app/litigant_portal/app/src/main.css \
            -o /app/litigant_portal/app/static/css/main.built.css \
            --minify
        run_collectstatic
        exec tox "${@:2}"
        ;;

    *)
        exec "$@"
        ;;
esac
