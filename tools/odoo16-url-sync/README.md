# Keep local Odoo 16 top-up links in sync with Docker

Odoo builds the payment link for a top-up from `web.base.url`. When Docker
assigns a new address, the link can still point to the old container IP.
This optional Linux user service keeps Odoo and Monujo on the same address.
Installing the add-ons alone does not start it.

Use this only for local development where both the browser and the API
use the container's private IPv4 address on port 8069. Do not enable it for
a public site, a reverse proxy or a shared database. It changes the URL
for the whole database, including links outside the top-up flow.

## Requirements

- Python 3.11 or newer, systemd user services and local Docker access
  through `/var/run/docker.sock`.
- One running Compose service `odoo16` in project `lokavaluto-addons` on
  `lokavaluto-addons_default`. The add-ons checkout must be mounted at
  `/opt/odoo/auto/lokavaluto`. The container needs `psql`, `odoo shell`,
  the configuration at `/opt/odoo/auto/odoo.conf`, PostgreSQL host `pg3`
  and database `odoo16`.
- A user-owned Monujo `public/config.json` or a symlink to its sibling
  `config.orig.json`. Its `lokapiDb` must be `odoo16` and `lokapiHost`
  must already be a private IPv4 HTTP URL on port 8069.

## Install

Back up the development database and Monujo config first. Run these commands
from the add-ons repository root, replacing the example Monujo path. Use the
path of the config link itself if it is a symlink.

```sh
export ODOO_ADDONS_DIR="$(pwd -P)"
export MONUJO_CONFIG="/absolute/path/to/monujo/public/config.json"
cd tools/odoo16-url-sync
install -Dm644 sync.py "$HOME/.local/share/odoo16-url-sync/sync.py"
install -Dm644 odoo16-url-sync.service "$HOME/.config/systemd/user/odoo16-url-sync.service"
printf 'ODOO_ADDONS_DIR="%s"\nMONUJO_CONFIG="%s"\n' "$ODOO_ADDONS_DIR" "$MONUJO_CONFIG" > "$HOME/.config/odoo16-url-sync.env"
systemctl --user daemon-reload
systemctl --user enable --now odoo16-url-sync.service
```

The service checks the container on startup, start, unpause and exit events,
and every minute. It retries after five seconds if Odoo is still starting.
It checks database health and the login page for each container start.

The watcher reads the existing settings with `psql` and uses the Odoo ORM
for changes so workers can invalidate cached values. It sets `web.base.url`
to `http://<container-ip>:8069` and `web.base.url.freeze` to `True` to keep
administrator logins from overwriting the URL. It then verifies the container
identity again and updates only `lokapiHost`, preserving the config format
and symlink. The database and file updates are separate. If the file update
fails, the database change remains and the watcher retries. Reload open
Monujo tabs to pick up the new address.

## Operation

```sh
systemctl --user status odoo16-url-sync.service
journalctl --user -u odoo16-url-sync.service -n 40
systemctl --user disable --now odoo16-url-sync.service
```

Disabling leaves the last settings in place. Restore the original values of
`web.base.url`, `web.base.url.freeze` and `lokapiHost` if needed. Remove
the freeze parameter if it was previously absent. To synchronize once with
the two exported paths, run `python3 sync.py --once`. This writes changes.

## Tests

From this directory, run `python3 -m unittest -v test_sync` for offline tests.

The optional live test **stops and starts the Odoo container twice**. Use
only during a maintenance window with a current backup. It needs the two
exported paths, a running watcher, a symlinked config, Vue on localhost:8080,
a restartable container without automatic removal, and the local
`docker.0k.io/bash:latest` image. It temporarily reserves the old IP to force
a change and checks both URLs after each restart. The test expects Docker to
reassign the original address after the reservation is released.

```sh
TEST_LOCAL_ODOO_RESTART=yes python3 -m unittest -v test_docker
```
