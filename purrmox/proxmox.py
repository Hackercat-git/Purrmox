"""Proxmox VE API client (read-only by default) and helpers that summarize its data."""
import requests
import urllib3
from requests.adapters import HTTPAdapter


class ProxmoxError(Exception):
    """Raised when the Proxmox API cannot be reached or rejects a request."""


class _PinAdapter(HTTPAdapter):
    """Accepts a self-signed certificate only if its SHA-256 fingerprint matches (certificate pinning)."""

    def __init__(self, fingerprint, **kwargs):
        self._fingerprint = fingerprint
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["assert_fingerprint"] = self._fingerprint
        super().init_poolmanager(*args, **kwargs)


def normalize_pin(pin):
    """'AA:BB:..' or 'aabb..' (64 hex digits) -> 'AA:BB:..'; None for an empty value; ValueError for anything else."""
    if not pin:
        return None
    hexa = str(pin).replace(":", "").replace(" ", "").strip()
    if len(hexa) != 64 or any(c not in "0123456789abcdefABCDEF" for c in hexa):
        raise ValueError("pin_sha256 must be a SHA-256 fingerprint (64 hex digits)")
    hexa = hexa.upper()
    return ":".join(hexa[i:i + 2] for i in range(0, 64, 2))


class ProxmoxClient:
    def __init__(self, host, token_id, token_secret, port=8006, verify_ssl=False, timeout=5, scheme="https", pin_sha256=None):
        self.base = f"{scheme}://{host}:{port}/api2/json"
        self.pin = normalize_pin(pin_sha256)
        self.verify = verify_ssl
        self.timeout = timeout
        self.headers = {"Authorization": f"PVEAPIToken={token_id}={token_secret}"}
        self._session = None
        if self.pin:                                     # pinned: a self-signed certificate is fine, but only this exact one
            self._session = requests.Session()
            self._session.mount("https://", _PinAdapter(self.pin))
        elif not verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    def _request(self, method, path, data=None):
        try:
            if self._session is not None:
                r = self._session.request(method, self.base + path, headers=self.headers, data=data,
                                          verify=False, timeout=self.timeout)
            else:
                r = requests.request(method, self.base + path, headers=self.headers, data=data,
                                     verify=self.verify, timeout=self.timeout)
            r.raise_for_status()
            return r.json()["data"]
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else None
            hints = {
                401: "The token ID or secret is invalid (check the user, realm and token name).",
                403: "The token lacks permissions (grant the PVEAuditor role on path / "
                     "to both the user and the token).",
            }
            raise ProxmoxError(f"HTTP {code}. " + hints.get(code, str(e))) from e
        except requests.RequestException as e:
            raise ProxmoxError(f"Proxmox is unreachable: {e}") from e

    def _get(self, path):
        return self._request("GET", path)

    def post(self, path, data=None):
        return self._request("POST", path, data=data or {})

    def resources(self):
        """Return nodes, VMs, containers and storage in a single call."""
        return self._get("/cluster/resources")


def _pct(used, total):
    return round(used / total * 100, 1) if total else 0


def summarize(resources):
    """Convert raw API resources into a compact structure for the frontend."""
    nodes, guests = [], []
    for r in resources:
        kind = r.get("type")
        if kind == "node":
            nodes.append({
                "name": r.get("node"),
                "online": r.get("status") == "online",
                "cpu": round(r.get("cpu", 0) * 100, 1),
                "mem_used": r.get("mem", 0),
                "mem_total": r.get("maxmem", 0),
                "disk_used": r.get("disk", 0),
                "disk_total": r.get("maxdisk", 0),
                "cores": r.get("maxcpu", 0),
                "uptime": r.get("uptime", 0),
            })
        elif kind in ("qemu", "lxc"):
            if r.get("template"):
                continue
            guests.append({
                "id": r.get("vmid"),
                "name": r.get("name"),
                "type": "VM" if kind == "qemu" else "CT",
                "node": r.get("node"),
                "running": r.get("status") == "running",
                "cpu": round(r.get("cpu", 0) * 100, 1),
                "mem_used": r.get("mem", 0),
                "mem_total": r.get("maxmem", 0),
                "disk_used": r.get("disk", 0),
                "disk_total": r.get("maxdisk", 0),
                "cores": r.get("maxcpu", 0),
                "tags": [t for t in (r.get("tags") or "").split(";") if t],
                "uptime": r.get("uptime", 0),
            })
    nodes.sort(key=lambda n: n["name"] or "")
    guests.sort(key=lambda g: g["id"] or 0)
    return {"nodes": nodes, "guests": guests}


