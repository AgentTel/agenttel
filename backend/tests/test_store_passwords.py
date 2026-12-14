"""A default install's store passwords: settled once by deploy/secrets/init.sh, read from files."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agenttel_server.config import Settings

ROOT = Path(__file__).resolve().parents[2]
INIT = ROOT / "deploy" / "secrets" / "init.sh"
BACKUP = ROOT / "deploy" / "backup" / "backup.sh"
COMPOSE = ROOT / "docker-compose.yml"
OLD_DEFAULTS = {
    "postgres": "agenttel_dev",
    "redis": "agenttel_redis_dev",
    "clickhouse": "agenttel_clickhouse_dev",
}
STORES = tuple(OLD_DEFAULTS)


class Install:
    """The volumes the script sees, and a way to run it. Only root can chown, so that's stubbed."""

    def __init__(self, tmp_path: Path):
        self.secrets = tmp_path / "secrets"
        self.stores = tmp_path / "stores"
        for store in STORES:
            (self.secrets / store).mkdir(parents=True)
            (self.stores / store).mkdir(parents=True)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        chown = bin_dir / "chown"
        chown.write_text("#!/bin/sh\nexit 0\n")
        chown.chmod(0o755)
        self.path = f"{bin_dir}:{os.environ['PATH']}"

    def run(self, **env: str) -> str:
        result = subprocess.run(
            ["sh", str(INIT)],
            env={"PATH": self.path, "SECRETS_DIR": str(self.secrets), "STORES_DIR": str(self.stores), **env},
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout + result.stderr

    def password(self, store: str) -> str:
        return (self.secrets / store / "password").read_text()

    def has_data(self, store: str) -> None:
        (self.stores / store / "PG_VERSION").write_text("16")


@pytest.fixture
def install(tmp_path) -> Install:
    return Install(tmp_path)


def test_a_fresh_install_gets_long_different_random_passwords(install, tmp_path):
    install.run()
    passwords = [install.password(store) for store in STORES]
    assert all(re.fullmatch(r"[0-9a-f]{64}", password) for password in passwords)
    assert len(set(passwords)) == 3

    other = tmp_path / "other"
    other.mkdir()
    another = Install(other)
    another.run()
    assert not set(passwords) & {another.password(store) for store in STORES}


def test_the_second_start_keeps_them_even_with_data_now_in_the_volumes(install):
    install.run()
    first = {store: install.password(store) for store in STORES}
    for store in STORES:
        install.has_data(store)
    output = install.run()
    assert {store: install.password(store) for store in STORES} == first
    assert "old shared default" not in output


def test_a_value_set_in_the_environment_wins_for_that_password_only(install):
    install.run(REDIS_PASSWORD="from-dot-env")
    assert install.password("redis") == "from-dot-env"
    assert re.fullmatch(r"[0-9a-f]{64}", install.password("postgres"))
    assert re.fullmatch(r"[0-9a-f]{64}", install.password("clickhouse"))


def test_a_value_set_in_the_environment_wins_over_data_and_a_file(install):
    install.run()
    install.has_data("postgres")
    install.run(POSTGRES_PASSWORD="from-dot-env")
    assert install.password("postgres") == "from-dot-env"


def test_a_value_taken_out_of_the_environment_stays(install):
    """The store still has it: Postgres would lock the backend out of a volume made with it."""
    install.run(POSTGRES_PASSWORD="from-dot-env")
    install.has_data("postgres")
    install.run()
    assert install.password("postgres") == "from-dot-env"


def test_any_character_is_written_as_it_is(install):
    awkward = "p@ss/w:rd%40 'q' \"d\" $x\\"
    install.run(CLICKHOUSE_PASSWORD=awkward)
    assert install.password("clickhouse") == awkward


def test_data_with_no_file_keeps_the_old_default_for_that_store_only(install):
    install.has_data("postgres")
    output = install.run()
    assert install.password("postgres") == OLD_DEFAULTS["postgres"]
    assert re.fullmatch(r"[0-9a-f]{64}", install.password("redis"))
    assert re.fullmatch(r"[0-9a-f]{64}", install.password("clickhouse"))
    assert "WARNING: postgres is on the old shared default" in output
    assert "WARNING: redis" not in output


@pytest.mark.parametrize("store", STORES)
def test_each_store_keeps_its_old_default_and_keeps_saying_so(install, store):
    install.has_data(store)
    assert f"WARNING: {store} is on the old shared default" in install.run()
    assert install.password(store) == OLD_DEFAULTS[store]
    assert f"WARNING: {store} is on the old shared default" in install.run()
    assert install.password(store) == OLD_DEFAULTS[store]


def test_it_never_prints_a_password(install):
    install.has_data("postgres")
    output = install.run(REDIS_PASSWORD="from-dot-env")
    for store in STORES:
        assert install.password(store) not in output
    output = install.run()
    for store in STORES:
        assert install.password(store) not in output


def test_only_the_owner_and_the_reader_group_can_read_them(install):
    install.run()
    for store in STORES:
        assert stat.S_IMODE((install.secrets / store / "password").stat().st_mode) == 0o440
        assert stat.S_IMODE((install.secrets / store).stat().st_mode) == 0o750
        assert not (install.secrets / store / "password.tmp").exists()


@pytest.fixture
def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text())["services"]


