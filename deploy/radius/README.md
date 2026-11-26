# Radius Internet authentication

Workbench uses Telegram’s authorization-code flow with PKCE. Its optional Radius adapter checks the Telegram user ID against the authoritative subscription database, including expiration and logged usage for metered plans. The database stays on its existing host. The adapter exposes a private Unix socket and returns an access decision.

## Register Telegram Login

1. Open the `@BotFather` mini app and select the Radius Internet bot.
2. Open **Login Widget** and add `https://your-chat-domain.example/auth/telegram/callback` to **Allowed URLs**. Keep any existing allowed URLs.
3. Configure the displayed client ID as `WORKBENCH_TELEGRAM_CLIENT_ID`. Put the client secret in an operator-owned file readable by the web service and configure its path as `WORKBENCH_TELEGRAM_CLIENT_SECRET_FILE`.
4. Set `WORKBENCH_TELEGRAM_REDIRECT_URI` to the exact registered callback. The default RS256 signing algorithm works with Workbench. Use `WORKBENCH_AUTH_MODE=telegram` in the web and worker configuration.

The Telegram OAuth client secret is separate from the Telegram bot token. Supply the OAuth credentials to the web process. For hosts that require an HTTPS egress proxy, the web service honors `HTTPS_PROXY`. See [Telegram Login](https://core.telegram.org/bots/telegram-login).

## Install the subscription checker

Run on the same Linux host as the authoritative Radius SQLite database.

```sh
sudo bash deploy/radius/install-entitlements.sh /absolute/path/to/radius.sqlite3
```

Grant the Workbench web and worker processes supplementary membership in `workbench-entitlements` and set `WORKBENCH_ENTITLEMENT_SOCKET=/run/workbench-entitlements/check.sock`. Telegram sign-in requires an entitlement socket by default. Keep that requirement enabled for Radius. Installations offering Telegram sign-in without subscriptions can explicitly set `WORKBENCH_REQUIRE_ENTITLEMENT=0`. Keep the socket out of script execution containers. The included systemd service opens SQLite in read-only mode and relies on the existing writer for WAL access.

Check the socket on the host after installation.

```sh
systemctl is-active workbench-entitlements.socket
```

The service starts when it first receives a connection. A socket outage or an unreadable database blocks access until it recovers. Use the web sign-in flow with an active and an inactive Telegram account to verify the installed configuration.
