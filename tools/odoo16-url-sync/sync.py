"""Keep Odoo 16 top-up links and Monujo aligned with the local Docker address."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import tempfile
from functools import lru_cache
from http.client import HTTPConnection, HTTPException

ADDONS = Path(os.environ.get("ODOO_ADDONS_DIR", ""))
CONFIG = Path(os.environ.get("MONUJO_CONFIG", ""))
NETWORK = "lokavaluto-addons_default"
DOCKER = ["/usr/bin/docker", "--host=unix:///var/run/docker.sock"]
FILTERS = ["--filter", "label=com.docker.compose.project=lokavaluto-addons",
           "--filter", "label=com.docker.compose.service=odoo16"]
CHECK_INTERVAL = 60
RETRY_INTERVAL = 5


class NotReady(Exception):
    pass


def docker(*args, stdin=None, timeout=10):
    result = subprocess.run([*DOCKER, *args], input=stdin, text=True,
                            capture_output=True, timeout=timeout)
    if result.returncode:
        # Docker diagnostics and Odoo tracebacks can include sensitive settings.
        raise NotReady(f"docker {args[0]} exited with code {result.returncode}")
    return result.stdout.strip()


def private_ip(value):
    ip = ipaddress.IPv4Address(value)
    return any(ip in ipaddress.ip_network(cidr) for cidr in
               ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def discover():
    if not ADDONS.is_absolute() or not CONFIG.is_absolute():
        raise NotReady("Set absolute ODOO_ADDONS_DIR and MONUJO_CONFIG paths")
    ids = docker("ps", "--no-trunc", "-q", *FILTERS).splitlines()
    if not ids:
        return None
    if len(ids) != 1:
        raise NotReady("Multiple Odoo containers, waiting for a single target")
    cid = ids[0]
    info, = json.loads(docker("inspect", cid))
    state = info["State"]
    if not state["Running"] or state["Paused"] or state["Restarting"]:
        raise NotReady("Odoo is not running yet")
    if not any(m["Destination"] == "/opt/odoo/auto/lokavaluto"
               and m["Source"] == str(ADDONS)
               for m in info["Mounts"]):
        raise NotReady("Unexpected Odoo checkout")
    env = info["Config"]["Env"]
    if "PGHOST=pg3" not in env or "PGDATABASE=odoo16" not in env:
        raise NotReady("Unexpected PostgreSQL settings")
    ip = info["NetworkSettings"]["Networks"][NETWORK]["IPAddress"]
    if not private_ip(ip):
        raise NotReady("Expected a private Docker IP")
    return cid, state["StartedAt"], ip


def get(ip, path):
    conn = HTTPConnection(ip, 8069, timeout=4)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            raise NotReady(f"{path} returned HTTP {response.status}")
        return response.read(512 * 1024)
    finally:
        conn.close()


def check_ready(ip, started=None):
    # The health endpoint tests the maintenance database, not the odoo16 registry.
    health = json.loads(get(ip, "/web/health?db_server_status=1"))
    if (not isinstance(health, dict) or health.get("status") != "pass"
            or health.get("db_server_status") is not True):
        raise NotReady("Database health check failed")
    check_login(ip, started)


@lru_cache(maxsize=1)
def check_login(ip, started):
    # Avoid creating a website session at every periodic poll. Failures are not cached.
    if b'name="login"' not in get(ip, "/web/login?db=odoo16"):
        raise NotReady("Odoo login page is not ready")


def sync_database(cid, ip, url):
    # Avoid loading a second registry on every periodic check.
    current = docker("exec", cid, "psql", "-XAtw", "-v", "ON_ERROR_STOP=1",
                     "-d", "odoo16", "-c", """
        SELECT key || '=' || value FROM ir_config_parameter
        WHERE key IN ('web.base.url', 'web.base.url.freeze') ORDER BY key
    """)
    expected = f"web.base.url={url}\nweb.base.url.freeze=True"
    if current == expected:
        return False

    # Only use the ORM for writes so Odoo workers invalidate cached parameters.
    code = f"""
import socket
from odoo.tools import config
if (env.cr.dbname != "odoo16" or config["db_host"] != "pg3"
        or {ip!r} not in socket.gethostbyname_ex(socket.gethostname())[2]):
    raise RuntimeError("Unexpected local Odoo target")
