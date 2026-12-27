FROM certbot/certbot:latest
COPY --chmod=755 certbot/entrypoint.sh /usr/local/bin/datahub-entrypoint
ENTRYPOINT ["/usr/local/bin/datahub-entrypoint"]
