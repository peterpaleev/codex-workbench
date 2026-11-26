import argparse
from getpass import getpass
import re

from werkzeug.security import generate_password_hash

from .settings import Settings
from .store import Store


def main():
    parser = argparse.ArgumentParser(description="Manage Workbench local accounts.")
    parser.add_argument("command", choices=["set-local-account"])
    parser.add_argument("username")
    parser.add_argument("--name")
    args = parser.parse_args()
    username = args.username.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{1,63}", username):
        parser.error("Use 2–64 letters, digits, dots, underscores or hyphens for the username.")
    password = getpass("Password (at least 14 characters): ")
    if not 14 <= len(password) <= 512 or password != getpass("Repeat password: "):
        parser.error("Passwords must match and contain 14–512 characters.")
    settings = Settings.from_env()
    settings.prepare()
    store = Store(settings)
    store.upsert_account("local", username, (args.name or username)[:128], generate_password_hash(password))
    print(f"Local account saved for {username}.")


if __name__ == "__main__":
    main()
