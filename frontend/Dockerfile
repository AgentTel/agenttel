# Pinned by digest, and the version CI's setup-node steps use (src/__tests__/node-version.test.ts
# checks both): change the tag, the digest and .github/workflows/ci.yml together.
FROM node:20.20.2-alpine@sha256:fb4cd12c85ee03686f6af5362a0b0d56d50c58a04632e6c0fb8363f609372293 AS build

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit
COPY . .
RUN npm run build

# nginx's stable line, in NGINX's unprivileged image: the master process and its workers run as
# the nginx user (uid 101), never as root. Pinned by digest: change the tag and the digest together.
FROM nginx/nginx-unprivileged:1.30.9-alpine@sha256:46616058d7d2fc49ef4c690a474cff668ad5a97e161e1e76b71d66a764c24330

# Only AgentTel's site: no default one.
RUN rm /etc/nginx/conf.d/default.conf

COPY nginx.conf /etc/nginx/conf.d/agenttel.conf
COPY security-headers.conf /etc/nginx/security-headers.conf
COPY --from=build /app/dist /usr/share/nginx/html

# The base image has curl.
HEALTHCHECK --interval=15s --timeout=5s --retries=3 \
    CMD curl -sf http://localhost:3000/ > /dev/null || exit 1

EXPOSE 3000
