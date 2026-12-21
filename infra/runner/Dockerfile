# The self-hosted CI runner (docs/04-operations/self-hosted-runner.md): GitHub's official runner image
# plus the tools the workflows expect a hosted ubuntu-latest image to have. The autoscaler
# (tools/runner/autoscale.py) starts one container per job; it runs one job and exits.
FROM ghcr.io/actions/actions-runner:2.339.0

ARG KUBECTL_VERSION=v1.37.4
ARG COMPOSE_VERSION=v5.8.1

USER root
# `node` is the one the runner brings for its own actions: setup-terraform's wrapper calls it by name.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential make zstd pipx unzip xz-utils ca-certificates curl \
 && rm -rf /var/lib/apt/lists/* \
 && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
 && curl -fsSL "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl.sha256" \
      | sed 's#$#  /usr/local/bin/kubectl#' | sha256sum -c - \
 && chmod +x /usr/local/bin/kubectl \
 && cd /usr/local/lib/docker/cli-plugins \
 && curl -fsSLO "https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-x86_64" \
 && curl -fsSL "https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-x86_64.sha256" \
      | sha256sum -c - \
 && mv docker-compose-linux-x86_64 docker-compose && chmod +x docker-compose && cd / \
 && ln -s /home/runner/externals/node24/bin/node /usr/local/bin/node \
 && curl -fsSLo /tmp/awscli.zip https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip \
 && unzip -q /tmp/awscli.zip -d /tmp && /tmp/aws/install && rm -rf /tmp/aws /tmp/awscli.zip

# Before a job's first step, the guard refuses a pull request that is not by this runner's owner (job_guard.py).
COPY --chmod=0755 job-started.sh job_guard.py /opt/horizon/
ENV ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/horizon/job-started.sh

USER runner
ENV PATH="/home/runner/.local/bin:${PATH}"
