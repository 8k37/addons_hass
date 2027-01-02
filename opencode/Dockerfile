ARG BUILD_FROM
FROM $BUILD_FROM

# BUILD_ARCH задаётся сборщиком Home Assistant (amd64 / aarch64)
ARG BUILD_ARCH
ARG OPENCODE_VERSION

RUN set -eux; \
    apk add --no-cache bash ca-certificates curl git github-cli jq libgcc libstdc++ nodejs npm openssh-client ripgrep tzdata; \
    case "${BUILD_ARCH}" in \
      amd64)   OC_PKG="cli-linux-x64-baseline-musl" ;; \
      aarch64) OC_PKG="cli-linux-arm64-musl" ;; \
      *) echo "Unsupported architecture: ${BUILD_ARCH}"; exit 1 ;; \
    esac; \
    curl -fsSL \
      "https://registry.npmjs.org/@opencode%2f${OC_PKG}/-/${OC_PKG}-${OPENCODE_VERSION}.tgz" \
      -o /tmp/opencode.tgz; \
    tar -xzf /tmp/opencode.tgz -C /tmp; \
    install -m 0755 /tmp/package/bin/opencode /usr/local/bin/opencode; \
    ln -sf /usr/local/bin/opencode /usr/local/bin/opencode2; \
    rm -rf /tmp/opencode.tgz /tmp/package; \
    /usr/local/bin/opencode --version

# The optional VK bridge is bundled, not injected into user configuration.
# Its package-lock pins the V2 plugin SDK and production dependencies.
COPY plugins/vk-bridge /opt/opencode/plugins/vk-bridge
RUN cd /opt/opencode/plugins/vk-bridge && npm ci --omit=dev --ignore-scripts

COPY rootfs /

RUN chmod +x /etc/s6-overlay/s6-rc.d/opencode/run
