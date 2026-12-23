# P2-T3 Revision 4: PostgreSQL 17.12-bookworm with ONLY /usr/local/bin/gosu replaced by gosu 1.20 compiled with Go 1.27.5.
# Built only by scripts/budget-image-rebuild/rebuild.py on a native runner, with the integrated Docker builder (no
# external frontend, no remote cache, no emulation). Both FROM references are immutable index digests supplied by the
# harness from inputs.json; nothing here is a mutable tag. No apt, no package change, no strip, no version spoofing.
ARG BASE_REF
ARG GOLANG_REF

# Stage 1 (network allowed): stage the verified module closure for the unchanged gosu go.mod/go.sum, nothing else.
FROM ${GOLANG_REF} AS modules
ARG TARGETOS
ARG TARGETARCH
ENV GOTOOLCHAIN=local GOFLAGS=-mod=readonly CGO_ENABLED=0 GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org GOTELEMETRY=off
WORKDIR /src
COPY gosu-src/go.mod gosu-src/go.sum ./
RUN go version && go env GOOS GOARCH GOTOOLCHAIN GOFLAGS && go mod download -x && go mod verify && go list -m all

# Stage 2 (NO network): compile the unchanged source against the staged cache.
FROM modules AS build
ARG TARGETOS
ARG TARGETARCH
COPY gosu-src/ ./
RUN --network=none GOPROXY=off GOOS=${TARGETOS} GOARCH=${TARGETARCH} \
    go build -mod=readonly -trimpath -buildvcs=false -o /out/gosu . \
 && go version -m /out/gosu \
 && sha256sum /out/gosu

# Final: the pinned PostgreSQL image plus exactly one replaced executable (root:root 0755, no setuid/setgid).
FROM ${BASE_REF}
COPY --from=build --chown=0:0 --chmod=0755 /out/gosu /usr/local/bin/gosu
LABEL org.agentplane.rebuild="P2-T3-image-rebuild-r4" \
      org.agentplane.rebuild.gosu-commit="29b939aa5bd4dc588af765b8248f6e39150d2565" \
      org.agentplane.rebuild.go-version="go1.27.5"
