FROM golang:1.27.5-bookworm AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY *.go ./
RUN CGO_ENABLED=1 go build -mod=readonly -trimpath -ldflags="-s -w" -o /whatsapp .

FROM debian:bookworm-slim
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --from=build /whatsapp /usr/local/bin/whatsapp
RUN mkdir -p /run/datahub-wa /var/lib/datahub/whatsapp && \
    chown 10001:10001 /run/datahub-wa /var/lib/datahub/whatsapp && \
    chmod 700 /run/datahub-wa /var/lib/datahub/whatsapp
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/whatsapp"]
