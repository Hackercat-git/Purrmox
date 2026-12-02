"""Wake-on-LAN for machines listed in the configuration."""
import re
import socket

MAC = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")


def targets(cfg):
    return {str(t["name"]): t for t in cfg or [] if isinstance(t, dict) and t.get("name")
            and MAC.match(str(t.get("mac", "")))}


def magic_packet(mac):
    return b"\xff" * 6 + bytes.fromhex(re.sub("[:-]", "", mac)) * 16


def wake(target, sock_factory=socket.socket):
    s = sock_factory(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(3):
            s.sendto(magic_packet(target["mac"]), (target.get("broadcast") or "255.255.255.255", 9))
    finally:
        s.close()
