TOPO := topology/evpn-lab.clab.yml
CLAB := ./scripts/clab
NODE ?= leaf1

.PHONY: help deploy destroy redeploy inspect verify cli sh

help: ## Show available targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-10s %s\n", $$1, $$2}'

deploy: ## Start the lab
	$(CLAB) deploy -t $(TOPO)

destroy: ## Stop the lab and remove its containers
	$(CLAB) destroy -t $(TOPO) --cleanup

redeploy: ## Destroy and deploy again from the startup configs
	$(CLAB) deploy -t $(TOPO) --reconfigure

inspect: ## List lab nodes and their management IPs
	$(CLAB) inspect -t $(TOPO)

verify: ## Run the fabric checks (underlay, overlay, EVPN, data plane)
	./scripts/verify.sh

cli: ## Open the SR Linux CLI on a node: make cli NODE=spine1
	docker exec -it clab-evpn-lab-$(NODE) sr_cli

sh: ## Open a shell on a host: make sh NODE=host1
	docker exec -it clab-evpn-lab-$(NODE) bash
