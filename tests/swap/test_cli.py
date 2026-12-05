"""The command line, and the dry run end to end: every step printed, nothing run."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from swap import cli, core, runners

from .conftest import FIXTURES

REAL_TICKS = runners.ticks_running
REAL_INFRA_COMMIT = cli.infra_commit


@pytest.fixture
def infra(tmp_path: Path) -> Path:
    """An infra checkout's layout, holding each engine's fixture launch and the baseline's."""
    for folder, fixture in (("sglang", "sglang"), ("tensorfold", "tensorfold"), ("qwen4", "qwen4")):
        launch = tmp_path / f"compose/spark/{folder}/compose.yaml"
        launch.parent.mkdir(parents=True)
        launch.write_text((FIXTURES / f"{fixture}.yaml").read_text())
    flashnext = tmp_path / "compose/spark/tensorfold/flashnext.yaml"
    flashnext.write_text((FIXTURES / "tensorfold-flashnext.yaml").read_text())
    return tmp_path


@pytest.fixture(autouse=True)
def nothing_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test here starts ssh, the command, or a request: the real runner can't be built."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError(f"a dry run ran something: {args}")

    monkeypatch.setattr(runners.RealRunner, "__init__", refuse)
    monkeypatch.setattr(cli, "infra_commit", lambda infra_dir: "abc1234")
    monkeypatch.setattr(runners, "ticks_running", lambda: False)


