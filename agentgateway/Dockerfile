ARG BUILD_FROM
FROM $BUILD_FROM

# BUILD_ARCH задаётся сборщиком Home Assistant (amd64 / aarch64)
ARG BUILD_ARCH
ARG AGENTGATEWAY_VERSION

RUN set -eux; \
    apk add --no-cache ca-certificates curl tzdata jq python3; \
    case "${BUILD_ARCH}" in \
      amd64)   AGW_ARCH="amd64" ;; \
      aarch64) AGW_ARCH="arm64" ;; \
      *) echo "Unsupported architecture: ${BUILD_ARCH}"; exit 1 ;; \
    esac; \
    curl -fsSL \
      "https://github.com/agentgateway/agentgateway/releases/download/${AGENTGATEWAY_VERSION}/agentgateway-linux-${AGW_ARCH}" \
      -o /tmp/agentgateway; \
    curl -fsSL \
      "https://github.com/agentgateway/agentgateway/releases/download/${AGENTGATEWAY_VERSION}/agentgateway-linux-${AGW_ARCH}.sha256" \
      -o /tmp/agentgateway.sha256; \
    expected="$(awk '{print $1}' /tmp/agentgateway.sha256)"; \
    actual="$(sha256sum /tmp/agentgateway | awk '{print $1}')"; \
    if [ "${expected}" != "${actual}" ]; then \
      echo "Checksum mismatch: expected ${expected}, got ${actual}"; \
      exit 1; \
    fi; \
    install -m 0755 /tmp/agentgateway /usr/local/bin/agentgateway; \
    rm -f /tmp/agentgateway /tmp/agentgateway.sha256; \
    /usr/local/bin/agentgateway --version

COPY rootfs /

RUN chmod +x /etc/s6-overlay/s6-rc.d/agentgateway/run /etc/s6-overlay/s6-rc.d/agentgateway/finish
