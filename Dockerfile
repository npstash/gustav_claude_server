# Image of the Claude server.
# The build context is the root of the repository: the release workflow builds from the files of the tag.
# .dockerignore keeps git data and local files out. The image holds no secret and no vault.
# maya-creds and the client library of the Agent Broker come as release wheels, pinned by URL in requirements.txt.
# A host mounts the socket folder /run/gustav of the credential daemon (compose.override.yaml of the host).
# The base image floats: ARG BASE_IMAGE names it by tag. The release workflow pulls the tag and gives
# BASE_IMAGE with the digest of the pulled image, so the label gustav.base.image records the digest.
# Each build upgrades the apt packages from the live Ubuntu archive. For fixes of OS packages, release again.
ARG BASE_IMAGE=ubuntu:26.04
FROM ${BASE_IMAGE}
ARG BASE_IMAGE
LABEL gustav.base.image=${BASE_IMAGE}
# The release workflow sets BUILD_TIME at each build: each later step runs again, and apt upgrades the packages.
ARG BUILD_TIME=unknown
LABEL gustav.build.time=${BUILD_TIME}

ARG EXTRA_APT_PACKAGES=""
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH=/opt/venv/bin:$PATH

# Python, and the tools of Claude Code: its Bash tool runs in this container.
# The tools of the workspaces use ffmpeg, the display server, the fonts and the graphics libraries.
# /usr/bin/pebble of the base image is not used: the removal removes its findings.
# The archive server can fail to deliver a file: apt retries each download.
RUN printf 'Acquire::Retries "10";\nAcquire::http::Timeout "120";\nAcquire::https::Timeout "120";\n' > /etc/apt/apt.conf.d/80-retries \
    && apt-get update -q --error-on=any \
    && apt-get upgrade -y -q \
    && apt-get install -y --no-install-recommends python3 python3-venv python3-pip ca-certificates git \
        nodejs npm build-essential curl ripgrep jq \
        gh ffmpeg libpango-1.0-0 libcairo2 xvfb x11-xkb-utils \
        fonts-liberation fonts-dejavu-core fonts-noto-color-emoji \
        unzip zip rsync procps less file ${EXTRA_APT_PACKAGES} \
    && rm -f /usr/bin/pebble \
    && rm -rf /var/lib/apt/lists/*

# The pinned packages first: Docker reuses this layer while requirements.txt does not change.
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/venv \
    && grep -v '^-e ' /tmp/requirements.txt > /tmp/pins.txt \
    && pip install -r /tmp/pins.txt

COPY . /opt/gustav_claude_server
WORKDIR /opt/gustav_claude_server
RUN pip install -r requirements.txt -r requirements-dev.txt \
    && ln -s /opt/gustav_claude_server/src/gustav_claude_server/integrations/github/gh.sh /usr/local/bin/gh

# Declared here, not at the top: each RUN after an ARG depends on its value, and a new commit would rebuild each layer.
ARG GUSTAV_CLAUDE_SERVER_COMMIT=unknown
ARG GUSTAV_CLAUDE_SERVER_COMMIT_DATE=
ARG GUSTAV_CLAUDE_SERVER_COMMIT_SUBJECT=
ENV GUSTAV_CLAUDE_SERVER_COMMIT=${GUSTAV_CLAUDE_SERVER_COMMIT}
ENV GUSTAV_CLAUDE_SERVER_COMMIT_DATE="${GUSTAV_CLAUDE_SERVER_COMMIT_DATE}" \
    GUSTAV_CLAUDE_SERVER_COMMIT_SUBJECT="${GUSTAV_CLAUDE_SERVER_COMMIT_SUBJECT}"
ENTRYPOINT ["python", "-m", "gustav_claude_server"]
