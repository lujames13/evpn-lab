# Milestone 3 — manual provisioning run (procedure)

The "by hand" number in milestone 3 comes from one real run of this procedure, timed
with a stopwatch. It is a single sample, done by someone who had just built milestone 2,
so read it as a lower bound for an experienced engineer, not as an average.

## The request (what the customer sends)

> New tenant **initech**. Address space 10.20.0.0/16. Two subnets:
> 10.20.1.0/24 for server host6, which should be 10.20.1.11; 10.20.2.0/24 for server
> host7, which should be 10.20.2.11. Isolated from all other tenants.

This is the same tenant as [`examples/tenant-initech.yaml`](../examples/tenant-initech.yaml).

## Rules

1. Start from the normal state: `make redeploy` (milestone 2 tenants only), and wait for `make verify` to pass.
2. **Start the stopwatch** when you start reading the request.
3. Do everything yourself, the way it was done in milestone 2:
   - find free IDs (L3VNI, VLANs, IRB indices) by looking at what is already used;
   - work out the ports from the topology;
   - configure leaf1 and leaf2 with `make cli NODE=leafX` (`enter candidate`, `set ...`, `commit now`);
   - configure host6 and host7 (`make sh NODE=host6`: VLAN interface, address, route to `10.0.0.0/8`).
   Copying from the milestone 2 configs is allowed; running fabricctl `render` is not.
4. **Stop the stopwatch** when the same verifier the automation uses passes:
   ```bash
   uv run fabricctl --tenants intent/tenants --tenants examples/tenant-initech.yaml verify --vpc initech
   ```
   This needs the IDs you chose to match what fabricctl would allocate (L3VNI 50003,
   VLANs 100 and 103) only for the `plan` step below, not for `verify`.
5. Record the time, then count the differences from the generated config:
   ```bash
   uv run fabricctl --tenants intent/tenants --tenants examples/tenant-initech.yaml plan
   ```
   Every `+`/`-` line is a place where the hand-built config differs from the intent
   (a different but valid ID choice counts too; note which differences are real mistakes).
6. Clean up: `uv run fabricctl apply -y` returns the fabric to the milestone 2 tenants.

## Result

| | |
|---|---|
| Date | _pending_ |
| Time to verified | _pending_ |
| Lines typed on switches | _pending_ |
| `plan` differences / real mistakes | _pending_ |
| Notes | _pending_ |
