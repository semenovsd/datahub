FROM nginx:stable-alpine
COPY nginx/routes.conf /config/routes.conf
COPY --chmod=755 nginx/entrypoint.sh /usr/local/bin/datahub-entrypoint
ENTRYPOINT ["/usr/local/bin/datahub-entrypoint"]
