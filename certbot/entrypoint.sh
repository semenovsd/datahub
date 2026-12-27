#!/bin/sh
set -eu
: "${ACME_EMAIL:?Set ACME_EMAIL to receive certificate notices}"
: "${DOMAIN:?Set DOMAIN for ACME}"
umask 077
while :; do
    if certbot certonly --webroot -w /var/www/acme --non-interactive --agree-tos -m "$ACME_EMAIL" -d "$DOMAIN" --keep-until-expiring; then
        src=/etc/letsencrypt/live/$DOMAIN
        version=$(sha256sum "$src/fullchain.pem" | cut -d' ' -f1)
        if [ ! -d "/tls/$version" ]; then
            stage=$(mktemp -d /tls/stage.XXXXXX)
            cp -L "$src/fullchain.pem" "$src/privkey.pem" "$stage/"
            mv "$stage" "/tls/$version"
        fi
        python -c 'import os,sys; from pathlib import Path; p=Path("/tls/next"); p.unlink(missing_ok=True); p.symlink_to(sys.argv[1]); os.replace(p,"/tls/current")' "$version"
        sleep 43200
    else
        sleep 300
    fi
done