def mounted_secrets(service: dict) -> set[str]:
    mounts = (m for m in service.get("volumes", []) if isinstance(m, str) and "-secret:" in m)
    found = set()
    for mount in mounts:
        assert mount.endswith(":ro")
        found.add(mount.split("-secret:")[0])
    return found


def test_compose_has_no_default_passwords_left():
    text = COMPOSE.read_text()
    for old_default in OLD_DEFAULTS.values():
        assert old_default not in text


@pytest.mark.parametrize(("service", "secrets"), [
    ("postgres", {"postgres"}),
    ("postgres-backup", {"postgres"}),
    ("redis", {"redis"}),
    ("clickhouse", {"clickhouse"}),
    ("backend", {"postgres", "redis", "clickhouse"}),
    ("ingest", {"postgres", "redis"}),
])
def test_each_service_mounts_only_the_passwords_it_needs(compose, service, secrets):
    assert mounted_secrets(compose[service]) == secrets


@pytest.mark.parametrize("service", ["traffic-generator", "frontend"])
def test_the_rest_mount_none(compose, service):
    assert mounted_secrets(compose[service]) == set()


@pytest.mark.parametrize("service", ["postgres", "redis", "clickhouse", "backend", "ingest"])
def test_it_runs_first_and_a_changed_password_reaches_the_service(compose, service):
    dependency = compose[service]["depends_on"]["secrets-init"]
    assert dependency == {"condition": "service_completed_successfully", "restart": True}


@pytest.mark.parametrize("service", ["backend", "ingest"])
def test_the_non_root_services_are_in_the_reader_group(compose, service):
    gid = re.search(r"^READER_GID=(\d+)$", INIT.read_text(), re.M).group(1)
    assert compose[service]["group_add"] == [gid]


def test_the_one_shot_uses_an_image_the_stack_already_has(compose):
    assert compose["secrets-init"]["image"] == compose["redis"]["image"]


@pytest.mark.parametrize("contents", [None, ""])
def test_redis_wont_start_with_no_password_on_file(compose, tmp_path, contents):
    file = tmp_path / "password"
    if contents is not None:
        file.write_text(contents)
    _, _, command = compose["redis"]["command"]
    command = command.replace("$$", "$").replace("/run/secrets/redis/password", str(file))

    done = subprocess.run(["sh", "-c", command], capture_output=True, text=True)

    assert done.returncode != 0
    assert "docker-entrypoint.sh: not found" not in done.stderr  # it never got as far as starting


@pytest.mark.parametrize(("contents", "started"), [(None, False), ("", False), ("a1b2c3", True)])
def test_clickhouse_wont_start_with_no_password_on_file(compose, tmp_path, contents, started):
    file = tmp_path / "password"
    if contents is not None:
        file.write_text(contents)
    entrypoint = tmp_path / "entrypoint.sh"
    entrypoint.write_text(f"#!/bin/sh\ntouch {tmp_path}/started\n")
    entrypoint.chmod(0o755)
    kind, flag, command = compose["clickhouse"]["entrypoint"]
    command = command.replace("/run/secrets/clickhouse/password", str(file)).replace("/entrypoint.sh", str(entrypoint))

    subprocess.run([kind, flag, command], check=False)

    assert (tmp_path / "started").exists() is started


def test_shell_scripts_stay_lf_on_any_checkout():
    assert "*.sh text eol=lf" in (ROOT / ".gitattributes").read_text()


def test_the_redis_healthcheck_fails_when_auth_does(compose):
    assert "grep -q PONG" in " ".join(compose["redis"]["healthcheck"]["test"])


