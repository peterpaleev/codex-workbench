# Deploy Codex Workbench on Linux

The installer creates a separate web service, worker, state directory, and set of credentials for each named instance. Run it as an operator on a systemd host with Python 3.10 or newer, the matching `venv` package, `curl`, and `flock`. Use the repository's Python version requirement if it is newer. Keep production instances and their runtime state outside your checkout.

## Install and check a release

From a reviewed checkout, record the commit and export its tracked files into a fresh staging directory.

```sh
workbench_revision=$(git rev-parse HEAD)
workbench_release=$(mktemp -d)
git archive "$workbench_revision" | tar -x -C "$workbench_release"
sudo bash "$workbench_release/deploy/install-release.sh" \
  research "$workbench_release" "$workbench_revision" chat.example.org 18893
curl -fsS -H 'Host: chat.example.org' http://127.0.0.1:18893/healthz
```

The web process binds to `127.0.0.1` using the selected port. A first install locks sign-in and leaves the worker stopped. This allows a staging smoke test before you add DNS records or configure a model provider. Set `WORKBENCH_PYTHON` on the installer command to use another Python executable. If the installation host is offline, provide a local `WORKBENCH_WHEELHOUSE` with wheels for the platform and every declared dependency, including the build backend.

Read service logs when a check fails.

```sh
sudo journalctl -u codex-workbench-research-web -n 80 --no-pager
sudo journalctl -u codex-workbench-research-worker -n 80 --no-pager
```

The installer retains releases under `/opt/codex-workbench/<instance>/releases`. Its `current` symlink selects the running release. It restores the previous release and units if activation fails. Existing configuration and state are preserved on an upgrade. For a manual rollback, use a reviewed earlier checkout and run the installer again with its commit and the current public hostname and port.

Persistent data lives under `/var/lib/codex-workbench/<instance>`. Back up its SQLite database with an online SQLite backup tool or stop both units before copying its state. Restrict access to `/etc/codex-workbench/<instance>` when backing up operator credentials. Set storage and queue limits in `common.env` for the resources the instance can use. The attachment quota measures stored user files. Allow additional disk space for the database and the worker’s private Codex conversation state.

## Configure authentication and Codex

For production, set the public HTTPS origin, title, and authentication mode in `/etc/codex-workbench/<instance>/common.env`. Put web-only options in `web.env`, including the session key path and Telegram client secret path if applicable. See [the Telegram and Radius adapter](radius/README.md) for subscriber access. In systemd, use a drop-in on both the web and worker units to add `SupplementaryGroups=workbench-entitlements` when installing that adapter.

Install the complete Codex CLI distribution, including its matching Code Mode Host. The App Server integration is tested with version `0.172.0`. Configure the worker in `/etc/codex-workbench/<instance>/worker.env`.

```ini
WORKBENCH_CODEX_BINARY=/usr/local/bin/codex
WORKBENCH_CODEX_API_KEY_FILE=/etc/codex-workbench/research/codex-api-key
```

Give the key file mode `0640` with owner `root` and group `cw-research-run` for this example. Use a separate model-provider project for each deployment, with Models read and Responses write access. The worker needs access to the configured models from a supported location. Use `WORKBENCH_MODELS` in `common.env` to narrow the IDs offered to users. Users choose from the effort levels reported by the worker's model catalog.

For script execution configure `WORKBENCH_SCRIPT_RUNTIME` and `WORKBENCH_SCRIPT_IMAGE` in `worker.env` using [the sandbox setup](../README.md). The script runtime needs an already available image and runs with the worker's numeric UID. Use a dedicated worker host or test the rootless runtime with the worker’s systemd sandbox. Rootless Podman installations using setuid UID/GID mapping helpers require a compatible service configuration. Membership in the Docker group of a rootful daemon grants root-equivalent access to the worker account. Neither the web service nor script containers need that daemon socket. For a separately managed rootless Docker daemon, set `DOCKER_HOST=unix:///run/user/1001/docker.sock` in `worker.env` with the daemon's actual Unix socket path. Use a worker-owned socket, cgroup v2, the systemd cgroup driver, and delegated CPU, memory, swap, and PID limits. Test conversation-file access and script outputs before turning on script tasks.

```sh
sudo systemctl restart codex-workbench-research-web
sudo systemctl enable --now codex-workbench-research-worker
```

Verify an authenticated user can submit a task and a script task, download their files, and see usage on their account page. If using a subscriber entitlement check, verify active access and denied access with authorized test accounts.

## Publish the HTTPS site

Point the chosen name at the host. On Nginx installations that use `sites-enabled`, create a new site entry and use the HTTP-only configuration for the ACME challenge.

```sh
sudo install -d -m 0755 /var/www/codex-workbench/research
./deploy/render-nginx.sh chat.example.org research 18893 \
  | sudo tee /etc/nginx/sites-available/codex-workbench-research >/dev/null
sudo ln -s /etc/nginx/sites-available/codex-workbench-research \
  /etc/nginx/sites-enabled/codex-workbench-research
sudo nginx -t && sudo systemctl reload nginx
sudo certbot certonly --webroot -w /var/www/codex-workbench/research \
  --cert-name chat.example.org -d chat.example.org
```

Render the HTTPS configuration with `443` for direct TLS or a separate loopback port such as `127.0.0.1:18894` for an existing TLS passthrough proxy.

```sh
./deploy/render-nginx.sh chat.example.org research 18893 443 \
  | sudo tee /etc/nginx/sites-available/codex-workbench-research >/dev/null
sudo nginx -t && sudo systemctl reload nginx
curl -fsS https://chat.example.org/healthz
```

If Nginx has an existing `stream` SNI router on port 443, use the loopback listener and add only the new hostname to its existing `map` with value `127.0.0.1:18894`. Back up the site and the shared map before the change and check the original hosts after reloading. Use a Certbot deploy hook to reload Nginx on certificate renewal.
