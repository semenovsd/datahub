#!/bin/sh
set -eu
conf=/etc/nginx/conf.d/default.conf
challenge='location ^~ /.well-known/acme-challenge/ { root /var/www/acme; }'
if [ "$TLS_MODE" = local ]; then
    echo 'server { listen 80; include /config/routes.conf; }' > "$conf"
    exec nginx -g 'daemon off;'
fi
printf 'server { listen 80; %s location / { return 503; } }\n' "$challenge" > "$conf"
active=
configure_tls() {
    version=$(readlink /tls/current) || return 1
    [ "$version" != "$active" ] || return 0
    cp "$conf" /tmp/nginx.previous
    printf 'server { listen 80; %s location / { return 308 https://$host$request_uri; } }\n' "$challenge" > "$conf"
    printf 'server { listen 443 ssl; ssl_certificate /tls/%s/fullchain.pem; ssl_certificate_key /tls/%s/privkey.pem; include /config/routes.conf; }\n' "$version" "$version" >> "$conf"
    if nginx -t && { [ -z "${pid:-}" ] || nginx -s reload; }; then
        active=$version
    else
        cp /tmp/nginx.previous "$conf"
        return 1
    fi
}
configure_tls || :
nginx -g 'daemon off;' &
pid=$!
trap 'kill -QUIT "$pid"; wait "$pid"; exit 0' TERM INT
while kill -0 "$pid" 2>/dev/null; do
    sleep 15 & wait $!
    configure_tls || echo "Waiting for a usable TLS certificate" >&2
done
wait "$pid"
