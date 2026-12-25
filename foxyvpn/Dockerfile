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
    git checkout --detach FETCH_HEAD

# Патч: headless-логин через переменные окружения FOX_PROXY_EMAIL /
# FOX_PROXY_PASSWORD / FOX_PROXY_CODE — без TTY, пароль не попадает в логи
COPY patches/cmd_proxy_demo_main.go /src/cmd/proxy-demo/main.go

# Патч: браузерный User-Agent в Fastly-солвере — без него Fastly отдаёт
# нерешаемую captcha вместо решаемого pow
COPY patches/fastly.go /src/fastly.go

RUN set -eux; \
    cd /src; \
    case "${BUILD_ARCH}" in \
      amd64)   GOARCH=amd64 GOARM="" ;; \
      aarch64) GOARCH=arm64 GOARM="" ;; \
      armv7)   GOARCH=arm GOARM=7 ;; \
      armhf)   GOARCH=arm GOARM=6 ;; \
      i386)    GOARCH=386 GOARM="" ;; \
      *) echo "Unsupported architecture: ${BUILD_ARCH}"; exit 1 ;; \
    esac; \
    export GOARCH GOARM CGO_ENABLED=0; \
    go build -trimpath -ldflags="-s -w" -o /out/fox-proxy ./cmd/proxy-demo

FROM $BUILD_FROM

RUN apk add --no-cache ca-certificates tzdata

COPY --from=builder /out/fox-proxy /usr/local/bin/fox-proxy

COPY rootfs /

RUN chmod +x /etc/s6-overlay/s6-rc.d/foxyvpn/run /etc/s6-overlay/s6-rc.d/foxyvpn/finish
