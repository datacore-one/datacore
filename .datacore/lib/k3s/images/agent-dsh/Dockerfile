# DeepSeek Harness runtime on the agent base: one more pod type (`runtime: dsh`).
#
# Like the other runtime images it brings its own Node and carries Datacore's and
# PLUR's command line and MCP server at the fleet's pinned versions. The harness
# needs Node 24.9 or newer. It has no chat gateway of its own: /opt/dsh-agent holds
# the bridge the gateway container runs, and the harness profile's model settings.
#
#   docker build --build-arg BASE=agent-base:3 -t agent-dsh:0.2.2-2 images/agent-dsh
ARG BASE=agent-base:3
FROM ${BASE}

ARG NODE_VERSION=24.21.0
ARG NODE_SHA256=fd8e59d5a511510f6a298afb548f18c7d2b1be404d8b4a27d94fbe49f56cb2d6
ARG DSH_VERSION=0.2.2-rc.5
ARG DATACORE_CLI_VERSION=2.7.0
ARG DATACORE_MCP_VERSION=2.3.0
ARG PLUR_VERSION=0.25.1

ENV PATH=/opt/node/bin:$PATH

# What the harness's tools reach for: search, PDF text, archives of documents.
RUN apt-get update && apt-get install -y --no-install-recommends ripgrep poppler-utils unzip \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSLo /tmp/node.tar.xz https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz \
    && echo "${NODE_SHA256}  /tmp/node.tar.xz" | sha256sum -c - \
    && mkdir -p /opt/node && tar -xJf /tmp/node.tar.xz -C /opt/node --strip-components=1 \
    && rm /tmp/node.tar.xz \
    && /opt/node/bin/npm install -g --prefix /opt/node \
         @deepseek-ai/dsh@${DSH_VERSION} \
         @datacore-one/cli@${DATACORE_CLI_VERSION} @datacore-one/mcp@${DATACORE_MCP_VERSION} \
         @plur-ai/cli@${PLUR_VERSION} @plur-ai/mcp@${PLUR_VERSION} \
    && /opt/node/bin/npm cache clean --force
RUN test -x /opt/node/bin/dsh

# PLUR memory: the @plur-ai/dsh plugin, installed once here into a profile that the
# start-up hook copies into the agent's home, so a pod needs no network to have memory.
# The harness installs plugins with pnpm. Three of the plugin's parts are native and
# must be allowed to build.
ARG PNPM_VERSION=12.25.1
ARG PLUR_DSH_VERSION=0.25.1
RUN /opt/node/bin/npm install -g --prefix /opt/node pnpm@${PNPM_VERSION} && /opt/node/bin/npm cache clean --force
RUN export DSH_HOME=/opt/dsh-profile \
    && (dsh --profile headless --help >/dev/null 2>&1 || true) \
    && cd /opt/dsh-profile/profiles/headless \
    && printf 'allowBuilds:\n  better-sqlite3: true\n  onnxruntime-node: true\n  protobufjs: true\nonlyBuiltDependencies:\n  - better-sqlite3\n  - onnxruntime-node\n  - protobufjs\n' >> pnpm-workspace.yaml \
    && dsh plugin --profile headless add @plur-ai/dsh@${PLUR_DSH_VERSION} \
    && test -d node_modules/@plur-ai/dsh \
    && echo "dsh ${DSH_VERSION} plur-dsh ${PLUR_DSH_VERSION}" > .stamp \
    && rm -rf /root/.cache /root/.local/share/pnpm

COPY dsh-agent/ /opt/dsh-agent/
COPY prepare.d/ /usr/local/lib/agent-prepare.d/
RUN chmod 755 /usr/local/lib/agent-prepare.d/* && chmod -R a+rX /opt/dsh-agent /opt/dsh-profile \
    && printf '#!/bin/sh\n# A progress note into the thread the current task came from.\nexec python3 /opt/dsh-agent/bridge.py post "$@"\n' > /usr/local/bin/mm-post \
    && chmod 755 /usr/local/bin/mm-post

ENV PATH=/var/lib/agent/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/opt/node/bin
USER 1000
