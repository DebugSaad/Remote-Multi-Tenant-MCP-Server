"""
Create or update the Keycloak users used by the Phase 9 Locust load test.

Usage:
    python scripts/setup_load_users.py --count 50

Each user is named ``<prefix>001`` .. ``<prefix>050`` and gets the shared
password from ``--password`` (or ``LOAD_TEST_PASSWORD``). The MCP server
provisions the matching tenant row on the user's first authenticated request.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.load_test_common import load_username
from src.mcp_server.config import settings


def _admin_base_url(issuer_url: str) -> str:
    if settings.keycloak_admin_url:
        return settings.keycloak_admin_url.rstrip("/")
    parts = urlsplit(issuer_url.rstrip("/"))
    realm = parts.path.rstrip("/").rsplit("/", 1)[-1] or "mcp"
    return f"{parts.scheme}://{parts.netloc}/admin/realms/{realm}"


def _admin_token_url(issuer_url: str) -> str:
    parts = urlsplit(issuer_url)
    return (
        f"{parts.scheme}://{parts.netloc}/realms/"
        f"{settings.keycloak_admin_realm}/protocol/openid-connect/token"
    )


def _admin_token(client: httpx.Client, issuer_url: str) -> str:
    if not settings.keycloak_admin_password:
        raise RuntimeError("KEYCLOAK_ADMIN_PASSWORD is not configured")
    response = client.post(
        _admin_token_url(issuer_url),
        data={
            "grant_type": "password",
            "client_id": settings.keycloak_admin_client_id,
            "username": settings.keycloak_admin_user,
            "password": settings.keycloak_admin_password,
        },
    )
    response.raise_for_status()
    token = response.json().get("access_token")
    if not token:
        raise RuntimeError("Keycloak admin token response did not include a token")
    return str(token)


def ensure_load_user(
    client: httpx.Client,
    *,
    admin_base: str,
    headers: dict[str, str],
    username: str,
    password: str,
) -> str:
    """Create or update one load-test user and return its Keycloak UUID."""
    lookup = client.get(
        f"{admin_base}/users",
        params={"username": username, "exact": "true"},
        headers=headers,
    )
    lookup.raise_for_status()
    existing = lookup.json()
    if existing:
        user_id = str(existing[0]["id"])
    else:
        create = client.post(
            f"{admin_base}/users",
            json={
                "username": username,
                "email": f"{username}@loadtest.local",
                "firstName": "Load",
                "lastName": username,
                "enabled": True,
                "emailVerified": True,
                "requiredActions": [],
            },
            headers=headers,
        )
        create.raise_for_status()
        location = create.headers.get("location", "")
        user_id = location.rstrip("/").rsplit("/", 1)[-1] if location else ""
        if not user_id:
            lookup = client.get(
                f"{admin_base}/users",
                params={"username": username, "exact": "true"},
                headers=headers,
            )
            lookup.raise_for_status()
            rows = lookup.json()
            if not rows:
                raise RuntimeError(f"Could not resolve Keycloak user id for {username}")
            user_id = str(rows[0]["id"])

    reset = client.put(
        f"{admin_base}/users/{user_id}/reset-password",
        json={"type": "password", "value": password, "temporary": False},
        headers=headers,
    )
    reset.raise_for_status()
    return user_id


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare Keycloak users for the Locust load test.")
    parser.add_argument("--count", type=int, default=int(os.getenv("LOAD_TEST_USERS", "50")))
    parser.add_argument("--prefix", default=os.getenv("LOAD_TEST_USER_PREFIX", "loaduser"))
    parser.add_argument("--password", default=os.getenv("LOAD_TEST_PASSWORD", "loadtest123"))
    parser.add_argument("--issuer-url", default=settings.auth_issuer_url)
    args = parser.parse_args()

    if args.count < 1:
        raise SystemExit("--count must be at least 1")

    admin_base = _admin_base_url(args.issuer_url)
    with httpx.Client(timeout=20.0) as client:
        token = _admin_token(client, args.issuer_url)
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        created = 0
        for index in range(args.count):
            username = load_username(args.prefix, index)
            ensure_load_user(
                client,
                admin_base=admin_base,
                headers=headers,
                username=username,
                password=args.password,
            )
            created += 1
            if created % 10 == 0 or created == args.count:
                print(f"Prepared {created}/{args.count} load-test users (latest: {username})")

    print(f"PASS: {args.count} Keycloak load-test users ready ({args.prefix}001..{load_username(args.prefix, args.count - 1)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
