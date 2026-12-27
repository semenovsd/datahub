FROM rabbitmq:4-alpine
COPY --chmod=755 rabbitmq/entrypoint.sh /usr/local/bin/datahub-entrypoint
ENTRYPOINT ["/usr/local/bin/datahub-entrypoint"]
CMD ["rabbitmq-server"]
