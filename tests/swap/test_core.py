"""The swap's endings, against a fake runner: each one restores the baseline, or says it didn't."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from swap import core
from swap.config import Config, ConfigError, check, load

from .conftest import BASELINE, FakeRunner, launch

MODEL = "Qwen/Qwen3.8-8B"
COMMAND = ["uv", "run", "bench", "--case", "one"]
THE_27B = "qwen3.8-27b-sglang"

CACHE = '"$HOME"/Qwen3.8-27B-SGLang-DGX-Spark/.cache/huggingface'
ENV = (
    "env MODEL_PATH=Qwen/Qwen3.8-8B SERVED_MODEL_NAME=crew-candidate "
    f"SPECULATIVE_ARGS='' CONTAINER_NAME=spark-candidate WEIGHTS_CACHE={CACHE}"
)
TENSORFOLD_ENV = (
    "env MODEL_PATH=nvidia/Nemotron-3.5-Bolt SERVED_MODEL_NAME=crew-candidate "
    f"CONTAINER_NAME=spark-candidate WEIGHTS_CACHE={CACHE}"
)
FLASHNEXT = "Vontra/Qwen3.8-Flash-Next-MLX-4bit-MTP"
FLASHNEXT_ENV = (
    f"env MODEL_PATH={FLASHNEXT} SERVED_MODEL_NAME=crew-candidate "
    f"CONTAINER_NAME=spark-candidate WEIGHTS_CACHE={CACHE}"
)
CANDIDATE = "docker compose -p spark-candidate -f -"
PREFLIGHT = [
    "ticks?",
    "ssh true",
    "ps?",
    f"holds? {BASELINE} :8888",
    "answers? crew-local",
    "lists? crew-candidate",
    f"ssh {ENV} docker compose -p spark-candidate -f - config -q <sglang",
]
SWAP = [
    f"running? {BASELINE}",
    f"ssh docker stop {BASELINE}",
    f"ssh {ENV} docker compose -p spark-candidate -f - up -d <sglang",
    "answers? crew-candidate",
]
REMOVE = (
    "ssh { docker compose -p spark-candidate down --timeout 60 || docker rm -f spark-candidate; }"
    " && ! docker container inspect spark-candidate >/dev/null 2>&1"
)
RESTORE = [REMOVE, "ps?", f"ssh docker start {BASELINE}", "answers? crew-local"]


COMPOSE_RESTORE = (
    f"{{ docker rm {BASELINE} >/dev/null 2>&1 || true; }} && docker compose -f - up -d"
)


HOLD = [
    "ssh-out docker ps -a --format '{{.Names}}\t{{.Status}}\t{{.Image}}'",
    "ssh docker container inspect spark-candidate >/dev/null 2>&1",
    "ssh-out docker logs --tail 80 spark-candidate 2>&1",
]


def swap(
    runner: FakeRunner,
    config: Config,
    engine: str = "sglang",
    model: str = MODEL,
    hold: bool = False,
) -> int:
    chosen = config.engine(engine)
    return core.swap(
        runner,
        config,
        chosen,
        model,
        COMMAND,
        launch(config, chosen),
        launch(config, config.baseline),
        hold_on_failure=hold,
    )


def ends_with_restore(runner: FakeRunner) -> bool:
    return runner.steps[-len(RESTORE) :] == RESTORE


def test_success_swaps_runs_and_restores(config: Config) -> None:
    runner = FakeRunner()
    assert swap(runner, config) == 0
    assert runner.steps == PREFLIGHT + SWAP + ["run uv run bench --case one"] + RESTORE
    assert runner.command_env == {
        "SWAP_MODEL": MODEL,
        "SWAP_ENGINE": "sglang",
        "SWAP_ALIAS": "crew-candidate",
        "SWAP_SEED_REQUIRED": "0",
    }
    assert runner.messages[-1] == f"swap: the baseline, {BASELINE}, answers again; exiting 0"


def test_the_baseline_is_qwen4_as_infra_names_it() -> None:
    """mqucifer/model-performance#47: production is Qwen4 since mqucifer/infra#92."""
    baseline = load().baseline
    assert str(baseline.compose) == "compose/spark/qwen4/compose.yaml"
    assert baseline.container == "qwen4-35b-a3b"
    assert baseline.served_name == "qwen4-35b-a3b"
    assert THE_27B in load().other_models


