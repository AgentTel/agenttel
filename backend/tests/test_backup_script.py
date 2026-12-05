"""deploy/backup/backup.sh: which dumps it keeps, for how long, and who can read them."""

from __future__ import annotations

import gzip
import os
import stat
import subprocess
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BACKUP = ROOT / "deploy" / "backup" / "backup.sh"
COMPOSE = ROOT / "docker-compose.yml"
DAY = 24 * 60 * 60

A_DUMP_WITH_TABLES = """\
--
-- PostgreSQL database dump
--
CREATE TABLE public.slo_definitions (
    id text NOT NULL
);
COPY public.slo_definitions (id) FROM stdin;
\\.
--
-- PostgreSQL database dump complete
--
"""

# What the first start used to dump: the init script's trigger function, no tables yet.
A_DUMP_OF_A_DATABASE_WITH_NO_TABLES = """\
--
-- PostgreSQL database dump
--
CREATE FUNCTION public.block_destructive_ddl() RETURNS event_trigger
    LANGUAGE plpgsql
    AS $$ BEGIN END $$;
--
-- PostgreSQL database dump complete
--
"""


class Backups:
    """The backups folder, and the script run on it with pg_dump printing `next_dump`."""

    def __init__(self, tmp_path: Path):
        self.dir = tmp_path / "backups"
        self.dir.mkdir()
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.next_dump = tmp_path / "next-dump.sql"
        self.next_dump.write_text(A_DUMP_WITH_TABLES)
        self.chowns = tmp_path / "chowns"
        self._tool("pg_isready", "exit 0")
        self._tool("pg_dump", f'cat "{self.next_dump}"')
        # Only root can give a file to someone else, so this records what it was asked to do.
        self._tool("chown", f'echo "$@" >> "{self.chowns}"')

    def _tool(self, name: str, body: str) -> None:
        tool = self.bin / name
        tool.write_text(f"#!/bin/sh\n{body}\n")
        tool.chmod(0o755)

    def run(self, *args: str) -> subprocess.CompletedProcess:
        """Under the usual umask, as root's in the container is."""
        return subprocess.run(
            ["bash", "-c", 'umask 022 && exec bash "$0" "$@"', str(BACKUP), *args],
            env={"PATH": f"{self.bin}:{os.environ['PATH']}", "BACKUP_DIR": str(self.dir)},
            capture_output=True,
            text=True,
        )

    def files(self) -> list[Path]:
        return sorted(self.dir.glob("agenttel-*.sql.gz"))

    def made_earlier(self, seconds_ago: float, contents: str = A_DUMP_WITH_TABLES) -> Path:
        """A dump an earlier run made, named and dated `seconds_ago`."""
        when = time.time() - seconds_ago
        name = time.strftime("agenttel-%Y%m%d-%H%M%S.sql.gz", time.localtime(when))
        path = self.dir / name
        path.write_bytes(gzip.compress(contents.encode()))
        path.chmod(0o644)
        os.utime(path, (when, when))
        return path


@pytest.fixture
def backups(tmp_path) -> Backups:
    return Backups(tmp_path)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_a_dump_with_tables_is_kept(backups):
    done = backups.run()
    assert done.returncode == 0, done.stdout + done.stderr
    [kept] = backups.files()
    assert gzip.decompress(kept.read_bytes()).decode() == A_DUMP_WITH_TABLES


def test_a_dump_of_a_database_with_no_tables_is_not_kept(backups):
    """Before the backend's first start has made them, there is nothing to back up."""
    backups.next_dump.write_text(A_DUMP_OF_A_DATABASE_WITH_NO_TABLES)
    done = backups.run()
    assert done.returncode == 1
    assert "no tables" in done.stdout
    assert backups.files() == []
    assert list(backups.dir.glob("*.tmp")) == []


def test_the_hourly_check_does_not_count_a_dump_with_no_tables_as_the_days_backup(backups):
    """An older release dumped the empty database at first start, then waited a day."""
    empty = backups.made_earlier(120, A_DUMP_OF_A_DATABASE_WITH_NO_TABLES)
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert len(backups.files()) == 2
    newest = backups.files()[-1]
    assert newest != empty
    assert gzip.decompress(newest.read_bytes()).decode() == A_DUMP_WITH_TABLES


