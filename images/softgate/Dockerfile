# softgate: the lab's Linux gateway (VPC peering, SNAT, elastic IPs).
# Built once with `make image`, so deploying the lab never depends on a package mirror.
FROM ghcr.io/srl-labs/network-multitool:latest
RUN apk add --no-cache nftables conntrack-tools