def test_no_step_and_no_message_names_the_27b_on_a_swap(config: Config) -> None:
    """A candidate starts from the 27B's record, but nothing stops or starts the 27B."""
    for runner in (FakeRunner(), FakeRunner(never_answers={"crew-candidate"})):
        swap(runner, config)
        assert not any(THE_27B in step for step in runner.steps)
        assert not any(THE_27B in m for m in runner.messages)


def test_tensorfold_arm_starts_its_own_launch_seeds_its_checks_and_restores_the_baseline(
    config: Config,
) -> None:
    runner = FakeRunner()
    assert swap(runner, config, engine="tensorfold", model="nvidia/Nemotron-3.5-Bolt") == 0
    assert (
        runner.steps
        == PREFLIGHT[:-1]
        + [
            # Only the variables TensorFold's launch takes: no speculative draft to empty.
            f"ssh {TENSORFOLD_ENV} docker compose -p spark-candidate -f - config -q <tensorfold",
            f"running? {BASELINE}",
            f"ssh docker stop {BASELINE}",
            f"ssh {TENSORFOLD_ENV} docker compose -p spark-candidate -f - up -d <tensorfold",
            "answers? crew-candidate seeded",
            "run uv run bench --case one",
        ]
        + RESTORE
    )
    assert runner.command_env["SWAP_ENGINE"] == "tensorfold"
    assert runner.command_env["SWAP_SEED_REQUIRED"] == "1"


def test_the_config_loads_both_tensorfold_engines() -> None:
    engines = load().engines
    assert str(engines["tensorfold"].compose) == "compose/spark/tensorfold/compose.yaml"
    flashnext = engines["tensorfold-flashnext"]
    assert str(flashnext.compose) == "compose/spark/tensorfold/flashnext.yaml"
    assert flashnext.variables == engines["tensorfold"].variables
    assert flashnext.seed is False


def test_flashnext_starts_its_own_launch_unseeded_and_restores_the_baseline(
    config: Config,
) -> None:
    runner = FakeRunner()
    assert swap(runner, config, engine="tensorfold-flashnext", model=FLASHNEXT) == 0
    assert (
        runner.steps
        == PREFLIGHT[:-1]
        + [
            f"ssh {FLASHNEXT_ENV} {CANDIDATE} config -q <tensorfold-flashnext",
            f"running? {BASELINE}",
            f"ssh docker stop {BASELINE}",
            f"ssh {FLASHNEXT_ENV} {CANDIDATE} up -d <tensorfold-flashnext",
            "answers? crew-candidate",
            "run uv run bench --case one",
        ]
        + RESTORE
    )
    assert runner.command_env["SWAP_ENGINE"] == "tensorfold-flashnext"
    assert runner.command_env["SWAP_SEED_REQUIRED"] == "0"


def test_compose_restore_recreates_the_baseline_from_its_own_launch(config: Config) -> None:
    runner = FakeRunner()
    config = replace(config, restore="compose")
    assert swap(runner, config, engine="tensorfold") == 0
    assert runner.steps[-2] == f"ssh {COMPOSE_RESTORE} <spark-qwen4"
    assert "ssh docker compose -f - config -q <spark-qwen4" in runner.steps


def test_tensorfold_candidate_that_exits_fails_at_once(config: Config) -> None:
    runner = FakeRunner(never_answers={"crew-candidate"}, exited={"spark-candidate"})
    assert swap(runner, config, engine="tensorfold") == core.CANDIDATE_FAILED
    assert runner.steps.count("answers? crew-candidate seeded") == 1
    assert "running? spark-candidate" in runner.steps
    assert any("spark-candidate isn't running" in m for m in runner.messages)
    assert ends_with_restore(runner)


def test_failed_command_still_restores_and_passes_its_code_on(config: Config) -> None:
    runner = FakeRunner(command_result=7)
    assert swap(runner, config) == 7
    assert ends_with_restore(runner)


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt(), core.Interrupted("SIGTERM")])
def test_interrupt_during_the_command_restores(config: Config, interrupt: BaseException) -> None:
    runner = FakeRunner(command_result=interrupt)
    assert swap(runner, config) == core.INTERRUPTED
    assert ends_with_restore(runner)


def test_sigterm_to_the_swap_restores(config: Config) -> None:
    def terminate(command: str) -> None:
        if "up -d" in command and "MODEL_PATH" in command:
            os.kill(os.getpid(), signal.SIGTERM)

    runner = FakeRunner(on_remote=terminate)
    assert swap(runner, config) == core.INTERRUPTED
    assert not any(step.startswith("run ") for step in runner.steps)
    assert ends_with_restore(runner)


