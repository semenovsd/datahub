FROM postgres:17
COPY --chmod=755 postgres/entrypoint.sh /usr/local/bin/datahub-entrypoint
ENTRYPOINT ["/usr/local/bin/datahub-entrypoint"]
CMD ["postgres"]