def mem_percent(item):
    return _pct(item.get("mem_used", 0), item.get("mem_total", 0))


def disk_percent(item):
    return _pct(item.get("disk_used", 0), item.get("disk_total", 0))


def _first_ipv4(addresses):
    for a in addresses:
        ip = a.split("/")[0]
        if ip and not ip.startswith("127.") and ":" not in ip:
            return ip
    return None


def guest_ip(client, node, vmid, kind):
    """Find the IPv4 address of a VM or container, or None if it cannot be determined."""
    try:
        if kind == "lxc":
            ifaces = client._get(f"/nodes/{node}/lxc/{vmid}/interfaces")
            addrs = [i.get("inet", "") for i in ifaces if i.get("name") != "lo"]
            ip = _first_ipv4(addrs)
            if ip:
                return ip
            cfg = client._get(f"/nodes/{node}/lxc/{vmid}/config")
            for key, val in cfg.items():
                if key.startswith("net") and "ip=" in val:
                    for part in val.split(","):
                        if part.startswith("ip="):
                            return _first_ipv4([part[3:]])
        else:
            data = client._get(f"/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces")
            for iface in data.get("result", []):
                if iface.get("name") == "lo":
                    continue
                addrs = [a.get("ip-address", "") for a in iface.get("ip-addresses", [])
                         if a.get("ip-address-type") == "ipv4"]
                ip = _first_ipv4(addrs)
                if ip:
                    return ip
    except ProxmoxError:
        return None
    return None


def node_ip(client, node):
    """Return the IPv4 address of a node (the first bridge that has an address)."""
    try:
        nets = client._get(f"/nodes/{node}/network")
    except ProxmoxError:
        return None
    for n in nets:
        if n.get("type") == "bridge" and n.get("address"):
            return n["address"]
    return None


def list_backups(client, resources):
    """Return the latest backup per guest ID, or None if no backup storage could be read."""
    result, seen = {}, False
    for r in resources:
        if r.get("type") != "storage" or "backup" not in (r.get("content") or ""):
            continue
        if r.get("status") not in (None, "available"):
            continue
        try:
            items = client._get(f"/nodes/{r['node']}/storage/{r['storage']}/content?content=backup")
        except ProxmoxError:
            continue
        seen = True
        for it in items:
            vmid, ctime = it.get("vmid"), it.get("ctime", 0)
            if vmid is None:
                continue
            cur = result.get(int(vmid))
            if not cur or ctime > cur["last"]:
                result[int(vmid)] = {"last": ctime, "size": it.get("size", 0), "storage": r["storage"]}
    return result if seen else None


def failed_backups(client, nodes, limit=20):
    """Recent vzdump tasks that ended in an error, with the first error lines of their log. None if unreadable."""
    result, seen = [], False
    for node in nodes:
        try:
            tasks = client._get(f"/nodes/{node}/tasks?typefilter=vzdump&limit={limit}")
        except ProxmoxError:
            continue
        seen = True
        for t in tasks or []:
            status = str(t.get("status") or "")
            if not t.get("endtime") or status == "OK" or status.startswith("WARNINGS"):
                continue
            guest = int(t["id"]) if str(t.get("id") or "").isdigit() else None
            try:
                lines = client._get(f"/nodes/{node}/tasks/{t['upid']}/log?limit=1000")
                reason = "\n".join([str(x.get("t", "")) for x in lines if "ERROR" in str(x.get("t", ""))][:3])
            except ProxmoxError:
                reason = ""
            result.append({"upid": t["upid"], "guest": guest, "status": status, "reason": (reason or status)[:600],
                           "target": f"guest {guest}" if guest else f"job on {node}", "end": t.get("endtime")})
    return result if seen else None