def test_ctrl_c_during_the_restore_is_ignored(config: Config) -> None:
    def interrupt(command: str) -> None:
        if "docker start" in command:
            os.kill(os.getpid(), signal.SIGINT)

    runner = FakeRunner(on_remote=interrupt)
    assert swap(runner, config) == 0
    assert ends_with_restore(runner)
    assert any("SIGINT ignored" in m for m in runner.messages)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_candidate_that_never_answers_skips_the_command_and_restores(config: Config) -> None:
    runner = FakeRunner(never_answers={"crew-candidate"})
    assert swap(runner, config) == core.CANDIDATE_FAILED
    assert not any(step.startswith("run ") for step in runner.steps)
    polls = runner.steps.count("answers? crew-candidate")
    assert polls == int(config.ready_timeout_s // config.poll_s) + 1
    assert runner.steps.count("running? spark-candidate") == polls
    assert ends_with_restore(runner)


def test_candidate_answering_after_a_few_polls_runs_the_command(config: Config) -> None:
    runner = FakeRunner(answers_after={"crew-candidate": 3})
    assert swap(runner, config) == 0
    assert runner.steps.count("answers? crew-candidate") == 4
    assert "run uv run bench --case one" in runner.steps


@pytest.mark.parametrize("failing", ["docker stop", "spark-candidate -f - up -d"])
def test_failed_stop_or_start_restores(config: Config, failing: str) -> None:
    runner = FakeRunner(remote_fails={failing})
    assert swap(runner, config) == core.CANDIDATE_FAILED
    assert not any(step.startswith("run ") for step in runner.steps)
    assert ends_with_restore(runner)


def test_a_baseline_stopped_since_the_preflight_is_refused_and_nothing_restored(
    config: Config,
) -> None:
    """`docker stop` on a stopped container exits 0 (core.py, mqucifer/model-performance#47):
    stopping it would pass silently, and the restore would then start it beside whatever
    holds the port. So the stop is checked first, and nothing is touched."""

    class StoppedMeanwhile(FakeRunner):
        def remote(self, command: str, stdin: bytes | None = None) -> int:
            if "config -q" in command:  # the preflight's last step
                self.exited.add(BASELINE)
            return super().remote(command, stdin)

    runner = StoppedMeanwhile()
    assert swap(runner, config) == core.REFUSED
    assert runner.steps[-1] == f"running? {BASELINE}"
    assert not any("docker stop" in s or "docker start" in s or "up -d" in s for s in runner.steps)
    assert any("stopped since the preflight; nothing touched" in m for m in runner.messages)


def test_restore_that_never_answers_says_so_and_gives_the_manual_steps(config: Config) -> None:
    class BaselineNeverComesBack(FakeRunner):
        def remote(self, command: str, stdin: bytes | None = None) -> int:
            if "docker stop" in command:
                self.never_answers.add("crew-local")
            return super().remote(command, stdin)

    runner = BaselineNeverComesBack()
    assert swap(runner, config) == core.RESTORE_FAILED
    assert any(
        "THE BASELINE DID NOT COME BACK" in m and f"docker start {BASELINE}" in m
        for m in runner.messages
    )


def test_restore_stops_waiting_when_the_baseline_exits(config: Config) -> None:
    class Down(FakeRunner):
        def remote(self, command: str, stdin: bytes | None = None) -> int:
            if "docker stop" in command:
                self.never_answers.add("crew-local")
                self.exited.add(BASELINE)
            return super().remote(command, stdin)

    runner = Down()
    assert swap(runner, config) == core.RESTORE_FAILED
    assert runner.steps.count("answers? crew-local") == 2  # the preflight's, and one poll
    assert runner.steps[-1] == f"running? {BASELINE}"


def test_failed_candidate_removal_still_restores(config: Config) -> None:
    runner = FakeRunner(remote_fails={"down --timeout"})
    assert swap(runner, config) == 0
    assert ends_with_restore(runner)


@pytest.mark.parametrize(
    ("runner", "reason"),
    [
        (FakeRunner(ticks=True), "tick is running"),
        (FakeRunner(remote_fails={"true"}), "doesn't answer ssh"),
        (FakeRunner(never_answers={"crew-local"}), "nothing to restore to"),
        (FakeRunner(listed=False), "no crew-candidate alias"),
    ],
)
def test_preflight_refuses_and_touches_nothing(
    config: Config, runner: FakeRunner, reason: str
) -> None:
    assert swap(runner, config) == core.REFUSED
    assert any(reason in m for m in runner.messages)
    assert not any(
        "docker stop" in step or "docker start" in step or "up -d" in step for step in runner.steps
    )


@pytest.mark.parametrize(
    ("runner", "reason"),
    [
        # The cutover hasn't happened, or the Sponsor fell back to the 27B: Qwen4 is stopped.
        (
            FakeRunner(running={THE_27B}),
            f"{THE_27B} running on the Spark: no model may run beside the baseline, {BASELINE}",
        ),
        (FakeRunner(running=set()), f"the baseline, {BASELINE}, isn't running on the Spark"),
        # Another model beside the baseline: memory under the Spark's floor.
        (FakeRunner(running={BASELINE, THE_27B}), f"{THE_27B} running on the Spark"),
        (FakeRunner(running={BASELINE, "spark-image"}), "spark-image running on the Spark"),
        (FakeRunner(running={BASELINE, "spark-candidate"}), "spark-candidate running on the Spark"),
        (FakeRunner(running={BASELINE, "qwen4-trial"}), "qwen4-trial running on the Spark"),
        # The baseline runs, but isn't what serves on the port.
        (FakeRunner(holder=core.ANOTHER_HOLDS), f"something other than {BASELINE} holds :8888"),
        (FakeRunner(holder=core.NOTHING_LISTENS), "nothing listens on :8888 yet"),
        (FakeRunner(holder=127), f"couldn't check what holds :8888 from inside {BASELINE}"),
        (FakeRunner(ps_fails=True), "Docker on the Spark didn't list its containers"),
    ],
)
def test_preflight_refuses_unless_the_baseline_alone_serves(
    config: Config, runner: FakeRunner, reason: str
) -> None:
    """mqucifer/model-performance#47: the baseline runs, holds the port, and runs alone."""
    assert swap(runner, config) == core.REFUSED
    assert any(reason in m for m in runner.messages), runner.messages
    assert not any(
        "docker stop" in step or "docker start" in step or "up -d" in step for step in runner.steps
    )
    assert "answers? crew-local" not in runner.steps  # refused before the proxy's checks


def test_unrelated_containers_beside_the_baseline_dont_refuse(config: Config) -> None:
    runner = FakeRunner(running={BASELINE, "node-exporter"})
    assert swap(runner, config) == 0


def test_the_port_is_read_from_infras_baseline_launch(config: Config) -> None:
    other = launch(config, config.baseline).replace("--port 8888", "--port 30001")
    runner = FakeRunner()
    sglang = config.engine("sglang")
    core.swap(runner, config, sglang, MODEL, COMMAND, launch(config, sglang), other)
    assert f"holds? {BASELINE} :30001" in runner.steps


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            ("container_name: qwen4-35b-a3b", f"container_name: {THE_27B}"),
            f"names container {THE_27B!r}, not 'qwen4-35b-a3b'",
        ),
        (
            ("--served-model-name qwen4-35b-a3b", f"--served-model-name {THE_27B}"),
            f"names served name {THE_27B!r}, not 'qwen4-35b-a3b'",
        ),
        (("--port 8888", ""), "states no --port"),
    ],
)
def test_a_baseline_launch_infra_doesnt_name_so_is_refused_before_ssh(
    config: Config, change: tuple[str, str], reason: str
) -> None:
    baseline_text = launch(config, config.baseline).replace(*change)
    runner = FakeRunner()
    sglang = config.engine("sglang")
    code = core.swap(runner, config, sglang, MODEL, COMMAND, launch(config, sglang), baseline_text)
    assert code == core.REFUSED
    assert any(reason in m for m in runner.messages)
    assert runner.steps == ["ticks?"]


