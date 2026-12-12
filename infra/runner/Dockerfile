# The self-hosted CI runner (docs/04-operations/self-hosted-runner.md): GitHub's official runner image
# plus the tools the workflows expect a hosted ubuntu-latest image to have. The autoscaler
# (tools/runner/autoscale.py) starts one container per job; it runs one job and exits.
FROM ghcr.io/actions/actions-runner:2.339.0

ARG KUBECTL_VERSION=v1.37.4

USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential make zstd pipx unzip xz-utils ca-certificates curl \
 && rm -rf /var/lib/apt/lists/* \
 && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
 && curl -fsSL "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl.sha256" \
      | sed 's#$#  /usr/local/bin/kubectl#' | sha256sum -c - \
 && chmod +x /usr/local/bin/kubectl \
 && curl -fsSLo /tmp/awscli.zip https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip \
 && unzip -q /tmp/awscli.zip -d /tmp && /tmp/aws/install && rm -rf /tmp/aws /tmp/awscli.zip

USER runner
ENV PATH="/home/runner/.local/bin:${PATH}"
