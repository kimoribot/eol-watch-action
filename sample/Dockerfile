# Sample multi-stage Dockerfile for eol-watch's base-image check.
# node:20 is past EOL, debian bookworm is matched by codename, the rest is
# deliberately unmatchable or build-arg driven to show what gets skipped.
ARG BASE=python:3.12

FROM node:20-alpine3.19 AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci

FROM golang:1.21 AS tools
RUN go install golang.org/x/tools/gopls@latest

# build-arg driven base: skipped, eol-watch can't know what it resolves to
FROM ${BASE} AS runtime

FROM debian:bookworm-slim
COPY --from=build /app /app
CMD ["node", "server.js"]