def test_launch_names_read_a_variables_default_and_skip_comments(config: Config) -> None:
    assert core.launch_names(launch(config, config.engine("sglang"))) == {
        "container": THE_27B,
        "served_name": THE_27B,
        "port": "8888",
    }
    # qwen4.yaml quotes the trial's served name in a comment; its own is read.
    assert core.launch_names(launch(config, config.baseline))["served_name"] == BASELINE


def test_a_tick_is_checked_before_anything_else(config: Config) -> None:
    runner = FakeRunner(ticks=True)
    swap(runner, config)
    assert runner.steps == ["ticks?"]


def test_launch_without_the_variables_is_refused(config: Config) -> None:
    runner = FakeRunner()
    bare = "name: sglang\nservices:\n  sglang:\n    command: --model-path ${MODEL_PATH}\n"
    sglang = config.engine("sglang")
    baseline_text = launch(config, config.baseline)
    assert core.swap(runner, config, sglang, MODEL, COMMAND, bare, baseline_text) == core.REFUSED
    assert any(
        "sglang launch doesn't take SERVED_MODEL_NAME, SPECULATIVE_ARGS, CONTAINER_NAME,"
        " WEIGHTS_CACHE" in m
        for m in runner.messages
    )
    assert runner.steps == ["ticks?"]


