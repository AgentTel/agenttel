"""Admin commands, run inside the backend container:

    docker compose exec backend agenttel reset-password admin

    reset-password <username>   give the user a new generated password, printed once; their sign-ins
                                made before end, their failed sign-ins are forgotten where it can
                                reach them (Redis), and their API keys keep working. Exit code 0, 1
                                for no such user, 2 when the password was set but Redis didn't
                                answer, so the failed sign-ins it holds still count

They talk to the database directly, so they work when nobody can sign in.
Needing a shell on the host is the bar for using them.
"""

from __future__ import annotations

import argparse
import asyncio
import sys


async def reset_password(username: str) -> int:
    """Set a new generated password for ``username`` and print it. Returns an exit code (module docstring)."""
    from agenttel_server.auth import login_failures
    from agenttel_server.auth.storage import AuthStorage
    from agenttel_server.config import settings
    from agenttel_server.platform.redis_client import build_client
    from agenttel_server.platform.secrets_bootstrap import generate_password
    from agenttel_server.platform.storage.postgres import PostgresStorage

    storage = PostgresStorage(settings.database_url, min_size=1, max_size=2)
    await storage.initialize()
    try:
        auth = AuthStorage(storage.db)
        found = await auth.get_user_by_username(username)
        if found is None:
            print(f"No user called {username!r}.", file=sys.stderr)
            return 1
        user, _ = found
        password = generate_password()
        await auth.set_password(user.id, password)
        # The counts every instance shares are in Redis: forget them there. Without Redis each server
        # process counts in its own memory, which this command can't reach.
        redis = build_client(settings.redis_url) if settings.redis_url else None
        try:
            forgotten = await login_failures.forget_account(user.id, redis)
        finally:
            if redis is not None:
                await redis.aclose()
    finally:
        await storage.close()

    rule = "=" * 64
    print(f"{rule}\nNew password for {username}: {password}\nThis is shown once.")
    print("Sign-ins made before now have ended. API keys keep working: delete them (DELETE /api/auth/api-keys/{id}) or deactivate the user.")
    if not user.is_active:
        print(f"Note: {username} is deactivated, so they still can't sign in.")
    window = login_failures.WINDOW_SECONDS // 60
    if forgotten == "done":
        print(f"{username}'s failed sign-ins are forgotten.")
    elif forgotten == "no redis":
        print(
            f"{username}'s failed sign-ins aren't forgotten yet: without REDIS_URL the backend counts them in its "
            f"own memory, which this command can't reach. They clear when the backend restarts "
            f"(docker compose restart backend), or within {window} minutes."
        )
    print(rule)
    if forgotten == "failed":
        print(
            f"Couldn't forget {username}'s failed sign-ins: Redis didn't answer. They still count, until "
            f"they clear on their own within {window} minutes. The new password above is set.",
            file=sys.stderr,
        )
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agenttel", description="AgentTel admin commands")
    commands = parser.add_subparsers(dest="command", required=True)
    reset = commands.add_parser("reset-password", help="give a user a new generated password")
    reset.add_argument("username")
    args = parser.parse_args(argv)
    if args.command == "reset-password":
        return asyncio.run(reset_password(args.username))
    return 2


if __name__ == "__main__":
    sys.exit(main())