params = env["ir.config_parameter"].sudo()
params.set_param("web.base.url", {url!r})
params.set_param("web.base.url.freeze", "True")
env.cr.commit()
env.registry.signal_changes()
print("URL_SYNC_COMMITTED")
"""
    output = docker("exec", "-i", cid, "odoo", "shell", "--no-http",
                    "--max-cron-threads=0", "--log-level=error",
                    "-c", "/opt/odoo/auto/odoo.conf", "-d", "odoo16",
                    "--addons-path=/opt/odoo/auto/lokavaluto,/opt/odoo/auto/addons",
                    stdin=code, timeout=60)
    if "URL_SYNC_COMMITTED" not in output.splitlines():
        raise NotReady("Odoo did not confirm the update")
    return True


def unique_keys(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise NotReady("Duplicate keys in Monujo configuration")
    return data


def sync_config(path, url):
    target = path.resolve(strict=True)
    if target not in (path, path.with_name("config.orig.json")):
        raise NotReady("Skipping alternate Monujo config link")
    meta = target.stat()
    if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid():
        raise NotReady("Unexpected Monujo file type or owner")
    original = target.read_bytes()
    data = json.loads(original, object_pairs_hook=unique_keys)
    if not isinstance(data, dict) or data.get("lokapiDb") != "odoo16":
        raise NotReady("Skipping another Monujo database")
    old = data.get("lokapiHost")
    match = re.fullmatch(r"http://([0-9.]+):8069/?", old or "")
    if not match or not private_ip(match[1]):
        raise NotReady("Skipping a non-development lokapiHost")
    if old == url:
        return False
    # Change one string only, preserving formatting and the config.json symlink.
    updated, count = re.subn(rb'("lokapiHost"\s*:\s*)' + re.escape(json.dumps(old).encode()),
                             rb'\g<1>' + json.dumps(url).encode(), original)
    if count != 1 or json.loads(updated) != dict(data, lokapiHost=url):
        raise NotReady("Cannot safely replace lokapiHost")
    f = tempfile.NamedTemporaryFile(dir=target.parent, prefix=".odoo-sync-", delete=False)
    temp = Path(f.name)
    try:
        with f:
            f.write(updated)
            os.fchmod(f.fileno(), stat.S_IMODE(meta.st_mode))
            f.flush()
            os.fsync(f.fileno())
        if (path.resolve(strict=True) != target or target.stat().st_ino != meta.st_ino
                or target.stat().st_ctime_ns != meta.st_ctime_ns
                or target.read_bytes() != original):
            raise NotReady("Monujo config changed during synchronization")
        os.replace(temp, target)
        if path.is_symlink():
            os.utime(path, follow_symlinks=False)  # Vue also watches the link itself.
    finally:
        temp.unlink(missing_ok=True)
    return True


def reconcile():
    instance = discover()
    if instance is None:
        return "Waiting for Odoo"
    cid, started, ip = instance
    url = f"http://{ip}:8069"
    check_ready(ip, started)
    if sync_database(cid, ip, url):
        print(f"Updated odoo16 web.base.url to {url} and enabled freeze", flush=True)
    if discover() != instance:
        raise NotReady("Container changed, rediscovering")
    if sync_config(CONFIG, url):
        print(f"Updated Monujo lokapiHost to {url}", flush=True)
    return f"Synchronized {cid[:12]} at {url}"


def attempt():
    try:
        return reconcile(), CHECK_INTERVAL
    except (NotReady, OSError, subprocess.SubprocessError, HTTPException, RuntimeError,
            ValueError, KeyError, TypeError) as exc:
        return f"Retrying: {exc}", RETRY_INTERVAL


def watch():
    # Subscribe before discovery. Reconcile periodically for missed starts or IP changes.
    command = [*DOCKER, "events", "--format", "{{.Action}}", "--filter", "type=container",
               *FILTERS, "--filter", "event=start", "--filter", "event=unpause",
               "--filter", "event=die"]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as stream:
        try:
            last = None
            while True:
                message, delay = attempt()
                if message != last:
                    print(message, flush=True)
                    last = message
                if select.select([stream.stdout], [], [], delay)[0]:
                    if not os.read(stream.stdout.fileno(), 65536):
                        raise SystemExit("Docker event stream ended, restarting")
        finally:
            stream.terminate()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="synchronize and exit")
    args = parser.parse_args()
    if not ADDONS.is_absolute() or not CONFIG.is_absolute():
        parser.error("Set absolute ODOO_ADDONS_DIR and MONUJO_CONFIG paths")
    if args.once:
        message, delay = attempt()
        print(message)
        raise SystemExit(0 if message.startswith("Synchronized") else 1)
    watch()