def test_tensorfold_launch_needs_no_speculative_variable(config: Config) -> None:
    assert (
        core.check_launch(launch(config, config.engine("tensorfold")), config.engine("tensorfold"))
        == []
    )


@pytest.mark.parametrize(
    ("mode", "command"),
    [
        ("container", f"ssh docker start {BASELINE}"),
        ("compose", f"ssh {COMPOSE_RESTORE} <spark-qwen4"),
    ],
)
def test_restore_modes_start_the_baseline_it_stopped(
    config: Config, mode: str, command: str
) -> None:
    runner = FakeRunner()
    assert swap(runner, replace(config, restore=mode)) == 0
    assert runner.steps[-2] == command


def test_the_27bs_start_script_is_no_restore_mode(config: Config) -> None:
    with pytest.raises(ConfigError, match="baseline.restore"):
        check(replace(config, restore="start-dflash"))


def test_the_restore_starts_the_name_the_swap_stopped(config: Config) -> None:
    """Restore takes the name it's given, never one of its own (mqucifer/model-performance#47)."""
    runner = FakeRunner()
    assert core.restore(runner, config, "", "some-baseline")
    assert "ssh docker start some-baseline" in runner.steps
    assert runner.steps[-1] == "answers? crew-local"
    assert core.restore_baseline(config, "x") == "docker start x"


@pytest.mark.parametrize("other", [THE_27B, "spark-image", "spark-candidate"])
def test_the_restore_wont_start_the_baseline_beside_another_model(
    config: Config, other: str
) -> None:
    class AnotherStarted(FakeRunner):
        """Someone starts another model while the candidate runs."""

        def run(self, argv: object, env: object) -> int:
            self.running.add(other)
            return super().run(argv, env)  # type: ignore[arg-type]

    runner = AnotherStarted()
    assert swap(runner, config) == core.RESTORE_FAILED
    assert "ssh docker start" not in " ".join(runner.steps)
    assert any(f"not starting {BASELINE}: {other} running" in m for m in runner.messages)
    assert any("THE BASELINE DID NOT COME BACK" in m for m in runner.messages)


def test_model_is_quoted_for_the_remote_shell(config: Config) -> None:
    command = core.start_candidate(config, config.engine("sglang"), "org/model;rm -rf ~")
    assert "MODEL_PATH='org/model;rm -rf ~'" in command


def test_liveness_reads_dockers_state_not_the_engine(config: Config) -> None:
    command = core.still_running("spark-candidate")
    assert "docker inspect" in command and "8888" not in command and "curl" not in command


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8888",  # the engine's port
        "http://spark:4000",  # any host but the Mac
        "http://localhost:4001",
    ],
)
def test_checks_never_reach_around_the_proxy(config: Config, url: str) -> None:
    with pytest.raises(ConfigError, match="through the proxy"):
        check(replace(config, base_url=url))


@pytest.mark.parametrize("engine", ["sglang", "tensorfold", "tensorfold-flashnext"])
def test_only_the_holder_check_names_the_engines_port(config: Config, engine: str) -> None:
    runner = FakeRunner(command_result=1, answers_after={"crew-candidate": 2})
    swap(runner, config, engine=engine)
    assert [step for step in runner.steps if "8888" in step] == [f"holds? {BASELINE} :8888"]


def test_the_holder_check_sends_nothing_to_the_port() -> None:
    command = core.holds_port(BASELINE, "8888")
    assert command.startswith(f"docker exec {BASELINE} python3 -c ")
    for word in ("curl", "connect", "socket.socket", "http"):
        assert word not in command


