TOPO := topology/evpn-lab.clab.yml
CLAB := ./scripts/clab
NODE ?= leaf1

.PHONY: help image deploy destroy redeploy inspect verify cli sh plan apply apply-when-ready test test-lab metrics

help: ## Show available targets
	@grep -E '^[a-z0-9-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-14s %s\n", $$1, $$2}'

FABRICCTL := uv run --quiet fabricctl

image: ## Build the softgate image (Linux + nftables + conntrack), once
	docker build -q -t evpn-lab/softgate:1 images/softgate

deploy: image ## Start the lab, then push the tenants from intent/ (fabricctl apply)
	$(CLAB) deploy -t $(TOPO)
	@$(MAKE) --no-print-directory apply-when-ready

destroy: ## Stop the lab and remove its containers
	$(CLAB) destroy -t $(TOPO) --cleanup

redeploy: image ## Destroy and deploy again from the startup configs, then push the tenants
	$(CLAB) deploy -t $(TOPO) --reconfigure
	@$(MAKE) --no-print-directory apply-when-ready

apply-when-ready: # gNMI comes up a little after containerlab reports the nodes ready
	@for i in $$(seq 1 30); do $(FABRICCTL) apply -y && exit 0; echo "leaves not ready, retrying in 5s"; sleep 5; done; exit 1

inspect: ## List lab nodes and their management IPs
	$(CLAB) inspect -t $(TOPO)

verify: ## Run the fabric checks (underlay, overlay, tenant route tables, isolation matrix)
	./scripts/verify.sh

plan: ## Show what fabricctl apply would change on the leaves
	$(FABRICCTL) plan

apply: ## Push tenant intent (intent/) to the fabric
	$(FABRICCTL) apply

test: ## Unit + golden tests (no lab needed)
	uv run pytest

test-lab: ## End-to-end test against the running lab (adds and removes a tenant)
	uv run pytest -m lab

metrics: ## Measure the figures quoted in the docs (config cost, provisioning time, hitless change; N=20)
	uv run python scripts/metrics.py $(or $(N),20)

cli: ## Open the SR Linux CLI on a node: make cli NODE=spine1
	docker exec -it clab-evpn-lab-$(NODE) sr_cli

sh: ## Open a shell on a host: make sh NODE=host1
	docker exec -it clab-evpn-lab-$(NODE) bash
