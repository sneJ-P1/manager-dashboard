FROM ghcr.io/restic/restic:0.20.0 AS restic

FROM docker.io/library/postgres:16.16-alpine

RUN apk add --no-cache bash
COPY --from=restic /usr/bin/restic /usr/local/bin/restic
COPY infra/backup/backup.sh /usr/local/bin/manager-dashboard-backup
RUN chmod 0755 /usr/local/bin/manager-dashboard-backup \
    && mkdir -m 0700 /run/manager-dashboard-secrets \
    && touch /run/manager-dashboard-secrets/restic-password

ENTRYPOINT ["/usr/local/bin/manager-dashboard-backup"]
CMD ["run"]