def fake_proc(root: Path, listens: dict[int, str], holds: list[str]) -> Path:
    """A /proc as the baseline's container sees it: the host's sockets, its own processes."""
    (root / "net").mkdir(parents=True)
    head = (
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
        "   uid  timeout inode\n"
    )
    rows = [
        f"   {n}: 00000000:{port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000"
        f"     0        0 {inode} 1 0000000000000000 100 0 0 10 0"
        for n, (port, inode) in enumerate(listens.items())
    ]
    rows.append(
        "   9: 0100007F:22B8 0100007F:D431 01 00000000:00000000 00:00000000 00000000"
        "     0        0 999 1 0000000000000000 20 4 30 10 -1"
    )  # an established connection to the port: not its listener
    (root / "net" / "tcp").write_text(head + "\n".join(rows) + "\n")
    (root / "1" / "fd").mkdir(parents=True)
    for n, target in enumerate(holds):
        os.symlink(target, root / "1" / "fd" / str(n))
    return root


@pytest.mark.parametrize(
    ("listens", "holds", "code"),
    [
        ({8888: "4242"}, ["socket:[4242]"], core.HOLDS),
        ({8888: "4242"}, ["socket:[999]", "/dev/null"], core.ANOTHER_HOLDS),
        ({30000: "4242"}, ["socket:[4242]"], core.NOTHING_LISTENS),
        ({}, [], core.NOTHING_LISTENS),
    ],
)
def test_the_holder_script_finds_whose_socket_listens(
    tmp_path: Path, listens: dict[int, str], holds: list[str], code: int
) -> None:
    proc = fake_proc(tmp_path / "proc", listens, holds)
    done = subprocess.run(
        [sys.executable, "-I", "-c", core.HOLDER_SCRIPT, "8888", str(proc)], check=False
    )
    assert done.returncode == code


def test_unknown_engine_is_refused(config: Config) -> None:
    with pytest.raises(ConfigError, match="no engine 'vllm'"):
        config.engine("vllm")


def test_engine_without_the_required_variables_is_refused(config: Config) -> None:
    broken = replace(config.engine("tensorfold"), variables=("MODEL_PATH",))
    with pytest.raises(ConfigError, match="tensorfold"):
        check(replace(config, engines={**config.engines, "tensorfold": broken}))


def test_candidate_cannot_take_the_baselines_container_or_name(config: Config) -> None:
    with pytest.raises(ConfigError):
        check(replace(config, candidate_container=config.baseline.container))
    with pytest.raises(ConfigError):
        check(replace(config, other_models=(config.baseline.container,)))
    with pytest.raises(ConfigError):
        check(replace(config, candidate_served_name=config.baseline.served_name))


@pytest.mark.parametrize("model", ["m", "/home/x/weights", "./local", "a/b/c", "org/model;rm"])
def test_a_model_that_isnt_a_hub_id_is_refused_first(config: Config, model: str) -> None:
    runner = FakeRunner()
    assert swap(runner, config, model=model) == core.REFUSED
    assert any("must be a hub id" in m for m in runner.messages)
    assert runner.steps == []


def test_a_launch_docker_wont_render_is_refused_before_the_baseline_stops(config: Config) -> None:
    runner = FakeRunner(remote_fails={"config -q"})
    assert swap(runner, config) == core.REFUSED
    assert any("won't render infra's sglang launch for the candidate" in m for m in runner.messages)
    assert not any("docker stop" in step or "up -d" in step for step in runner.steps)


def test_compose_restore_is_refused_when_the_baselines_launch_wont_render(config: Config) -> None:
    class BaselineWontRender(FakeRunner):
        def remote(self, command: str, stdin: bytes | None = None) -> int:
            if command == core.accepts_baseline():
                self.steps.append("ssh renders the baseline?")
                return 1
            return super().remote(command, stdin)

    runner = BaselineWontRender()
    assert swap(runner, replace(config, restore="compose")) == core.REFUSED
    assert any("launch for the baseline" in m for m in runner.messages)
    assert not any("docker stop" in step for step in runner.steps)


def test_a_candidate_still_there_after_removal_is_named(config: Config) -> None:
    runner = FakeRunner(remote_fails={"docker container inspect"})
    assert swap(runner, config) == 0
    assert any("docker rm -f spark-candidate" in m for m in runner.messages)
    assert ends_with_restore(runner)


