#!/bin/sh
# Starts the backend in production (the DigitalOcean droplet's compose.yaml, and render.yaml).
# Daphne is an ASGI server, so the same process serves the API and the WebSockets under /ws/
# (V2-011 calls, V2-047 admin monitor). gunicorn with config.wsgi could not serve WebSockets.
set -e

python manage.py migrate --noinput
python manage.py collectstatic --noinput
# --proxy-headers: behind nginx, take the client's address from X-Forwarded-For.
exec daphne \
  --bind 0.0.0.0 \
  --port "${PORT:-10000}" \
  --proxy-headers \
  config.asgi:application