def test_dry_run_prints_every_step_in_order(
    infra: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["Qwen/Qwen3.8-8B", "--dry-run", "--infra-dir", str(infra), "--", "bench", "-x"]
    code = cli.main(argv)
    assert code == 0
    err = capsys.readouterr().err
    expected = [
        "[dry-run] ssh $SPARK_ADDR: true",
        "[dry-run] ssh $SPARK_ADDR: docker ps --format '{{.Names}}'",
        "docker exec qwen4-35b-a3b python3 -c",
        "model=crew-local",
        "has crew-candidate",
        "config -q   < compose/spark/sglang/compose.yaml",
        "swap 1/3: stop the baseline (qwen4-35b-a3b)",
        "docker stop qwen4-35b-a3b",
        "swap 2/3: start Qwen/Qwen3.8-8B on sglang",
        "MODEL_PATH=Qwen/Qwen3.8-8B SERVED_MODEL_NAME=crew-candidate SPECULATIVE_ARGS=''",
        "up -d   < compose/spark/sglang/compose.yaml",
        "swap 3/3: wait until crew-candidate answers",
        "model=crew-candidate",
        "SWAP_SEED_REQUIRED=0 bench -x",
        "restore 1/3: remove the candidate",
        "restore 2/3: bring back the baseline, qwen4-35b-a3b (container)",
        "docker ps --format '{{.Names}}'",
        "docker start qwen4-35b-a3b",
        "restore 3/3: wait until crew-local answers",
        "prune once unused (nothing was deleted): weights",
        "the baseline, qwen4-35b-a3b, answers again; exiting 0",
    ]
    position = 0
    for line in expected:
        found = err.find(line, position)
        assert found >= 0, f"missing, or out of order: {line}"
        position = found + len(line)
    assert "qwen3.8-27b-sglang" not in err


def test_dry_run_of_a_tensorfold_arm(infra: Path, capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["nvidia/Bolt", "--engine", "tensorfold", "--dry-run", "--infra-dir", str(infra)]
    assert cli.main([*argv, "--", "bench"]) == 0
    err = capsys.readouterr().err
    assert "up -d   < compose/spark/tensorfold/compose.yaml" in err
    assert "SPECULATIVE_ARGS" not in err
    assert "model=crew-candidate with a seed" in err
    assert "SWAP_ENGINE=tensorfold" in err and "SWAP_SEED_REQUIRED=1" in err
    assert "restore 2/3: bring back the baseline, qwen4-35b-a3b" in err


def test_dry_run_of_flash_next(infra: Path, capsys: pytest.CaptureFixture[str]) -> None:
    model = "Vontra/Qwen3.8-Flash-Next-MLX-4bit-MTP"
    argv = [model, "--engine", "tensorfold-flashnext", "--dry-run", "--infra-dir", str(infra)]
    assert cli.main([*argv, "--", "bench"]) == 0
    err = capsys.readouterr().err
    variables = (
        f"MODEL_PATH={model} SERVED_MODEL_NAME=crew-candidate CONTAINER_NAME=spark-candidate"
    )
    expected = [
        "config -q   < compose/spark/tensorfold/flashnext.yaml",
        "swap 2/3: start Vontra/Qwen3.8-Flash-Next-MLX-4bit-MTP on tensorfold-flashnext",
        variables,
        "up -d   < compose/spark/tensorfold/flashnext.yaml",
        "model=crew-candidate\n",
        "SWAP_ENGINE=tensorfold-flashnext",
        "restore 2/3: bring back the baseline, qwen4-35b-a3b",
    ]
    position = 0
    for line in expected:
        found = err.find(line, position)
        assert found >= 0, f"missing, or out of order: {line}"
        position = found + len(line)
    assert "compose/spark/tensorfold/compose.yaml" not in err
    assert "SPECULATIVE_ARGS" not in err and "with a seed" not in err
    assert "SWAP_SEED_REQUIRED=0" in err


def test_unknown_engine_is_refused(infra: Path, capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["m", "--engine", "vllm", "--dry-run", "--infra-dir", str(infra), "--", "x"]
    assert cli.main(argv) == core.REFUSED
    assert "no engine 'vllm'" in capsys.readouterr().err


def test_dry_run_refuses_while_a_tick_runs(
    infra: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(runners, "ticks_running", lambda: True)
    code = cli.main(["org/m", "--dry-run", "--infra-dir", str(infra), "--", "bench"])
    assert code == core.REFUSED
    assert "tick is running" in capsys.readouterr().err


def test_missing_infra_record_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["m", "--dry-run", "--infra-dir", str(tmp_path), "--", "x"]) == core.REFUSED
    assert "sglang launch isn't at" in capsys.readouterr().err


@pytest.mark.parametrize("restoring", [False, True])
def test_a_missing_baseline_launch_is_refused(
    infra: Path, capsys: pytest.CaptureFixture[str], restoring: bool
) -> None:
    """infra's Qwen4 launch is what the baseline's names are checked against (mqucifer/infra#92)."""
    (infra / "compose/spark/qwen4/compose.yaml").unlink()
    argv = ["--restore"] if restoring else ["org/m", "--", "x"]
    assert cli.main([*argv[:1], "--dry-run", "--infra-dir", str(infra), *argv[1:]]) == core.REFUSED
    assert "baseline launch isn't at" in capsys.readouterr().err


def test_real_run_without_the_spark_address_is_refused(
    infra: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hosts = tmp_path / "hosts.env"
    hosts.write_text("# no values yet\n")
    code = cli.main(["org/m", "--infra-dir", str(infra), "--hosts", str(hosts), "--", "x"])
    assert code == core.REFUSED
    err = capsys.readouterr().err
    assert "SPARK_ADDR not set" in err and "SPARK_USER" not in err


def test_dry_run_with_hold_prints_the_held_path_too(
    infra: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["Qwen/Qwen3.8-8B", "--hold", "--dry-run", "--infra-dir", str(infra), "--", "bench"]
    assert cli.main(argv) == 0
    err = capsys.readouterr().err
    restored = err.find("the baseline, qwen4-35b-a3b, answers again; exiting 0")
    held = err.find("with --hold, if the candidate doesn't start or answer, or the command fails")
    assert 0 <= restored < held
    tail = err[held:]
    assert "hold 1/2: what runs on the Spark" in tail and "docker ps -a" in tail
    assert "hold 2/2" in tail and "docker logs --tail 80 spark-candidate" in tail
    assert f"uv run swap --restore --infra-dir {infra}" in tail


def test_dry_run_of_the_restore(infra: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--restore", "--dry-run", "--infra-dir", str(infra)]) == 0
    err = capsys.readouterr().err
    expected = [
        "restore 1/3: remove the candidate",
        "docker compose -p spark-candidate down",
        "restore 2/3: bring back the baseline, qwen4-35b-a3b (container)",
        "docker start qwen4-35b-a3b",
        "restore 3/3: wait until crew-local answers",
        "model=crew-local",
        "the baseline, qwen4-35b-a3b, answers again; exiting 0",
    ]
    position = 0
    for line in expected:
        found = err.find(line, position)
        assert found >= 0, f"missing, or out of order: {line}"
        position = found + len(line)


def test_restore_without_the_spark_address_is_refused(
    infra: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hosts = tmp_path / "hosts.env"
    hosts.write_text("# no values yet\n")
    argv = ["--restore", "--infra-dir", str(infra), "--hosts", str(hosts)]
    assert cli.main(argv) == core.REFUSED
    assert "SPARK_ADDR not set" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv", [["--restore", "m"], ["--restore", "--", "x"], ["--restore", "--hold"], ["--hold"]]
)
def test_restore_takes_no_model_command_or_hold(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        cli.parse(argv)


def test_the_commands_own_options_stay_its_own() -> None:
    args = cli.parse(["m", "--dry-run", "--", "bench", "--dry-run", "--", "-x"])
    assert args.dry_run is True
    assert args.command == ["bench", "--dry-run", "--", "-x"]


@pytest.mark.parametrize("argv", [["m"], ["m", "--"], ["two words", "--", "x"]])
def test_bad_arguments(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        cli.parse(argv)


@pytest.mark.parametrize(
    ("command_line", "is_tick"),
    [
        ("uv run crew tick --repo sprint-metrics", True),
        ("/u/crew/.venv/bin/python /u/crew/.venv/bin/crew tick --repo x", True),
        ("/u/.local/bin/uv run --directory /u/crew crew tick", True),
        ("crew tick", True),
        ('/bin/zsh -c while pgrep -f "bin/crew tick" >/dev/null; do sleep 15; done', False),
        ("/u/.venv/bin/python /u/.venv/bin/swap m -- crew tick", False),
        (f"pgrep -f {runners.TICK_PATTERN}", False),
        ("uv run crew ticker", False),
        ("uv run crew status", False),
    ],
)
def test_tick_pattern_matches_a_tick_and_nothing_that_mentions_one(
    command_line: str, is_tick: bool
) -> None:
    """pgrep -f takes an extended regex; this one reads the same in Python's re."""
    import re

    assert bool(re.search(runners.TICK_PATTERN, command_line)) is is_tick


@pytest.mark.parametrize(("others", "running"), [("", False), ("4242\n", True)])
def test_tick_check_ignores_this_process(
    monkeypatch: pytest.MonkeyPatch, others: str, running: bool
) -> None:
    import os

    found = f"{os.getpid()}\n{os.getppid()}\n{others}"
    done = subprocess.CompletedProcess([], 0, stdout=found, stderr="")
    monkeypatch.setattr(runners.subprocess, "run", lambda *a, **k: done)
    assert REAL_TICKS() is running


def test_infra_commit_names_the_launchs_commit(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "compose.yaml").write_text("name: x\n")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x")
    assert REAL_INFRA_COMMIT(tmp_path).isalnum()
    (tmp_path / "compose.yaml").write_text("name: y\n")
    assert REAL_INFRA_COMMIT(tmp_path).endswith("with local changes")
    assert REAL_INFRA_COMMIT(tmp_path / "missing") == "unknown"