def test_the_candidates_weights_are_listed_for_pruning_and_nothing_deleted(config: Config) -> None:
    runner = FakeRunner(command_result=1)
    swap(runner, config)
    listed = next(m for m in runner.messages if m.startswith("prune once unused"))
    cache = "~/Qwen3.8-27B-SGLang-DGX-Spark/.cache/huggingface"
    assert f"weights {cache}/models--Qwen--Qwen3.8-8B" in listed
    # sglang's image is the 27B fallback's, though not the baseline's: it stays.
    assert "image" not in listed.split(":", 1)[1]
    assert not any("rmi" in step or "prune" in step for step in runner.steps)


def test_another_engines_image_is_listed_for_pruning(config: Config) -> None:
    runner = FakeRunner()
    swap(runner, config, engine="tensorfold", model="nvidia/Nemotron-3.5-Bolt")
    listed = next(m for m in runner.messages if m.startswith("prune once unused"))
    assert "image tensorfold:test" in listed


@pytest.mark.parametrize("cache", ["/abs/cache", "../out", ""])
def test_the_weights_cache_stays_under_the_sparks_home(config: Config, cache: str) -> None:
    with pytest.raises(ConfigError, match="weights_cache"):
        check(replace(config, weights_cache=cache))


def test_hold_keeps_a_candidate_that_never_answers(config: Config) -> None:
    runner = FakeRunner(never_answers={"crew-candidate"})
    assert swap(runner, config, hold=True) == core.HELD
    assert not any(step.startswith("run ") for step in runner.steps)
    assert not any("down --timeout" in step or "docker start" in step for step in runner.steps)
    assert runner.steps[-3:] == HOLD
    assert any(
        "HOLDING" in m and "crew-candidate didn't answer through LiteLLM in 1200s" in m
        for m in runner.messages
    )
    assert any(f"the baseline, {BASELINE}, is stopped" in m for m in runner.messages)
    assert runner.messages[-1].endswith("To bring the baseline back: uv run swap --restore")
    assert core.HELD not in (0, core.REFUSED, core.RESTORE_FAILED, core.CANDIDATE_FAILED)


def test_hold_keeps_a_candidate_that_exited_for_its_logs(config: Config) -> None:
    runner = FakeRunner(
        never_answers={"crew-candidate"}, exited={"spark-candidate"}, logs="CUDA out of memory\n"
    )
    assert swap(runner, config, engine="tensorfold", hold=True) == core.HELD
    assert runner.steps[-3:] == HOLD
    assert any("spark-candidate isn't running" in m and "HOLDING" in m for m in runner.messages)
    assert "CUDA out of memory" in runner.messages
    assert any("spark-candidate\tExited (1)" in m for m in runner.messages)


def test_hold_keeps_the_candidate_when_the_command_fails(config: Config) -> None:
    runner = FakeRunner(command_result=7)
    assert swap(runner, config, hold=True) == core.HELD
    assert runner.steps[-4:] == ["run uv run bench --case one", *HOLD]
    assert any("the command exited 7: uv run bench --case one" in m for m in runner.messages)


def test_hold_redacts_the_candidates_log(config: Config) -> None:
    secret = "hf_" + "aB3" * 12
    runner = FakeRunner(command_result=1, logs=f"started\nHF_TOKEN={secret}\nready\n")
    swap(runner, config, hold=True)
    assert not any(secret in m for m in runner.messages)
    assert f"started\n{core.REDACTED}\nready" in runner.messages


def test_success_with_hold_still_restores(config: Config) -> None:
    runner = FakeRunner()
    assert swap(runner, config, hold=True) == 0
    assert runner.steps == PREFLIGHT + SWAP + ["run uv run bench --case one"] + RESTORE


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt(), core.Interrupted("SIGHUP")])
def test_a_signal_with_hold_still_restores(config: Config, interrupt: BaseException) -> None:
    runner = FakeRunner(command_result=interrupt)
    assert swap(runner, config, hold=True) == core.INTERRUPTED
    assert ends_with_restore(runner)
    assert not any(step.startswith("ssh-out") for step in runner.steps)


def test_sigterm_with_hold_while_the_candidate_starts_restores(config: Config) -> None:
    def terminate(command: str) -> None:
        if "up -d" in command and "MODEL_PATH" in command:
            os.kill(os.getpid(), signal.SIGTERM)

    runner = FakeRunner(on_remote=terminate, never_answers={"crew-candidate"})
    assert swap(runner, config, hold=True) == core.INTERRUPTED
    assert ends_with_restore(runner)


