# The public web server: the built frontend, served by Caddy, which also
# terminates TLS and proxies the API (see deploy/Caddyfile).
#
# VITE_API_URL is compiled into the JavaScript at build time, so changing the
# API address means rebuilding this image, not restarting it.

FROM node:20.18.1-bookworm-slim AS build
WORKDIR /src
# The browser-test package is a devDependency; its browsers are not needed.
ENV PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
ARG VITE_API_URL
ARG VITE_FEEDBACK_URL
RUN test -n "$VITE_API_URL" || (echo "VITE_API_URL build arg is required" >&2; exit 1)
RUN npm run build

FROM caddy:2.8.4-alpine
COPY --from=build /src/dist /srv
