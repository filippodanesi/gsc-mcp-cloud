#!/usr/bin/env python3
"""
Run this once on your own computer to authorise read-only access to Search Console.
It opens a browser for the Google sign-in and prints the three values the server needs.

    pip install google-auth-oauthlib
    python get_refresh_token.py path/to/client_secret.json

The values are printed only in your terminal. Paste them into the host's
environment variables; do not commit them or share them.
"""

import json
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python get_refresh_token.py path/to/client_secret.json")

    with open(sys.argv[1], encoding="utf-8") as handle:
        client = json.load(handle)
    if "installed" not in client:
        raise SystemExit("This file is not a 'Desktop app' OAuth client. Create one of that type.")

    flow = InstalledAppFlow.from_client_secrets_file(sys.argv[1], SCOPES)
    # access_type=offline and prompt=consent make Google return a refresh token.
    credentials = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    if not credentials.refresh_token:
        raise SystemExit("Google returned no refresh token. Run the script again.")

    print("\nSet these three variables on the host:\n")
    print(f"GSC_CLIENT_ID={credentials.client_id}")
    print(f"GSC_CLIENT_SECRET={credentials.client_secret}")
    print(f"GSC_REFRESH_TOKEN={credentials.refresh_token}")


if __name__ == "__main__":
    main()