def test_hold_restores_after_a_failed_stop(config: Config) -> None:
    """The baseline didn't stop: nothing else has changed yet, so there's nothing to hold."""
    runner = FakeRunner(remote_fails={"docker stop"})
    assert swap(runner, config, hold=True) == core.CANDIDATE_FAILED
    assert ends_with_restore(runner)


def test_hold_keeps_a_failed_start_and_its_container(config: Config) -> None:
    runner = FakeRunner(remote_fails={"spark-candidate -f - up -d"}, logs="OOM on load\n")
    assert swap(runner, config, hold=True) == core.HELD
    assert runner.steps[-4:] == [
        f"ssh {ENV} docker compose -p spark-candidate -f - up -d <sglang",
        *HOLD,
    ]
    assert not any("down --timeout" in step or "docker start" in step for step in runner.steps)
    assert any(
        "HOLDING" in m and "the candidate's start on sglang exited 1" in m for m in runner.messages
    )
    assert "OOM on load" in runner.messages
    assert runner.messages[-1].endswith("To bring the baseline back: uv run swap --restore")


def test_hold_on_a_failed_start_says_when_no_container_was_created(config: Config) -> None:
    runner = FakeRunner(remote_fails={"spark-candidate -f - up -d", "docker container inspect"})
    assert swap(runner, config, hold=True) == core.HELD
    assert runner.steps[-2:] == HOLD[:2]  # no docker logs
    assert "swap: no container spark-candidate was created; no log to show" in runner.messages
    assert not any("down --timeout" in step or "docker start" in step for step in runner.steps)


def test_restore_alone_runs_the_restore_steps_and_checks_crew_local(config: Config) -> None:
    runner = FakeRunner(ticks=True)  # production is down while held: a tick doesn't refuse it
    assert core.restore_only(runner, config, launch(config, config.baseline)) == 0
    assert runner.steps == RESTORE
    assert runner.messages[-1] == f"swap: the baseline, {BASELINE}, answers again; exiting 0"


def test_restore_alone_that_never_answers_gives_the_manual_steps(config: Config) -> None:
    runner = FakeRunner(never_answers={"crew-local"}, exited={BASELINE})
    assert core.restore_only(runner, config, launch(config, config.baseline)) == core.RESTORE_FAILED
    assert runner.steps == [*RESTORE, f"running? {BASELINE}"]
    assert any("THE BASELINE DID NOT COME BACK" in m for m in runner.messages)


def test_restore_alone_wont_start_the_baseline_beside_the_27b(config: Config) -> None:
    """After a hold, the Sponsor may have fallen back to the 27B by hand."""
    runner = FakeRunner(running={THE_27B})
    assert core.restore_only(runner, config, launch(config, config.baseline)) == core.RESTORE_FAILED
    assert runner.steps == [REMOVE, "ps?"]
    assert any(f"not starting {BASELINE}: {THE_27B} running" in m for m in runner.messages)


def test_restore_alone_refuses_a_baseline_infra_no_longer_names(config: Config) -> None:
    text = launch(config, config.baseline).replace(
        "container_name: qwen4-35b-a3b", f"container_name: {THE_27B}"
    )
    runner = FakeRunner()
    assert core.restore_only(runner, config, text) == core.REFUSED
    assert runner.steps == []


@pytest.mark.parametrize(
    "line",
    [
        "HF_TOKEN=hf_abcdefgh12345678",
        "api_key: sk-proj-abcdef123456",
        "Authorization: Bearer abcdefghij",
        "password = hunter22",
        "loaded aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE3fG",
    ],
)
def test_lines_that_look_like_a_token_or_key_are_redacted(line: str) -> None:
    assert core.redact(f"before\n{line}\nafter") == f"before\n{core.REDACTED}\nafter"


@pytest.mark.parametrize(
    "line",
    [
        "Decode batch. #running-req: 1, #token: 512, gen throughput (token/s): 38.2",
        "max_total_num_tokens=262144, chunked_prefill_size=8192",
        "Downloading nvidia/Nemotron-3.5-Bolt-Instruct-FP8-Dynamic-120B-A12B",
        "image sha256:" + "0123456789abcdef" * 4,
    ],
)
def test_an_engines_ordinary_lines_stay(line: str) -> None:
    assert core.redact(line) == line