def test_the_hourly_check_does_nothing_while_a_recent_dump_has_tables(backups):
    recent = backups.made_earlier(3600)
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout == ""
    assert backups.files() == [recent]


def test_the_hourly_check_backs_up_once_the_newest_dump_with_tables_is_a_day_old(backups):
    backups.made_earlier(DAY + 3600)
    backups.made_earlier(60, A_DUMP_OF_A_DATABASE_WITH_NO_TABLES)
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert len(backups.files()) == 3


def test_a_dump_and_its_folder_are_readable_only_by_their_owner(backups):
    """A dump holds the JWT secret."""
    backups.dir.chmod(0o755)
    done = backups.run()
    assert done.returncode == 0, done.stdout + done.stderr
    [kept] = backups.files()
    assert mode(kept) == 0o600
    assert mode(backups.dir) == 0o700


def test_a_new_folder_is_readable_only_by_its_owner(backups):
    backups.dir.rmdir()
    done = backups.run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert mode(backups.dir) == 0o700
    assert [mode(f) for f in backups.files()] == [0o600]


def test_a_backup_is_still_kept_on_a_mount_that_refuses_chmod(backups):
    """vfat, or CIFS without unix permissions: the mount sets the modes, and a backup still counts."""
    backups._tool("chmod", 'echo "chmod: $2: Operation not permitted" >&2; exit 1')
    older = backups.made_earlier(3600)
    done = backups.run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert len(backups.files()) == 2
    [new] = [f for f in backups.files() if f != older]
    assert gzip.decompress(new.read_bytes()).decode() == A_DUMP_WITH_TABLES
    assert list(backups.dir.glob("*.tmp")) == []
    warned = [line for line in done.stdout.splitlines() if "WARNING: couldn't make" in line]
    assert [line.split("WARNING: ")[1] for line in warned] == [
        f"couldn't make {path} readable by its owner only" for path in (backups.dir, older, new)
    ]
    assert "Backup complete and verified" in done.stdout


def test_dumps_an_older_release_made_are_made_readable_only_by_their_owner(backups):
    older = backups.made_earlier(3600)
    assert mode(older) == 0o644
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert mode(older) == 0o600


def test_each_dump_belongs_to_whoever_owns_the_backups_folder(backups):
    """So the account that owns ./backups on the host reads them without sudo."""
    older = backups.made_earlier(3600)
    done = backups.run()
    assert done.returncode == 0, done.stdout + done.stderr
    folder = backups.dir.stat()
    owner = f"{folder.st_uid}:{folder.st_gid}"
    given: set[tuple[str, str]] = set()
    for line in backups.chowns.read_text().splitlines():
        to, *files = line.split(" ")
        # The new one is given away before it gets its final name.
        given |= {(to, name.removesuffix(".tmp")) for name in files}
    assert len(backups.files()) == 2
    assert older in backups.files()
    assert {(owner, str(dump)) for dump in backups.files()} <= given


@pytest.mark.parametrize(("days_old", "kept"), [
    (8, False),
    (7 + 1 / 24, False),
    (6 + 23 / 24, True),
    (6, True),
    (1, True),
])
def test_it_keeps_seven_days_of_dumps(backups, days_old, kept):
    """README: it deletes dumps older than 7 days."""
    earlier = backups.made_earlier(days_old * DAY)
    done = backups.run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert earlier.exists() is kept
    assert len(backups.files()) == (2 if kept else 1)


@pytest.fixture
def backup_service() -> dict:
    return yaml.safe_load(COMPOSE.read_text())["services"]["postgres-backup"]


def test_the_first_backup_waits_until_the_backend_has_made_the_tables(backup_service):
    """The backend applies the schema before it answers its health check (main.py lifespan)."""
    assert backup_service["depends_on"]["backend"] == {"condition": "service_healthy"}
    assert backup_service["depends_on"]["postgres"] == {"condition": "service_healthy"}


def test_the_hourly_checks_and_their_failures_go_to_the_container_log(backup_service):
    """`docker compose logs postgres-backup` shows them; a file in the container goes with it."""
    script = "\n".join(backup_service["command"])
    assert "/var/log" not in script
    [cron_line] = [line for line in script.splitlines() if "/etc/crontabs/root" in line]
    assert "backup.sh --if-due > /proc/1/fd/1 2> /proc/1/fd/2" in cron_line
    assert script.rstrip().splitlines()[-1].strip() == "exec crond -f -d 8"
