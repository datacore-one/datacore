# agent-hermes -- the runtime of a Hermes-based Datacore agent (Tris, Winston).
#
# Built on agent-base. Versions reproduce what Tris ran on his own host on
# 2026-10-25: hermes-agent 0.19.0 with the exact 204-package set in
# requirements.lock (Python 3.11), Node 22.22.2 with the Datacore and PLUR CLIs.
# The volume's ~/.hermes/hermes-agent and ~/.hermes/node become symlinks into
# /opt (prepare.d/50-hermes), so every path the agent's config and scripts
# already use keeps working unchanged.
ARG BASE=agent-base:3
FROM ${BASE}

ARG NODE_VERSION=22.22.2
ARG NODE_SHA256=88fd1ce767091fd8d4a99fdb2356e98c819f93f3b1f8663853a2dee9b438068a
ARG UV_VERSION=0.11.7
ARG PYTHON_VERSION=3.11.15
ARG DATACORE_CLI_VERSION=2.7.0
ARG DATACORE_MCP_VERSION=2.3.0
ARG PLUR_VERSION=0.25.1

ENV PATH=/opt/node/bin:$PATH
RUN curl -fsSLo /tmp/node.tar.xz https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz \
    && echo "${NODE_SHA256}  /tmp/node.tar.xz" | sha256sum -c - \
    && mkdir -p /opt/node && tar -xJf /tmp/node.tar.xz -C /opt/node --strip-components=1 \
    && rm /tmp/node.tar.xz \
    && /opt/node/bin/npm install -g --prefix /opt/node \
         @datacore-one/cli@${DATACORE_CLI_VERSION} @datacore-one/mcp@${DATACORE_MCP_VERSION} \
         @plur-ai/cli@${PLUR_VERSION} @plur-ai/mcp@${PLUR_VERSION} \
         @anthropic-ai/claude-code@2.1.226 \
    && /opt/node/bin/npm cache clean --force

# Hermes in its own Python 3.11, from the pinned package set.
COPY requirements.lock /opt/hermes-agent/requirements.lock
RUN pip3 install --no-cache-dir --break-system-packages uv==${UV_VERSION} \
    && UV_PYTHON_INSTALL_DIR=/opt/python uv python install ${PYTHON_VERSION} \
    && UV_PYTHON_INSTALL_DIR=/opt/python uv venv --python ${PYTHON_VERSION} /opt/hermes-agent/venv \
    && uv pip install --no-cache --python /opt/hermes-agent/venv/bin/python \
         --no-deps -r /opt/hermes-agent/requirements.lock \
    && /opt/hermes-agent/venv/bin/python -c "import hermes_cli, plur_hermes, telegram" \
    && chown -R 1000:1000 /opt/hermes-agent

# Mattermost through the fleet's proxy. Hermes 0.19.0's Mattermost listener opens
# its connection without reading the proxy settings (its one-off sender does), and
# a pod has no other way out. Two lines: the session reads the proxy from the
# environment, and the websocket stays an http:// request, which a proxy forwards
# (it does not forward ws://). Each grep fails the build if upstream moved the line.
# Remove when Hermes's own listener honours the proxy.
RUN A=/opt/hermes-agent/venv/lib/python3.11/site-packages/plugins/platforms/mattermost/adapter.py \
    && sed -i 's|self._session = aiohttp.ClientSession($|self._session = aiohttp.ClientSession(trust_env=True,|' "$A" \
    && grep -q 'self._session = aiohttp.ClientSession(trust_env=True,' "$A" \
    && sed -i 's|ws_url = re.sub(r"^http", "ws", self._base_url) + "/api/v4/websocket"|ws_url = self._base_url + "/api/v4/websocket"|' "$A" \
    && grep -q 'ws_url = self._base_url + "/api/v4/websocket"' "$A" \
    && /opt/hermes-agent/venv/bin/python -m py_compile "$A"

COPY prepare.d/ /usr/local/lib/agent-prepare.d/
RUN chmod 755 /usr/local/lib/agent-prepare.d/*

# Run-time PATH: system Python first (the jobs import its packages), Hermes last.
ENV PATH=/var/lib/agent/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/opt/node/bin:/opt/hermes-agent/venv/bin
USER 1000
