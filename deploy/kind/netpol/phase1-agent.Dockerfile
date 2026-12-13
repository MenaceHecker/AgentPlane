FROM scratch
COPY bin/netpol-probe /netpol-probe
USER 65532:65532
ENTRYPOINT ["/netpol-probe", "listen", "--port", "8080"]