@pytest.mark.parametrize("password", ["a1b2c3", "-starts-with-a-dash"])
def test_the_clickhouse_healthcheck_keeps_the_password_out_of_the_process_list(compose, tmp_path, password):
    file = tmp_path / "password"
    file.write_text(password)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    client = bin_dir / "clickhouse-client"
    client.write_text('#!/bin/sh\nprintf %s "$*" > "$OUT.argv"\nprintf %s "$CLICKHOUSE_PASSWORD" > "$OUT.env"\n')
    client.chmod(0o755)
    kind, command = compose["clickhouse"]["healthcheck"]["test"]
    assert kind == "CMD-SHELL"
    # Compose turns $$ into $ before the container's shell sees it.
    command = command.replace("$$", "$").replace("/run/secrets/clickhouse/password", str(file))

    subprocess.run(
        ["sh", "-c", command],
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "OUT": str(tmp_path / "seen")},
        check=True,
    )

    assert password not in command
    assert password not in (tmp_path / "seen.argv").read_text()
    assert (tmp_path / "seen.env").read_text() == password


def settings_with_files(tmp_path: Path, **passwords: str) -> Settings:
    files = {}
    for name, password in passwords.items():
        path = tmp_path / name
        path.write_text(password)
        files[f"{name}_file"] = str(path)
    return Settings(
        _env_file=None,
        database_url="postgresql://agenttel@postgres:5432/agenttel",
        redis_url="redis://redis:6379/0",
        **files,
    )


def test_settings_put_the_passwords_in_the_urls(tmp_path):
    settings = settings_with_files(
        tmp_path, database_password="db-secret", redis_password="redis-secret", clickhouse_admin_password="ch-secret",
    )
    assert settings.database_url == "postgresql://agenttel:db-secret@postgres:5432/agenttel"
    assert settings.redis_url == "redis://:redis-secret@redis:6379/0"
    assert settings.clickhouse_admin_password == "ch-secret"


def test_a_password_is_encoded_so_the_url_still_parses(tmp_path):
    from urllib.parse import unquote, urlsplit

    awkward = "p@ss/w:rd%40#?"
    settings = settings_with_files(tmp_path, database_password=awkward, redis_password=awkward)
    for url, username in ((settings.database_url, "agenttel"), (settings.redis_url, "")):
        parts = urlsplit(url)
        assert unquote(parts.password) == awkward
        assert (parts.username or "") == username
        assert parts.hostname in {"postgres", "redis"}


def test_a_trailing_newline_in_a_hand_written_file_isnt_part_of_the_password(tmp_path):
    settings = settings_with_files(tmp_path, clickhouse_admin_password="ch-secret\n")
    assert settings.clickhouse_admin_password == "ch-secret"


def test_with_no_files_the_urls_are_left_alone():
    settings = Settings(_env_file=None, database_url="postgresql://u:p@h:5432/d", redis_url="redis://:p@h:6379/0")
    assert settings.database_url == "postgresql://u:p@h:5432/d"
    assert settings.redis_url == "redis://:p@h:6379/0"


def test_a_missing_file_stops_startup_and_names_it(tmp_path):
    missing = tmp_path / "nope"
    with pytest.raises(ValueError, match="nope"):
        Settings(_env_file=None, database_password_file=str(missing))


def test_alembic_gets_the_password_from_the_file_with_percent_signs_intact(tmp_path):
    """`docker compose exec backend alembic ...` reads DATABASE_URL itself, without the password."""
    password_file = tmp_path / "password"
    password_file.write_text("p%40ss@word")
    # In a process of its own: env.py sets up logging for the whole process.
    script = """
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory

config = Config("alembic.ini")
script = ScriptDirectory.from_config(config)
with EnvironmentContext(config, script, fn=lambda rev, context: [], as_sql=True):
    script.run_env()
print(config.get_main_option("sqlalchemy.url"))
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT / "backend",
        env={
            **os.environ,
            "DATABASE_URL": "postgresql://agenttel@postgres:5432/agenttel",
            "DATABASE_PASSWORD_FILE": str(password_file),
        },
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "postgresql://agenttel:p%2540ss%40word@postgres:5432/agenttel"


def test_a_backup_reads_the_password_from_the_file(tmp_path):
    password_file = tmp_path / "password"
    password_file.write_text("db-secret")
    seen = tmp_path / "seen"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "pg_isready").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "psql").write_text("#!/bin/sh\necho 7300000000000000001\n")
    (bin_dir / "pg_dump").write_text(
        f'#!/bin/sh\nprintf %s "$PGPASSWORD" > {seen}\n'
        'echo "CREATE TABLE public.t (id text);"\necho "-- PostgreSQL database dump complete"\n'
    )
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    result = subprocess.run(
        ["bash", str(BACKUP)],
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "BACKUP_DIR": str(tmp_path / "backups"),
            "PGPASSWORD_FILE": str(password_file),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert seen.read_text() == "db-secret"
    assert "db-secret" not in result.stdout + result.stderr
    assert list((tmp_path / "backups").glob("agenttel-*.sql.gz"))
