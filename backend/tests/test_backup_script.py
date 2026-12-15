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
# Postgres's system identifier, set when initdb makes the data folder: each install has its own.
THIS_DATABASE = "7300000000000000001"
ANOTHER_DATABASE = "7300000000000000002"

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


def mark(system_identifier: str) -> str:
    """The first line of each dump: which database it is of, as an SQL comment a restore skips."""
    return f"-- Database system identifier: {system_identifier}\n"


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
        self.system_identifier = tmp_path / "system-identifier"
        self.system_identifier.write_text(THIS_DATABASE + "\n")
        self.queries = tmp_path / "queries"
        self._tool("pg_isready", "exit 0")
        self._tool("pg_dump", f'cat "{self.next_dump}"')
        self._tool("psql", f'echo "$@" >> "{self.queries}"\ncat "{self.system_identifier}"')
        # Only root can give a file to someone else, so this records what it was asked to do.
        self._tool("chown", f'echo "$@" >> "{self.chowns}"')

    def _tool(self, name: str, body: str) -> None:
        tool = self.bin / name
        tool.write_text(f"#!/bin/sh\n{body}\n")
        tool.chmod(0o755)

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        """Under the usual umask, as root's in the container is."""
        return subprocess.run(
            ["bash", "-c", 'umask 022 && exec bash "$0" "$@"', str(BACKUP), *args],
            env={"PATH": f"{self.bin}:{os.environ['PATH']}", "BACKUP_DIR": str(self.dir), **env},
            capture_output=True,
            text=True,
        )

    def files(self) -> list[Path]:
        return sorted(self.dir.glob("agenttel-*.sql.gz"))

    def made_earlier(
        self, seconds_ago: float, contents: str = A_DUMP_WITH_TABLES, of: str | None = THIS_DATABASE
    ) -> Path:
        """A dump an earlier run made of database `of`, named and dated `seconds_ago`.

        `of=None` is a dump an older release made, with no system identifier in it.
        """
        if of is not None:
            contents = mark(of) + contents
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
    assert gzip.decompress(kept.read_bytes()).decode() == mark(THIS_DATABASE) + A_DUMP_WITH_TABLES


def test_a_dump_starts_with_its_databases_system_identifier_and_stays_plain_gzipped_sql(backups):
    """README's restore pipes `gunzip -c` into psql: the first line is an SQL comment, then pg_dump's output."""
    done = backups.run()
    assert done.returncode == 0, done.stdout + done.stderr
    [kept] = backups.files()
    lines = gzip.decompress(kept.read_bytes()).decode().splitlines(keepends=True)
    assert lines[0] == mark(THIS_DATABASE)
    assert lines[0].startswith("-- ")
    assert "".join(lines[1:]) == A_DUMP_WITH_TABLES
    assert "system_identifier FROM pg_control_system()" in backups.queries.read_text()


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
    assert gzip.decompress(newest.read_bytes()).decode() == mark(THIS_DATABASE) + A_DUMP_WITH_TABLES


def test_the_hourly_check_skips_while_this_databases_own_dump_is_under_a_day_old_and_says_so(backups):
    recent = backups.made_earlier(3600)
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    [line] = done.stdout.splitlines()
    assert line.endswith(
        f"] Newest backup of this database with tables is under 24h old ({recent}): not backing up"
    )
    assert backups.files() == [recent]


def test_a_new_install_writes_its_own_first_dump_beside_an_older_installs_recent_one(backups):
    """A second install in the same folder: the older install's dumps aren't this database's."""
    older_install = backups.made_earlier(600, of=ANOTHER_DATABASE)
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Backup complete and verified" in done.stdout
    assert len(backups.files()) == 2
    [first] = [f for f in backups.files() if f != older_install]
    assert gzip.decompress(first.read_bytes()).decode() == mark(THIS_DATABASE) + A_DUMP_WITH_TABLES
    # The older install's dump stays until it is 7 days old.
    assert older_install.exists()


def test_a_dump_from_before_dumps_named_their_database_does_not_stop_the_first_dump(backups):
    """It can't say whose it is, so it isn't counted as this database's; it is kept for 7 days all the same."""
    unmarked = backups.made_earlier(600, of=None)
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert len(backups.files()) == 2
    assert unmarked.exists()
    [first] = [f for f in backups.files() if f != unmarked]
    assert gzip.decompress(first.read_bytes()).decode() == mark(THIS_DATABASE) + A_DUMP_WITH_TABLES


