"""Opt-in live tests. Requires a maintenance window, a backup and the running service."""
import json
import os
import subprocess
import time
import unittest
from urllib.request import urlopen

import sync


@unittest.skipUnless(os.environ.get("TEST_LOCAL_ODOO_RESTART") == "yes",
                     "set TEST_LOCAL_ODOO_RESTART=yes to interrupt local Odoo")
class LiveRestart(unittest.TestCase):
    def setUp(self):
        subprocess.run(["systemctl", "--user", "is-active", "--quiet",
                        "odoo16-url-sync"], check=True)
        self.cid, self.started, self.old = sync.discover()
        self.assertEqual(sync.docker("inspect", "-f", "{{.HostConfig.AutoRemove}}",
                                     self.cid), "false")
        self.before = sync.CONFIG.read_bytes()
        self.assertTrue(sync.CONFIG.is_symlink())
        self.link = os.readlink(sync.CONFIG)
        self.check(self.old)

    def check(self, ip):
        sync.check_ready(ip)
        db = sync.docker("exec", self.cid, "psql", "-XAtw", "-d", "odoo16", "-c",
                         "select key, value from ir_config_parameter "
                         "where key like 'web.base.url%' order by key")
        url = f"http://{ip}:8069"
        self.assertEqual(db, f"web.base.url|{url}\nweb.base.url.freeze|True")
        self.assertEqual(os.readlink(sync.CONFIG), self.link)
        self.assertEqual(sync.CONFIG.read_bytes(), self.before.replace(
            f'http://{self.old}:8069'.encode(), url.encode()))
        with urlopen("http://localhost:8080/config.json", timeout=4) as response:
            self.assertEqual(json.load(response)["lokapiHost"], url)

    def wait(self, changed):
        deadline = time.monotonic() + 100
        while True:
            try:
                cid, started, ip = sync.discover()
                self.assertEqual(cid, self.cid)
                self.assertNotEqual(started, self.started)
                self.assertEqual(ip != self.old, changed)
                self.check(ip)
                print(f"Verified DB, health, config and Vue at {ip}", flush=True)
                return
            except (AssertionError, OSError, sync.NotReady, TypeError, ValueError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(2)

    def stop(self):
        sync.docker("stop", "--time", "30", self.cid, timeout=45)

    def test_change_and_restore_address(self):
        # Hold the old address only. The temporary container has no mounted data.
        holder = None
        try:
            self.stop()
            holder = sync.docker("run", "-d", "--rm", "--pull=never",
                                 "--network", sync.NETWORK, "--ip", self.old,
                                 "--cap-drop=ALL", "--read-only",
                                 "docker.0k.io/bash:latest", "-c", "exec sleep 180")
            sync.docker("start", self.cid, timeout=35)
            self.wait(changed=True)
        finally:
            try:
                if holder:
                    self.stop()
                    sync.docker("rm", "-f", holder)
            finally:
                sync.docker("start", self.cid, timeout=35)
            self.wait(changed=False)
        self.assertEqual(sync.CONFIG.read_bytes(), self.before)


if __name__ == "__main__":
    unittest.main()
