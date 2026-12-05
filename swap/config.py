"""The swap's settings, from `config.toml`, checked before anything runs."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_CONFIG = Path(__file__).with_name("config.toml")
# "container" starts the stopped baseline by name; "compose" recreates it from
# infra's launch. The 27B's start-dflash.sh is gone with the 27B as baseline
# (mqucifer/model-performance#47): it would start the 27B, whatever was stopped.
RESTORE_MODES = ("container", "compose")

# The variables a recorded launch may take. Every engine's must take the
# required ones, so a candidate differs from its launch's own model only in its
# model, takes its own served name and container, and reads its weights from
# the one cache (mqucifer/infra#40).
LAUNCH_VARIABLES = (
    "MODEL_PATH",
    "SERVED_MODEL_NAME",
    "SPECULATIVE_ARGS",
    "CONTAINER_NAME",
    "WEIGHTS_CACHE",
)
REQUIRED_VARIABLES = ("MODEL_PATH", "SERVED_MODEL_NAME", "CONTAINER_NAME", "WEIGHTS_CACHE")


class ConfigError(Exception):
    """A setting that would make the swap unsafe, or can't be used."""


@dataclass(frozen=True)
class Engine:
    name: str
    compose: Path
    variables: tuple[str, ...]
    seed: bool


@dataclass(frozen=True)
class Baseline:
    """Production's model on the Spark: what a swap stops, and brings back.

    Its names are infra's: the preflight refuses unless its launch in infra
    names this container and served name.
    """

    compose: Path
    container: str
    served_name: str
    seed: bool


@dataclass(frozen=True)
class Config:
    addr_key: str
    infra_dir: Path
    engines: dict[str, Engine]
    baseline: Baseline
    other_models: tuple[str, ...]
    candidate_project: str
    candidate_container: str
    candidate_served_name: str
    weights_cache: str
    keep_images_of: tuple[str, ...]
    restore: str
    base_url: str
    baseline_alias: str
    candidate_alias: str
    key_file: Path
    key_name: str
    ready_timeout_s: float
    poll_s: float

    def engine(self, name: str) -> Engine:
        if name not in self.engines:
            raise ConfigError(f"no engine {name!r}; known: {', '.join(sorted(self.engines))}")
        return self.engines[name]

    def launch_path(self, launch: Engine | Baseline) -> Path:
        return self.infra_dir / launch.compose

    @property
    def model_containers(self) -> tuple[str, ...]:
        """Every model container but the baseline: none may run beside it at a swap's start."""
        return (*self.other_models, self.candidate_container)


def load(path: Path = DEFAULT_CONFIG, infra_dir: Path | None = None) -> Config:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    spark, infra, serving, litellm = raw["spark"], raw["infra"], raw["serving"], raw["litellm"]
    baseline = raw["baseline"]
    config = Config(
        addr_key=spark["addr_key"],
        infra_dir=(infra_dir or Path(infra["dir"])).expanduser(),
        engines={
            name: Engine(
                name=name,
                compose=Path(engine["compose"]),
                variables=tuple(engine["variables"]),
                seed=bool(engine["seed"]),
            )
            for name, engine in raw["engines"].items()
        },
        baseline=Baseline(
            compose=Path(baseline["compose"]),
            container=baseline["container"],
            served_name=baseline["served_name"],
            seed=bool(baseline["seed"]),
        ),
        other_models=tuple(serving["other_models"]),
        candidate_project=serving["candidate_project"],
        candidate_container=serving["candidate_container"],
        candidate_served_name=serving["candidate_served_name"],
        weights_cache=serving["weights_cache"],
        keep_images_of=tuple(serving["keep_images_of"]),
        restore=baseline["restore"],
        base_url=litellm["base_url"].rstrip("/"),
        baseline_alias=litellm["baseline_alias"],
        candidate_alias=litellm["candidate_alias"],
        key_file=Path(litellm["key_file"]).expanduser(),
        key_name=litellm["key_name"],
        ready_timeout_s=float(litellm["ready_timeout_s"]),
        poll_s=float(litellm["poll_s"]),
    )
    check(config)
    return config


def check(config: Config) -> None:
    """Refuse settings that would reach around the proxy or clash with the baseline."""
    url = urlparse(config.base_url)
    if url.hostname not in ("localhost", "127.0.0.1") or url.port != 4000:
        raise ConfigError(
            f"litellm.base_url must be the Mac's LiteLLM on :4000, not {config.base_url}: "
            "every check goes through the proxy, never to the Spark's engine"
        )
    if config.restore not in RESTORE_MODES:
        raise ConfigError(
            f"baseline.restore must be one of {RESTORE_MODES}, not {config.restore!r}"
        )
    for name in config.keep_images_of:
        config.engine(name)
    for engine in config.engines.values():
        unknown = set(engine.variables) - set(LAUNCH_VARIABLES)
        missing = set(REQUIRED_VARIABLES) - set(engine.variables)
        if unknown or missing:
            raise ConfigError(
                f"engine {engine.name}: variables must take {', '.join(REQUIRED_VARIABLES)}"
                f" and only {', '.join(LAUNCH_VARIABLES)}"
            )
    cache = Path(config.weights_cache)
    if cache.is_absolute() or ".." in cache.parts or not cache.parts:
        raise ConfigError("serving.weights_cache is a directory under the Spark's home, with no ..")
    if config.baseline.container in config.model_containers:
        raise ConfigError(
            "the baseline's container must not be the candidate's, or among serving.other_models"
        )
    if config.candidate_served_name == config.baseline.served_name:
        raise ConfigError("the candidate's served name must differ from the baseline's")
    if config.candidate_alias == config.baseline_alias:
        raise ConfigError("the candidate's alias must differ from the baseline's")
    if config.poll_s <= 0 or config.ready_timeout_s < config.poll_s:
        raise ConfigError("litellm.poll_s must be positive and below ready_timeout_s")