def test_the_hourly_check_backs_up_into_an_empty_folder(backups):
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "older than 24h (or there is none): backing up" in done.stdout
    [first] = backups.files()
    assert gzip.decompress(first.read_bytes()).decode() == mark(THIS_DATABASE) + A_DUMP_WITH_TABLES


def test_the_hourly_check_still_skips_when_another_installs_dump_is_newer_than_this_ones(backups):
    own = backups.made_earlier(3 * 3600)
    backups.made_earlier(600, of=ANOTHER_DATABASE)
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"under 24h old ({own}): not backing up" in done.stdout
    assert len(backups.files()) == 2


def test_a_system_identifier_that_psql_prints_as_negative_still_names_the_database(backups):
    """The column is a signed bigint whose top 32 bits are initdb's Unix time.

    A data folder that initdb makes from 2038-01-19 on has one that psql prints with a minus sign.
    """
    negative = "-9000000000000000001"
    backups.system_identifier.write_text(negative + "\n")
    older_install = backups.made_earlier(600, of=ANOTHER_DATABASE)
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "WARNING" not in done.stdout
    assert "Backup complete and verified" in done.stdout
    [first] = [f for f in backups.files() if f != older_install]
    assert gzip.decompress(first.read_bytes()).decode() == mark(negative) + A_DUMP_WITH_TABLES
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    [line] = done.stdout.splitlines()
    assert line.endswith(f"under 24h old ({first}): not backing up")


@pytest.mark.parametrize("printed", ["", "-", "--1", "1-2", "ERROR:  permission denied"])
def test_anything_but_a_whole_number_from_psql_is_not_taken_as_the_system_identifier(backups, printed):
    backups.system_identifier.write_text(printed + "\n")
    recent = backups.made_earlier(3600, of=ANOTHER_DATABASE)
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "WARNING: couldn't read the database's system identifier" in done.stdout
    assert backups.files() == [recent]


def test_the_hourly_check_waits_for_postgres_before_it_decides_and_says_when_it_is_not_ready(backups):
    """It reads the system identifier from Postgres, so it can't tell whose a recent dump is without it."""
    backups._tool("pg_isready", "exit 2")
    own = backups.made_earlier(600)
    done = backups.run("--if-due", READY_TIMEOUT_SECONDS="0")
    assert done.returncode == 1
    [line] = done.stdout.splitlines()
    assert line.endswith("] ERROR: postgres at postgres not ready after 0s; no backup taken")
    assert backups.files() == [own]


def test_without_the_system_identifier_the_hourly_check_counts_every_dump_with_tables(backups):
    """If psql can't read it, dumps are still taken, and a recent one of any database stops the next."""
    backups._tool("psql", "exit 2")
    recent = backups.made_earlier(3600, of=ANOTHER_DATABASE)
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "WARNING: couldn't read the database's system identifier" in done.stdout
    assert backups.files() == [recent]
    done = backups.run()
    assert done.returncode == 0, done.stdout + done.stderr
    [new] = [f for f in backups.files() if f != recent]
    assert gzip.decompress(new.read_bytes()).decode() == A_DUMP_WITH_TABLES


def test_the_hourly_check_backs_up_once_the_newest_dump_with_tables_is_a_day_old(backups):
    backups.made_earlier(DAY + 3600)
    backups.made_earlier(60, A_DUMP_OF_A_DATABASE_WITH_NO_TABLES)
    done = backups.run("--if-due")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Backup complete and verified" in done.stdout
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
    assert gzip.decompress(new.read_bytes()).decode() == mark(THIS_DATABASE) + A_DUMP_WITH_TABLES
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


@pytest.mark.parametrize("of", [THIS_DATABASE, ANOTHER_DATABASE, None])
@pytest.mark.parametrize(("days_old", "kept"), [
    (8, False),
    (7 + 1 / 24, False),
    (6 + 23 / 24, True),
    (6, True),
    (1, True),
])
def test_it_keeps_seven_days_of_dumps(backups, days_old, kept, of):
    """README: it deletes dumps older than 7 days, whichever database they are of."""
    earlier = backups.made_earlier(days_old * DAY, of=of)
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


def test_the_start_up_line_says_the_check_counts_this_databases_own_backups(backup_service):
    """Compose turns each `$$` into `$`, so the container logs the cron line and the age in hours."""
    script = "\n".join(backup_service["command"])
    [line] = [line.strip() for line in script.splitlines() if "Backup check scheduled" in line]
    assert line == (
        'echo "Backup check scheduled: $$BACKUP_CHECK_CRON (backs up when this database\'s newest backup'
        ' is older than $${BACKUP_MAX_AGE_HOURS}h)"'
    )
