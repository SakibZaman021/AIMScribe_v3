"""
The lab backlog released at night only (pipeline-backlog.sh, 2 Dec 2026), run
for real with a stand-in docker that records the SQL it is given and answers
with the rows we choose. Needs bash and date; elsewhere it is skipped.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"),
                                reason="needs bash (Linux CI)")


def _run(tmp_path: Path, *args: str, rows: int = 3, **env_extra) -> tuple:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "sql.log"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        f'cat >> "{log.as_posix()}"; printf "%s\\n" "$@" >> "{log.as_posix()}"\n'
        f'for i in $(seq 1 {rows}); do echo 1; done\n',
        encoding="utf-8", newline="\n")
    docker.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", **env_extra)
    done = subprocess.run(["bash", str(HERE / "pipeline-backlog.sh"), *args], env=env,
                          capture_output=True, text=True, timeout=30,
                          stdin=subprocess.DEVNULL)
    return done, (log.read_text(encoding="utf-8") if log.exists() else "")


def test_at_night_it_releases_clinic_by_clinic_doctor_by_doctor_day_by_day(tmp_path):
    done, sql = _run(tmp_path, PIPELINE_BACKLOG_FROM="0", PIPELINE_BACKLOG_UNTIL="24")
    assert done.returncode == 0, done.stderr
    assert "released 3" in done.stdout
    assert "ORDER BY s.hospital_id, s.doctor_id, s.session_date, s.start_time" in sql
    assert "next_try_at = now()" in sql and "backlog released at night" in sql
    assert "20 - (SELECT" in sql
    assert "150 - (SELECT" in sql


def test_by_day_released_but_untaken_jobs_are_held_again(tmp_path):
    done, sql = _run(tmp_path, rows=2, PIPELINE_BACKLOG_FROM="0", PIPELINE_BACKLOG_UNTIL="0")
    assert done.returncode == 0, done.stderr
    assert "held again until tonight: 2" in done.stdout
    assert "next_try_at = '2099-01-01'" in sql and "next_try_at = now()" not in sql


def test_nothing_to_do_prints_nothing(tmp_path):
    done, _ = _run(tmp_path, rows=0, PIPELINE_BACKLOG_FROM="0", PIPELINE_BACKLOG_UNTIL="24")
    assert done.returncode == 0 and done.stdout == ""


def test_the_limits_must_be_numbers(tmp_path):
    done, sql = _run(tmp_path, PIPELINE_BACKLOG_READY="5; DROP TABLE x")
    assert done.returncode == 2 and sql == ""


def test_status_reads_only(tmp_path):
    done, sql = _run(tmp_path, "status", rows=1)
    assert done.returncode == 0
    assert "UPDATE" not in sql and "held: " in sql


# ---- pipeline-report.sh: the owner's log (2 Dec 2026); it only reads ----

def _report(tmp_path: Path, *args: str) -> tuple:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "sql.log"
    docker = bin_dir / "docker"
    docker.write_text("#!/usr/bin/env bash\n"
                      f'printf "%s\n" "$@" >> "{log.as_posix()}"\necho "OK"\n',
                      encoding="utf-8", newline="\n")
    docker.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
               PIPELINE_REPORT_DIR=str(tmp_path / "out"))
    done = subprocess.run(["bash", str(HERE / "pipeline-report.sh"), *args], env=env,
                          capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    return done, (log.read_text(encoding="utf-8") if log.exists() else "")


def test_the_report_only_reads(tmp_path):
    done, sql = _report(tmp_path)
    assert done.returncode == 0, done.stderr
    for word in ("UPDATE", "DELETE", "INSERT", "DROP"):
        assert word not in sql.upper().replace("UPDATED_AT", "")


def test_the_daily_file_is_written_for_the_day_asked(tmp_path):
    done, sql = _report(tmp_path, "csv", "2026-12-02")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "out" / "2026-12-02.csv").exists()
    assert "'2026-12-02'" in sql and "COPY (" in sql
    bad, _ = _report(tmp_path, "csv", "2026-12-02'; DROP TABLE x; --")
    assert bad.returncode == 2


def test_find_takes_only_an_id_and_only_reads(tmp_path):
    done, sql = _report(tmp_path, "find", "c85dcf3e")
    assert done.returncode == 0, done.stderr
    assert "ILIKE '%c85dcf3e%'" in sql and "UPDATE" not in sql.upper().replace("UPDATED_AT", "")
    bad, _ = _report(tmp_path, "find", "x'; DROP TABLE y; --")
    assert bad.returncode == 2


def test_today_also_writes_today_csv(tmp_path):
    done, _ = _report(tmp_path, "csv", "today")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "out" / "today.csv").exists()
