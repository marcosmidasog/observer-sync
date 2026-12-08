"""Run this ONCE on your own computer to log in to Garmin.

It saves a token (not your password) and prints it as one long line.
Paste that line into the GitHub secret GARMIN_TOKENS_B64.

    pip install -r requirements.txt
    python first_login.py
"""
import base64
import getpass
import os
from pathlib import Path

from garminconnect import Garmin

TOKEN_DIR = Path("./garmin_tokens").resolve()


def main() -> None:
    email = input("Garmin email: ").strip()
    password = getpass.getpass("Garmin password (not shown): ")
    client = Garmin(email, password, prompt_mfa=lambda: input("Garmin 2-step code: ").strip())
    client.login(str(TOKEN_DIR))
    token_file = TOKEN_DIR / "garmin_tokens.json"
    if not token_file.exists():
        raise SystemExit(f"Login worked but no token file at {token_file}")
    name = client.get_full_name() if hasattr(client, "get_full_name") else "you"
    print(f"\nLogged in as {name}. Token saved to {token_file}")
    print("\nCopy everything between the lines into the GitHub secret GARMIN_TOKENS_B64:\n")
    print("-" * 60)
    print(base64.b64encode(token_file.read_bytes()).decode())
    print("-" * 60)
    print("\nThen delete the garmin_tokens folder from this computer if you like.")


if __name__ == "__main__":
    os.umask(0o077)
    main()
