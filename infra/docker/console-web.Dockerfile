# syntax=docker/dockerfile:1.7
# Image for the internal admin console's app (ADR-0031): the Vite build of apps/console served by unprivileged nginx on
# 8080, which also sends /console/ on to the service in the same pod (infra/docker/console-web/nginx.conf). Its own
# ignore file (console-web.Dockerfile.dockerignore) lets that app in, and not the customers'.
# Built once per commit for linux/amd64 and linux/arm64, promoted by digest.
FROM --platform=$BUILDPLATFORM node:24-alpine@sha256:deb5d6677935319519001805859a80efb24b45a7e9e291f574809f3b938eba6f AS build
ARG HORIZON_COMMIT=unknown
RUN corepack enable
WORKDIR /repo
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY apps/console/package.json apps/console/package.json
COPY packages/web-kit/package.json packages/web-kit/package.json
RUN pnpm install --frozen-lockfile --filter @horizon/console...
COPY apps/console apps/console
COPY packages/web-kit packages/web-kit
RUN pnpm --filter @horizon/console exec vite build \
 && printf '{"commit":"%s"}\n' "$HORIZON_COMMIT" > apps/console/dist/version.json

FROM nginxinc/nginx-unprivileged:1.29-alpine@sha256:0c79d56aee561a1d81c63f00eee5fb5fe29279560cdc55e91425133104c7fbe6
COPY infra/docker/console-web/nginx.conf /etc/nginx/conf.d/default.conf
# The customers' app's own files, so that the two apps' headers cannot differ.
COPY infra/docker/web/headers.inc /etc/nginx/conf.d/headers.inc
COPY infra/docker/web/csp-origins.inc /etc/nginx/conf.d/csp-origins.inc
COPY --from=build /repo/apps/console/dist /usr/share/nginx/html
EXPOSE 8080
