"""Talk to the devices.

- gNMI (pygnmi) for writes and state: one Set per leaf is one SR Linux commit. It deletes
  every object fabricctl owns and re-adds the desired config (origin "cli"), so the commit
  contains exactly the difference. Measured on this lab: about 1 s, no packet loss for
  tenants whose config did not change.
- JSON-RPC `info flat` to read the running config back as the same set-lines that
  fabricctl renders, so `plan` can show a line-by-line diff.
- `docker exec` for Linux servers and SoftGates (stand-in for the server OS / cloud-init).
"""

from __future__ import annotations

import base64
import json
import ssl
import subprocess
import urllib.request
from contextlib import contextmanager

from pygnmi.client import gNMIclient

USER, PASSWORD = "admin", "NokiaSrl1!"  # containerlab SR Linux defaults
LAB = "clab-evpn-lab"


def _hostport(s: str) -> tuple[str, int]:
    host, port = s.rsplit(":", 1)
    return host, int(port)


@contextmanager
def gnmi(addr: str):
    with gNMIclient(
        target=_hostport(addr), username=USER, password=PASSWORD, skip_verify=True, gnmi_timeout=30
    ) as c:
        yield c


def push(addr: str, delete_paths: list[str], lines: list[str]) -> None:
    """Replace fabricctl-owned config on one leaf in a single transaction."""
    with gnmi(addr) as c:
        if lines:
            c.set(delete=delete_paths, update=[("cli:/", "\n".join(lines) + "\n")], encoding="ascii")
        else:
            c.set(delete=delete_paths)


def get(addr: str, path: str, datatype: str = "all") -> list[dict]:
    """Return the update entries of a gNMI Get (json_ietf)."""
    with gnmi(addr) as c:
        r = c.get(path=[path], datatype=datatype, encoding="json_ietf")
    return [u for n in r.get("notification", []) for u in (n.get("update") or [])]


def live_instances(addr: str) -> list[str]:
    """Names of all configured network-instances."""
    names = []
    for u in get(addr, "/network-instance[name=*]/name", datatype="config"):
        val = u.get("val")
        if isinstance(val, dict):  # wildcard Get: one update holding the whole list
            for items in val.values():
                names += [i["name"] for i in items if "name" in i]
        elif u.get("path") and "[name=" in u["path"]:
            names.append(u["path"].split("[name=", 1)[1].split("]", 1)[0])
    return names


def jsonrpc_cli(addr: str, commands: list[str]) -> list[str]:
    host, port = _hostport(addr)
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "cli", "params": {"commands": commands, "output-format": "text"}}
    ).encode()
    req = urllib.request.Request(f"https://{host}:{port}/jsonrpc", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode())
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
        data = json.load(r)
    if "error" in data:
        raise RuntimeError(f"JSON-RPC error from {addr}: {data['error']}")
    return [str(x) for x in data["result"]]


def running_lines(addr: str) -> list[str]:
    """The whole running config as flat set-lines."""
    (text,) = jsonrpc_cli(addr, ["info flat from running /"])
    return [l.rstrip() for l in text.splitlines() if l.startswith("set / ")]


def docker_exec(node: str, script: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", "-i", f"{LAB}-{node}", "sh", "-s"],
        input=script, text=True, capture_output=True, timeout=timeout,
    )


def ping(node: str, ip: str, src: str | None = None) -> bool:
    """One ping. src binds the source address (multi-NIC servers route by source)."""
    r = subprocess.run(
        ["docker", "exec", f"{LAB}-{node}", "ping", "-c1", "-W1", *(["-I", str(src)] if src else []), str(ip)],
        capture_output=True, timeout=15,
    )
    return r.returncode == 0
