# code-server (https://github.com/coder/code-server, MIT) with common command-line tools.
FROM docker.io/codercom/code-server:4.151.0-trixie@sha256:b38b1610d4571f3d63ef45ee6382ec5737fc333224f3e2e5a10e53bcead028ea

# Debian packages added to the upstream image; extend this list for other tools.
ARG PACKAGES="python3 python3-venv python3-pip jq make unzip zip rsync less tree ripgrep \
bind9-dnsutils shellcheck gh openssh-client"
ARG APP_UID
ARG APP_GID

USER root
# Haven runs the container without privilege escalation, so the upstream sudo grant and
# setuid UID-mapping helper are removed; the coder account takes the Haven app's UID/GID instead.
RUN test -n "$APP_UID" && test -n "$APP_GID" \
    && apt-get update \
    && apt-get install -y --no-install-recommends $PACKAGES \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /etc/sudoers.d/nopasswd \
    && chmod u-s /usr/local/bin/fixuid \
    && groupmod --non-unique --gid "$APP_GID" coder \
    && usermod --non-unique --uid "$APP_UID" --gid "$APP_GID" coder \
    && printf 'StrictHostKeyChecking yes\n' > /etc/ssh/ssh_config.d/00-haven.conf

USER coder
# One ssh-agent per container, shared by code-server, its terminals and extensions through
# SSH_AUTH_SOCK. Its socket is in a private /tmp directory; loaded keys are lost on restart.
ENTRYPOINT ["dumb-init", "/usr/bin/ssh-agent", "/usr/bin/code-server"]
