"""ClickHouse migration files are numbered from 0001 without a gap or a duplicate.

``run_migrations`` records each file by its number and skips a number already recorded. So a second file with
the same number never runs on a database that has the first, and a file that fills a gap runs after the
later ones there but before them on a new database.
"""

from __future__ import annotations

from itertools import count
from pathlib import Path

import pytest

from agenttel_server.platform.telemetry_store.clickhouse import migrate


def check_numbers() -> list[int]:
    """The files' numbers, or an AssertionError naming the file at fault and the number to use."""
    names = [path.name for path in migrate.MIGRATIONS_DIR.glob("*.sql")]
    used = {int(match.group(1)) for match in map(migrate._FILE.match, names) if match}
    free = next(number for number in count(1) if number not in used)
    after_the_last = f"after the last one, {free:04d}"
    try:
        files = migrate.migration_files()
    except ValueError as exc:
        raise AssertionError(f"{exc}: number it {after_the_last}") from exc
    previous = "the start"
    for expected, (number, path) in enumerate(files, start=1):
        if number == 0:
            raise AssertionError(f"{path.name} is numbered below 0001: number it {after_the_last}")
        if number < expected:
            raise AssertionError(f"{previous} and {path.name} have the same number: number the new one {after_the_last}")
        if number > expected:
            raise AssertionError(
                f"{path.name} comes after {previous}, but {free:04d} is missing: put {free:04d} back if it was "
                f"removed or renamed, or if {path.name} is new, number it {free:04d}",
            )
        previous = path.name
    return [number for number, _ in files]


@pytest.fixture
def folder(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", tmp_path)
    return tmp_path


def add(folder: Path, *names: str) -> None:
    for name in names:
        (folder / name).write_text("SELECT 1;\n")


def test_the_migrations_are_numbered_without_a_gap():
    numbers = check_numbers()
    assert numbers
    assert numbers == list(range(1, len(numbers) + 1))


def test_a_placeholder_name_fails(folder):
    add(folder, "0001_a.sql", "0XX_b.sql")
    with pytest.raises(AssertionError, match=r"0XX_b\.sql"):
        check_numbers()


def test_a_gap_fails(folder):
    add(folder, "0001_a.sql", "0002_b.sql", "0004_d.sql")
    with pytest.raises(AssertionError, match=r"0004_d\.sql comes after 0002_b\.sql, but 0003 is missing"):
        check_numbers()


@pytest.mark.parametrize("new", ["0002_a_new.sql", "0002_z_new.sql"])
def test_a_duplicate_fails_and_names_both_files(folder, new):
    add(folder, "0001_a.sql", "0002_kept.sql", new)
    first, second = sorted(["0002_kept.sql", new])
    with pytest.raises(AssertionError) as failure:
        check_numbers()
    assert str(failure.value) == (
        f"{first} and {second} have the same number: number the new one after the last one, 0003"
    )


@pytest.mark.parametrize("wrong", ["0XX_new.sql", "0000_new.sql", "0001_new.sql", "0002-new.sql", "NEXT"])
@pytest.mark.parametrize("last", [2, 5])
def test_a_failure_says_which_number_to_use(folder, last, wrong):
    if wrong == "NEXT":  # the right number, in a name the migrations refuse
        wrong = f"{last + 1:04d}_New.sql"
    add(folder, *(f"{number:04d}_kept.sql" for number in range(1, last + 1)), wrong)
    with pytest.raises(AssertionError, match=f"number (it|the new one) after the last one, {last + 1:04d}$"):
        check_numbers()


def test_a_file_numbered_too_high_is_given_the_missing_number(folder):
    add(folder, "0001_a.sql", "0002_b.sql", "0009_new.sql")
    with pytest.raises(AssertionError, match=r"if 0009_new\.sql is new, number it 0003$"):
        check_numbers()
