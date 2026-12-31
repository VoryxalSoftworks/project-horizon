# syntax=docker/dockerfile:1.7
# Image for the `web` role: the Vite build of apps/web served by unprivileged nginx on 8080
# (infra/docker/web/nginx.conf). Built once per commit for linux/amd64 and linux/arm64, promoted by digest.
# Dependencies come only from pnpm-lock.yaml (--frozen-lockfile fails if it is out of date).
FROM --platform=$BUILDPLATFORM node:24-alpine@sha256:deb5d6677935319519001805859a80efb24b45a7e9e291f574809f3b938eba6f AS build
ARG HORIZON_COMMIT=unknown
RUN corepack enable
WORKDIR /repo
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY apps/web/package.json apps/web/package.json
COPY packages/api-client-ts/package.json packages/api-client-ts/package.json
COPY packages/web-kit/package.json packages/web-kit/package.json
RUN pnpm install --frozen-lockfile --filter @horizon/web...
# Published next to the developer portal (apps/web/contract.ts).
COPY api/openapi.yaml api/openapi.yaml
COPY apps/web apps/web
COPY packages/api-client-ts packages/api-client-ts
COPY packages/web-kit packages/web-kit
RUN pnpm --filter @horizon/web exec vite build \
 && printf '{"commit":"%s"}\n' "$HORIZON_COMMIT" > apps/web/dist/version.json

FROM nginxinc/nginx-unprivileged:1.29-alpine@sha256:0c79d56aee561a1d81c63f00eee5fb5fe29279560cdc55e91425133104c7fbe6
COPY infra/docker/web/nginx.conf /etc/nginx/conf.d/default.conf
COPY infra/docker/web/headers.inc /etc/nginx/conf.d/headers.inc
COPY infra/docker/web/csp-origins.inc /etc/nginx/conf.d/csp-origins.inc
COPY infra/docker/web/excel-headers.inc /etc/nginx/conf.d/excel-headers.inc
COPY infra/docker/web/excel-origins.inc /etc/nginx/conf.d/excel-origins.inc
COPY --from=build /repo/apps/web/dist /usr/share/nginx/html
EXPOSE 8080
