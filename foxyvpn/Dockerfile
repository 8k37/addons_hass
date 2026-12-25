ARG BUILD_FROM
FROM golang:1.25-alpine AS builder

# BUILD_ARCH задаётся сборщиком Home Assistant
ARG BUILD_ARCH
# Коммит UjuiUjuMandan/firefox-vpn-client (пиннем для воспроизводимости)
ARG FOXY_REF

RUN set -eux; \
    apk add --no-cache git; \
    git clone --depth 1 https://github.com/UjuiUjuMandan/firefox-vpn-client /src; \
    cd /src; \
    git fetch --depth 1 origin "${FOXY_REF}"; \
    git checkout --detach FETCH_HEAD; \
    case "${BUILD_ARCH}" in \
      amd64)   GOARCH=amd64 GOARM="" ;; \
      aarch64) GOARCH=arm64 GOARM="" ;; \
      armv7)   GOARCH=arm GOARM=7 ;; \
      armhf)   GOARCH=arm GOARM=6 ;; \
      i386)    GOARCH=386 GOARM="" ;; \
      *) echo "Unsupported architecture: ${BUILD_ARCH}"; exit 1 ;; \
    esac; \
    export GOARCH; \
    export CGO_ENABLED=0; \
    go build -trimpath -ldflags="-s -w" -o /out/fox-proxy ./cmd/proxy-demo

FROM $BUILD_FROM

# script (util-linux) — pseudo-tty для неинтерактивного FxA-логина:
# пароль читается через term.ReadPassword, которому нужен терминал
RUN apk add --no-cache ca-certificates tzdata util-linux

COPY --from=builder /out/fox-proxy /usr/local/bin/fox-proxy

COPY rootfs /

RUN chmod +x /etc/s6-overlay/s6-rc.d/foxyvpn/run /etc/s6-overlay/s6-rc.d/foxyvpn/finish
