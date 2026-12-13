# The arm image for real-model bench runs (`sarathi bench --real`): Sarathi and the Claude Code CLI
# that ships with the Agent SDK. Nothing of bench/tasks is copied in, and at run time the container
# mounts only the arm's workspace and its record folder, so the model cannot read an answer key.
#
#   docker build -f bench/Dockerfile -t sarathi-bench .     (from the repo root)
#
# Not run in CI and not yet run with a real model: see docs/bench.md, "Real runs".
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'

COPY pyproject.toml README.md LICENSE /src/
COPY src /src/src
RUN pip install --no-cache-dir /src

# the arm runs as the host user (so the host can read and clean the workspace); state goes to the record folder
ENV HOME=/tmp SARATHI_HOME=/record/state
WORKDIR /work
