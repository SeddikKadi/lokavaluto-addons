"""Offline regression tests. No Docker daemon, Odoo or Monujo instance needed."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import sync

OLD = "http://192.168.10.2:8069"
IP = "192.168.10.3"
URL = f"http://{IP}:8069"
INSTANCE = ("id", "timestamp", IP)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "config.json"
        self.orig = self.root / "config.orig.json"
        self.path.symlink_to(self.orig.name)
        self.text = ('{\r\n  "lokapiHost" : "' + OLD + '",\r\n'
                     ' "lokapiDb":"odoo16", "unrelated":"é ' + OLD + '"\r\n}\r\n')
        self.orig.write_bytes(self.text.encode())
        self.orig.chmod(0o640)

    def test_preserves_link_format_permissions_and_unrelated_url(self):
        original_link = self.path.lstat().st_ino
        self.assertTrue(sync.sync_config(self.path, URL))
        self.assertEqual(self.path.lstat().st_ino, original_link)
        self.assertEqual(os.readlink(self.path), self.orig.name)
        self.assertEqual(self.orig.read_bytes(), self.text.replace(OLD, URL, 1).encode())
        self.assertEqual(self.orig.stat().st_mode & 0o777, 0o640)

    def test_regular_config(self):
        self.path.unlink()
        self.orig.rename(self.path)
        self.assertTrue(sync.sync_config(self.path, URL))
        self.assertEqual(json.loads(self.path.read_bytes())["lokapiHost"], URL)

    def test_noop_preserves_file_and_link(self):
        before = self.orig.stat(), self.path.lstat().st_mtime_ns
        self.assertFalse(sync.sync_config(self.path, OLD))
        self.assertEqual(before, (self.orig.stat(), self.path.lstat().st_mtime_ns))

    def test_remote_or_malformed_host(self):
        for host in ["https://prod.example.org", "http://8.8.8.8:8069", "http://10.1.1.1:8080",
                     "http://10.1.1.1:8069/other", "http://172.32.0.4:8069", "http://127.0.0.1:8069",
                     "http://169.254.169.254:8069", "http://999.1.1.1:8069", ""]:
            with self.subTest(host=host):
                self.unchanged(self.text.replace(OLD, host))

    def unchanged(self, text):
        self.orig.write_text(text)
        with self.assertRaises((sync.NotReady, ValueError)):
            sync.sync_config(self.path, URL)
        self.assertEqual(self.orig.read_bytes(), text.encode())

    def test_wrong_database(self):
        self.unchanged(self.text.replace("odoo16", "another"))

    def test_unparseable_or_missing_fields(self):
        for text in ["{", "null", "[]", '{"lokapiDb":"odoo16"}']:
            with self.subTest(text=text):
                self.unchanged(text)

    def test_duplicate_host(self):
        self.unchanged(self.text.replace("{", '{"lokapiHost":"' + OLD + '",'))

    def test_alternate_symlink(self):
        self.path.unlink()
        self.path.symlink_to("another.json")
        self.path.write_bytes(self.orig.read_bytes())
        with self.assertRaises(sync.NotReady):
            sync.sync_config(self.path, URL)
        self.assertEqual(self.path.read_bytes(), self.orig.read_bytes())

    def test_broken_symlink(self):
        self.orig.unlink()
        with self.assertRaises(FileNotFoundError):
            sync.sync_config(self.path, URL)
        self.assertTrue(self.path.is_symlink())

    def test_atomic_write_failure(self):
        with patch.object(sync.os, "replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                sync.sync_config(self.path, URL)
        self.assertEqual(self.orig.read_bytes(), self.text.encode())
        self.assertEqual(set(self.root.iterdir()), {self.orig, self.path})

    def test_concurrent_edit(self):
        real_temp = tempfile.NamedTemporaryFile
        def editing(**kwargs):
            self.orig.write_text("edited elsewhere")
            return real_temp(**kwargs)
        with patch.object(sync.tempfile, "NamedTemporaryFile", editing):
            with self.assertRaises(sync.NotReady):
                sync.sync_config(self.path, URL)
        self.assertEqual(self.orig.read_text(), "edited elsewhere")


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sync, "ADDONS", Path("/workspace/lokavaluto-addons")))
        self.enterContext(patch.object(sync, "CONFIG", Path("/workspace/monujo/public/config.json")))
        self.info = {
            "State": {"Running": True, "Paused": False, "Restarting": False,
                      "StartedAt": "timestamp"},
            "Mounts": [{"Source": str(sync.ADDONS),
                        "Destination": "/opt/odoo/auto/lokavaluto"}],
            "Config": {"Env": ["PGHOST=pg3", "PGDATABASE=odoo16"]},
            "NetworkSettings": {"Networks": {sync.NETWORK: {"IPAddress": IP}}},
        }

    def discover(self):
        with patch.object(sync, "docker", side_effect=["id", json.dumps([self.info])]):
            return sync.discover()

    def test_missing_or_relative_paths(self):
        for name in ("ADDONS", "CONFIG"):
            with self.subTest(name=name), patch.object(sync, name, Path(".")), \
                    patch.object(sync, "docker") as docker:
                with self.assertRaises(sync.NotReady):
                    sync.discover()
                docker.assert_not_called()

    def test_running(self):
        self.assertEqual(self.discover(), INSTANCE)

    def test_restart_updates_both_urls_once(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = Path(tmp.name) / "config.json"
        config.write_text(json.dumps({"lokapiDb": "odoo16", "lokapiHost": OLD}))
        self.enterContext(patch.object(sync, "CONFIG", config))
        self.enterContext(patch.object(sync, "check_ready"))
        start = self.info["State"]
        network = self.info["NetworkSettings"]["Networks"][sync.NETWORK]
        start["StartedAt"], network["IPAddress"] = "first", "192.168.10.2"
        writes = []

        def docker(*args, stdin=None, timeout=None):
            if args[0] == "ps":
                return "id"
            if args[0] == "inspect":
                return json.dumps([self.info])
            if "psql" in args:
                current = URL if writes else OLD
                return f"web.base.url={current}\nweb.base.url.freeze=True"
            self.assertIn("odoo", args)
            self.assertIn(URL, stdin)
            self.assertEqual(json.loads(config.read_text())["lokapiHost"], OLD)
            writes.append(stdin)
            return "URL_SYNC_COMMITTED"

        with patch.object(sync, "docker", side_effect=docker):
            sync.reconcile()
            self.assertFalse(writes)
            start["StartedAt"], network["IPAddress"] = "second", IP
            sync.reconcile()
            self.assertEqual(json.loads(config.read_text())["lokapiHost"], URL)
            sync.reconcile()
            self.assertEqual(len(writes), 1)

    def test_no_container(self):
        with patch.object(sync, "docker", return_value=""):
            self.assertIsNone(sync.discover())

    def test_multiple_containers(self):
        with patch.object(sync, "docker", return_value="id1\nid2"):
            with self.assertRaises(sync.NotReady):
                sync.discover()

    def test_wrong_checkout(self):
        self.info["Mounts"][0]["Source"] = "/another"
        with self.assertRaises(sync.NotReady):
            self.discover()

    def test_wrong_postgres(self):
        self.info["Config"]["Env"] = ["PGHOST=pg3", "PGDATABASE=other"]
        with self.assertRaises(sync.NotReady):
            self.discover()

    def test_bad_network(self):
        for value in ["", "8.8.8.8", "::1", "127.0.0.1"]:
            with self.subTest(value=value):
                self.info["NetworkSettings"]["Networks"][sync.NETWORK]["IPAddress"] = value
                with self.assertRaises((sync.NotReady, ValueError)):
                    self.discover()

    def test_unavailable_state(self):
        for key in ["Running", "Paused", "Restarting"]:
            with self.subTest(key=key), patch.dict(self.info["State"], {key: key != "Running"}):
                with self.assertRaises(sync.NotReady):
                    self.discover()


class HealthTests(unittest.TestCase):
    def setUp(self):
        sync.check_login.cache_clear()
        self.addCleanup(sync.check_login.cache_clear)
        self.ready = b'{"status":"pass","db_server_status":true}'
        self.login = b'<input name="login">'

    def test_wait_for_database(self):
        for result in [b"null", b"{}", b"html", b'{"status":"pass"}',
                       b'{"status":"pass","db_server_status":false}',
                       b'{"status":"fail","db_server_status":true}']:
            with self.subTest(payload=result), patch.object(sync, "get", return_value=result) as get:
                with self.assertRaises((sync.NotReady, ValueError)):
                    sync.check_ready(IP)
                get.assert_called_once()

    def test_registry_retry_and_restart(self):
        replies = [self.ready, b'not ready', self.ready, self.login, self.ready,
                   self.ready, self.login]
        with patch.object(sync, "get", side_effect=replies) as get:
            with self.assertRaises(sync.NotReady):
                sync.check_ready(IP, "first")
            sync.check_ready(IP, "first")
            sync.check_ready(IP, "first")
            sync.check_ready(IP, "second")
            self.assertEqual(get.call_count, len(replies))

    def test_redirect_is_not_followed(self):
        with patch.object(sync, "HTTPConnection") as constructor:
            conn = constructor.return_value
            conn.getresponse.return_value.status = 302
            with self.assertRaises(sync.NotReady):
                sync.get(IP, "/web/health")
            conn.request.assert_called_once()
            conn.close.assert_called_once()


class DatabaseTests(unittest.TestCase):
    def test_idempotent_query(self):
        correct = f"web.base.url={URL}\nweb.base.url.freeze=True"
        with patch.object(sync, "docker", return_value=correct) as run:
            self.assertFalse(sync.sync_database("id", IP, URL))
            self.assertEqual(run.call_count, 1)
            self.assertIn("psql", run.call_args.args)

    def test_stale_host_or_missing_freeze_uses_odoo_orm(self):
        for value in ["", f"web.base.url={OLD}\nweb.base.url.freeze=True",
                      f"web.base.url={URL}"]:
            with self.subTest(value=value), patch.object(
                    sync, "docker", side_effect=[value, "URL_SYNC_COMMITTED"]) as run:
                self.assertTrue(sync.sync_database("id", IP, URL))
                self.assertIn("odoo", run.call_args.args)
                script = run.call_args.kwargs["stdin"]
                self.assertIn(URL, script)
                self.assertIn("env.cr.commit()", script)
                self.assertIn("env.registry.signal_changes()", script)

    def test_no_confirmation(self):
        with patch.object(sync, "docker", side_effect=["", "shell failed"]):
            with self.assertRaises(sync.NotReady):
                sync.sync_database("id", IP, URL)

    def test_no_secrets_in_error(self):
        result = subprocess.CompletedProcess("docker", 1, stderr="sensitive data")
        with patch.object(sync.subprocess, "run", return_value=result):
            with self.assertRaises(sync.NotReady) as err:
                sync.docker("exec", "id")
            self.assertNotIn("sensitive data", str(err.exception))


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.discover = self.enterContext(patch.object(sync, "discover", return_value=INSTANCE))
        self.ready = self.enterContext(patch.object(sync, "check_ready"))
        self.db = self.enterContext(patch.object(sync, "sync_database", return_value=False))
        self.config = self.enterContext(patch.object(sync, "sync_config", return_value=False))

    def test_absent(self):
        self.discover.return_value = None
        self.assertEqual(sync.attempt(), ("Waiting for Odoo", sync.CHECK_INTERVAL))
        self.ready.assert_not_called()
        self.db.assert_not_called()
        self.config.assert_not_called()

    def test_retry_after_network_and_docker_failures(self):
        self.ready.side_effect = [ConnectionRefusedError(), TimeoutError(),
                                  subprocess.TimeoutExpired("docker", 1), None]
        for _ in range(3):
            self.assertEqual(sync.attempt()[1], sync.RETRY_INTERVAL)
            self.db.assert_not_called()
            self.config.assert_not_called()
        self.assertEqual(sync.attempt()[1], sync.CHECK_INTERVAL)
        self.db.assert_called_once_with("id", IP, URL)
        self.config.assert_called_once_with(sync.CONFIG, URL)

    def test_failed_orm_does_not_publish_new_host(self):
        self.db.side_effect = sync.NotReady("no commit")
        self.assertEqual(sync.attempt()[1], sync.RETRY_INTERVAL)
        self.config.assert_not_called()

    def test_container_replaced_mid_update(self):
        for replacement in [None, ("other", "timestamp", IP), ("id", "later", IP),
                            ("id", "timestamp", "192.168.10.7")]:
            with self.subTest(replacement=replacement):
                self.discover.side_effect = [INSTANCE, replacement]
                self.assertEqual(sync.attempt()[1], sync.RETRY_INTERVAL)
                self.config.assert_not_called()

    def test_config_error_retries_after_database_is_current(self):
        self.config.side_effect = [PermissionError(), False]
        self.assertEqual(sync.attempt()[1], sync.RETRY_INTERVAL)
        self.assertEqual(sync.attempt()[1], sync.CHECK_INTERVAL)
        self.assertEqual(self.config.call_count, 2)

    def test_event_loop_rechecks_on_timeout_and_recovers_on_disconnect(self):
        with (patch.object(sync.subprocess, "Popen") as process,
              patch.object(sync, "attempt", return_value=("OK", 60)) as attempt,
              patch.object(sync.select, "select", side_effect=[
                  ([], [], []), ([1], [], []), ([1], [], [])]),
              patch.object(sync.os, "read", side_effect=[b"start\ndie\nstart\n", b""]),
              patch("builtins.print")):
            with self.assertRaisesRegex(SystemExit, "stream ended"):
                sync.watch()
            self.assertEqual(attempt.call_count, 3)
            process.return_value.__enter__.return_value.terminate.assert_called_once()


if __name__ == "__main__":
    unittest.main()
