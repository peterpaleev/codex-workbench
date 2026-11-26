# Codex Workbench

A self-hosted workspace for running Codex in a browser. Each account has private conversations, attachments, generated files, and a usage view. Users choose a model and the reasoning effort it supports. The Codex worker can search the public web and run Python or POSIX shell scripts in an isolated, networkless workspace.

The workbench generalizes the staff-chat workflow into a standalone service. Branding, credentials, identity, entitlements, storage, and deployment belong to the installation. It requires no other application's repository or runtime.

## Start locally

You need Python 3.10+, SQLite 3.37+, and a supported Codex CLI App Server release. Install the complete [official Codex CLI release](https://github.com/openai/codex/releases/tag/rust-v0.172.0), including the matching Code Mode Host used by current Sol, Terra, and Luna models. The upstream npm distribution, `npm install -g @openai/codex@0.172.0`, includes the host. Use a dedicated OpenAI Platform project created under your organization's account. API usage is billed to that project. If the key has restricted permissions, grant Models read access and Responses write access.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
mkdir -m 700 -p .state
(umask 077; python -c 'import secrets; print(secrets.token_urlsafe(48))' > .state/session-key)
export WORKBENCH_AUTH_MODE=local
export WORKBENCH_SECRET_FILE="$PWD/.state/session-key"
python -m workbench.manage set-local-account operator
gunicorn --bind 127.0.0.1:18893 --workers 1 --threads 8 'workbench.app:create_app()'
```

Open [localhost:18893](http://localhost:18893) with the account you just created. In a second terminal activate the same virtual environment, set `WORKBENCH_AUTH_MODE=local` and `WORKBENCH_CODEX_API_KEY_FILE` to the path of a private project API key, then run `python -m workbench.worker`. Both processes use the same state directory. The web process reads the model catalog from SQLite.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `WORKBENCH_PUBLIC_ORIGIN` | `http://localhost:18893` | Public HTTPS origin in production. Determines the allowed Host and cookie settings. |
| `WORKBENCH_TITLE` | Codex Workbench | Name on the sign-in and workspace pages. |
| `WORKBENCH_ACCOUNT_URL` | — | HTTPS link to the installation's account portal. |
| `WORKBENCH_AUTH_MODE` | disabled | Set to `local` for operator-provisioned accounts or `telegram` for Telegram OIDC. |
| `WORKBENCH_SECRET_FILE` | — | Web-only session key. Use a unique value of at least 32 bytes. |
| `WORKBENCH_DATA_DIR` | `.state` | SQLite database and default workspace locations. |
| `WORKBENCH_WORKSPACE_DIR` | `<data>/workspaces` | Worker-only temporary workspace root. |
| `WORKBENCH_CODEX_HOME` | `<data>/codex` | Worker-only Codex thread metadata and configuration. |
| `WORKBENCH_CODEX_BINARY` | `codex` | Official Codex CLI path or executable name. |
| `WORKBENCH_CODEX_API_KEY_FILE` | — | Worker-only dedicated OpenAI project credential. |
| `WORKBENCH_MODELS` | `gpt-6.2-sol,gpt-6.1-sol,gpt-6.1-terra,gpt-6-luna,gpt-6-sol` | Comma-separated model allowlist intersected with the CLI catalog. Astra is excluded. |
| `WORKBENCH_WEB_SEARCH` | `1` | Enables the Codex web search tool. |
| `WORKBENCH_SCRIPT_RUNTIME` | — | Absolute path to a compatible Docker or Podman executable. |
| `WORKBENCH_SCRIPT_IMAGE` | `python:3.12-slim-bookworm` | Container image with Python 3 and POSIX shell, loaded in the worker's runtime. |
| `WORKBENCH_TASK_TIMEOUT` | 240 | Seconds before a task times out. |
| `WORKBENCH_FILE_MIB` | 8 | Maximum uploaded or stored generated file size. |
| `WORKBENCH_USER_STORAGE_MIB` | 32 | Stored attachment and generated file limit per account. |
| `WORKBENCH_TOTAL_STORAGE_MIB` | 128 | Combined stored attachment and generated file cap. |
| `WORKBENCH_MIN_FREE_MIB` | 500 | Free-space floor for new tasks and file writes. |
| `WORKBENCH_JOBS_PER_HOUR` | 8 | Rolling task admission limit per account. |
| `WORKBENCH_MAX_QUEUE_DEPTH` | 12 | Global count of queued jobs. |
| `WORKBENCH_DAILY_TOKENS` | 200000 | Daily per-account admission limit based on usage reported so far. |

See [Telegram and Radius authentication](deploy/radius/README.md) for identity and subscription configuration. An authenticated subscriber is checked again on workspace requests and before processing a job. Operator-provisioned local accounts work independently for other deployments.

## Enable Python and shell scripts

Load the sandbox image into the worker's container runtime, for example with rootless Podman.

```sh
podman pull docker.io/library/python:3.12-slim-bookworm
export WORKBENCH_SCRIPT_RUNTIME="$(command -v podman)"
export WORKBENCH_SCRIPT_IMAGE=python:3.12-slim-bookworm
```

Run the worker as a dedicated non-root user on Linux. Use rootless Podman or a separate worker host. Giving a service account access to a rootful Docker daemon grants root-equivalent access to the host.

The Codex App Server runs from an operator-owned directory with its built-in command execution disabled. A controlled tool runs each script with bounded memory, processes, output, and temporary storage. The script receives only the current conversation's files, has no network, and can return regular generated files. The Python base image includes the standard library. Operators can provide an image with the Python libraries their deployments need.

## Usage and operation

The account panel totals actual input, output, and cached-input tokens when the CLI reports them. Cached tokens are part of the input count. Usage unavailable from the CLI is marked separately. The daily limit controls admission based on completed metering, so the final admitted turn can cross it. Use the provider project's spending and rate controls for deployment-wide limits.

File storage reports the bytes of attachments and generated files stored for that account. Removing a file frees its logical storage. Deleting a conversation preserves its recorded usage. SQLite file size and Codex's operator-owned thread metadata require host-level storage monitoring and retention. Keep the database, session key, API key, and provider state private.

A task prompt and relevant file content may be sent to the configured inference provider. Publish the applicable privacy and retention information when deploying for other users. Deploy Codex only in supported locations and offer access only where the provider allows it. See [OpenAI supported locations](https://help.openai.com/en/articles/7947663-chatgpt-and-openai-api-supported-countries-and-territories) and the [OpenAI Services Agreement](https://openai.com/policies/services-agreement/).

Use [the systemd and Nginx deployment instructions](deploy/README.md) for a separate production instance.

## Verify

```sh
python -m pytest
```

The test suite uses fixtures for the Codex protocol, Telegram identity, and subscriber eligibility. It requires no production credentials or data.

Released under the [MIT License](LICENSE).
