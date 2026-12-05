"""Validate HTTP access to the desktop instance or its configured HTTPS reverse proxy."""
import re
from urllib.parse import urlsplit


def public_site(value):
    """Return a canonical HTTPS authority or raise on an invalid deployment setting."""
    if not value:
        return ""
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", url.netloc)
            or value != "https://" + url.netloc or url.port == 0):
        raise ValueError("PUBLIC_ORIGIN must be an HTTPS origin without a path")
    return url.netloc.lower()


def allowed_request(host, origin, method, path, local_ports, public_host):
    """Match Origin to the actual Host; public writes require a browser origin."""
    host = host.lower()
    internal = path.startswith("/api/feedback/")
    if public_host and host == public_host:
        return not internal and (origin == "https://" + host or (not origin and method in {"HEAD","GET"}))
    local = {f"{name}:{p}" for name in ("localhost","127.0.0.1") for p in local_ports}
    if internal and not origin:
        local.update(f"host.docker.internal:{p}" for p in local_ports)
    return host in local and (not origin or origin == "http://" + host)
