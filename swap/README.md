# swap

Runs one command with another model on the Spark, and always brings the
baseline back (mqucifer/model-performance#2, ADR 0004 in mqucifer/project-print).

```
uv run swap <model> --dry-run -- <command>                    # prints every step, changes nothing
uv run swap <model> --engine tensorfold --dry-run -- <command>
uv run swap <model> -- <command>                              # the Sponsor's step: it stops the baseline
uv run swap <model> --hold -- <command>                       # attended: a failure keeps the candidate up
uv run swap --restore                                         # brings the baseline back after a hold
```

`<model>` is the candidate's hub id, such as `Qwen/Qwen3.8-8B`. A path is
refused: every model's weights live in the one cache the containers mount.
`--engine` names one of `config.toml`'s `[engines]`, `sglang` by default.
Everything after `--` is the command, with its own options untouched.

## The baseline

The baseline is production's model on the Spark: the one a swap stops, and the
one it brings back. Since mqucifer/infra#92 it's **Qwen4-35B-A3B** (NVFP4):

| | |
|---|---|
| Container | `qwen4-35b-a3b` |
| Served as | `qwen4-35b-a3b`, which LiteLLM's `crew-*` aliases call |
| Its launch in infra | `compose/spark/qwen4/compose.yaml` (project `spark-qwen4`), restart policy `unless-stopped` |
| In `config.toml` | `[baseline]` |

**Qwen3.8-27B is the fallback**, kept stopped (`qwen3.8-27b-sglang`, from
`compose/spark/sglang/compose.yaml`). The swap never stops or starts it. Its
launch is still what a candidate on the `sglang` engine starts from, with only
the model, served name and container changed. Until mqucifer/model-performance#47
the 27B was the baseline, and the swap stopped and restarted it by that name;
after the cutover that would have started a candidate beside Qwen4, then the 27B
beside both.

The baseline's names are infra's. The preflight reads infra's baseline launch
and refuses unless its `container_name` and `--served-model-name` are the ones
`[baseline]` names; it reads the port from the launch's `--port`. The swap then
stops the container by that name, and the restore starts **that name and no
other**.

If the Sponsor falls back to the 27B (infra's runbook, "Qwen4 and the 27B:
swapping"), the swap refuses until Qwen4 serves again: the 27B is running, and
the baseline isn't. A fallback meant to last changes `[baseline]` here, by pull
request, to the 27B's names and launch.

## Engines

| Engine | For | Its launch in infra | Seed on each request |
|---|---|---|---|
| `sglang` | candidates such as Ornith, from the 27B's record | `compose/spark/sglang/compose.yaml` | no |
| `tensorfold` | the comparison arm on mqucifer/model-performance#4, such as Nemotron Bolt | `compose/spark/tensorfold/compose.yaml` | yes, as its arm was set up; since 1.1.4 an unseeded request draws a fresh seed, so TensorFold isn't deterministic without one |
| `tensorfold-flashnext` | Qwen3.8 Flash-Next on TensorFold 1.1.6 (mqucifer/model-performance#36): no drafter or fp8 cache, 4 streams of 131,072 | `compose/spark/tensorfold/flashnext.yaml` | no |

Each engine serves an OpenAI-compatible API on the baseline's port, so LiteLLM's
`SGLANG_BASE_URL` never changes. **The restore always brings back the
baseline,** whatever the candidate ran on.

## What one run does

| Step | What | Changes the Spark |
|---|---|---|
| preflight | refuse a model that isn't a hub id, or while a `crew tick` runs; refuse a candidate launch that doesn't take its engine's variables, and a baseline launch that doesn't name `[baseline]`'s container and served name, or no port; ssh answers; **the baseline runs, alone, and holds the port** (below); it answers through LiteLLM as `crew-local`; LiteLLM lists `crew-candidate`; Docker on the Spark renders the candidate's launch (`compose config -q`), and the baseline's when `baseline.restore` is `compose` | no |
| swap 1/3 | check the baseline still runs (`docker stop` on a stopped container succeeds, so a stop alone proves nothing), then `docker stop` it by the name the preflight checked. If it stopped meanwhile, the swap refuses, touching nothing | yes |
| swap 2/3 | the engine's launch from infra, sent over ssh on stdin, with only the model changed | yes |
| swap 3/3 | the health wait for `crew-candidate` (below) | no |
| run | the command, on the Mac | no |
| restore 1/3 | remove the candidate (`compose down`, else `docker rm -f`), and check its container is gone | yes |
| restore 2/3 | unless another model container runs, bring back the container swap 1/3 stopped, by that name, as `baseline.restore` says | yes |
| restore 3/3 | the health wait for `crew-local` | no |
| prune list | print the candidate's image (unless the baseline runs it, or a kept container does: `serving.keep_images_of`) and its weights in the cache, to prune once unused | no: nothing is deleted |

**The restore always runs** once the baseline was touched, unless `--hold` holds
(below): after success, a failed command, a candidate that never answered, a
failed stop or start, Ctrl-C, SIGTERM or SIGHUP. While it runs, those signals
are ignored, so a second Ctrl-C can't stop it half-way. If the baseline doesn't
answer afterwards, or another model was running so it wasn't started, the swap
exits 3 and prints the steps to run by hand.

## The baseline serves alone

The infra runbook warns that two models at once can take the Spark under the
10 GiB of memory that must stay free, and freeze it: Qwen4 alone reserves 0.65
of its 121 GiB. And every model server here listens on the one port. So before
anything stops, the preflight refuses unless:

1. **No other model container runs.** `docker ps` lists none of
   `serving.other_models` (the 27B, its v0.5.20 rollback, Qwen4's trial
   container, the image server `spark-image`) or the candidate's
   `spark-candidate`. Containers that aren't models don't count. The swap
   doesn't stop the image server itself: the Sponsor stops it before a swap and
   starts it after, as infra's runbook does around its own swap to the 27B.
2. **The baseline runs.** `docker ps` lists `qwen4-35b-a3b`.
3. **It's what holds the port.** Inside the baseline's container (`docker exec
   ... python3`), which shares the host's network: the socket listening on the
   launch's `--port` is read from `/proc/net/tcp` and `tcp6`, and the check
   passes only if one of the container's own processes holds it. It reads
   files only; nothing connects to the port. Nothing listening yet (Qwen4 still
   loading after a boot) and something else holding it refuse with their own
   reasons.

The restore checks (1) again before it starts the baseline: after a hold, the
Sponsor may have started the 27B by hand, and the restore won't start Qwen4
beside it.

**Every health check goes through LiteLLM on the Mac's :4000.** The config
refuses any other `base_url`. The port is read from infra's baseline launch for
step 3 only; no request is ever sent to it. The candidate serves on the
baseline's port as `crew-candidate`, which LiteLLM's `crew-candidate` alias
points at, so a swap never edits LiteLLM's config.

## Holding the candidate (`--hold`)

For an attended run, where the Sponsor wants to work through a candidate's
setup problems with it still up (mqucifer/model-performance#35). With `--hold`:

| Ending | What happens |
|---|---|
| the candidate doesn't answer through LiteLLM in time, or its container exits while waited on | **held** |
| the candidate's start (`docker compose up`) fails: its image, arguments, memory, or a crash on load | **held**: whatever container was created is kept, with its log |
| the command after `--` exits non-zero | **held** |
| success | restored, as without `--hold` |
| Ctrl-C, SIGTERM, SIGHUP | restored, as without `--hold`: holding is only for a failure the swap itself saw |
| the baseline doesn't stop | restored: nothing else has changed yet |

Held, the swap leaves the candidate as it is (running, or its stopped container
kept for its logs), and prints:

1. what failed;
2. what runs on the Spark (`docker ps -a`). The baseline is stopped, so
   `crew-local` doesn't answer until the restore;
3. the last 80 lines of the candidate's log (`docker logs --tail 80`, over the
   same ssh), with any line that looks like a token or key redacted, or that
   no candidate container was created;
4. the one command that restores, `uv run swap --restore`, with the run's own
   `--config`, `--infra-dir` and `--hosts` when they aren't the defaults.

It then exits 5. `--dry-run --hold` prints the run as usual, then the held path's steps.

**`swap --restore`** runs the swap's own restore and nothing else: remove the
candidate and check it's gone, bring back the baseline infra's launch and
`[baseline]` both name (it refuses, touching nothing, when they differ), unless
another model container runs, and wait until `crew-local` answers through
LiteLLM. It takes no model and no command, and doesn't refuse while a tick runs,
since production is down while held. It exits 0, 2 refused, or 3 with the steps
to run by hand.

## Containers only

Every model server on the Spark runs in a container, from infra's recorded
image and launch, and nothing is installed on the host (the Sponsor's rule,
mqucifer/infra#40). For the swap that means:

- **One weights cache.** `serving.weights_cache`, under the Spark's home (still
  the 27B's folder, which Qwen4 reads from too), is passed to every candidate's
  launch as `WEIGHTS_CACHE`, and each engine's launch must mount it. The model
  is a hub id, so its weights land there and nowhere else.
- **The candidate is removed after its run,** and the restore checks that its
  container is gone. If it isn't, the swap names the `docker rm -f` to run.
- **Its image and weights are listed for pruning,** at the end of every run
  that touched the baseline. The swap deletes neither: another run may still
  use them.

## Restoring the baseline

`baseline.restore` is the Sponsor's choice, made on 2026-10-25 for the 27B
(mqucifer/infra#40): `container`. infra's runbook starts a stopped Qwen4 the
same way. Either mode starts the container the swap stopped, by that name.

| Mode | Runs | Depends on |
|---|---|---|
| `container` (chosen) | `docker start` on the stopped baseline | nothing: the same container comes back. Stopped by hand, Qwen4's `unless-stopped` keeps it down across a reboot, so a held swap never finds it back on top of the candidate |
| `compose` | removes the stopped baseline (`docker rm`, which refuses a running one) and starts infra's launch as recorded | infra's launch; the preflight checks Docker renders it before anything stops |

The 27B's `start-dflash.sh` mode is gone: it started the 27B whatever the
baseline was.

## The health wait

Nothing makes a request to the engine's port, `/health` included. Each poll:

1. **sends one completion through LiteLLM** (`max_tokens` 1), seeded when the
   engine needs a seed. It's a completion rather than a health endpoint, because
   an engine has answered `/health` with 200 while failing every request
   (mqucifer/model-performance#4). A 200 with choices ends the wait;
2. **otherwise reads the container's state over ssh** with `docker inspect`. A
   container that isn't running ends the wait at once, as a failure, rather
   than at the timeout;
3. otherwise sleeps `poll_s` (20 s) and tries again, up to `ready_timeout_s`
   (20 min).

## What the command is told

The command runs with `SWAP_MODEL`, `SWAP_ENGINE`, `SWAP_ALIAS`
(`crew-candidate`) and `SWAP_SEED_REQUIRED` (`1` for `tensorfold`) set, so a
harness sends a seed on each request when the engine needs one.

## What infra's launches must take

The swap starts the candidate from its engine's record (mqucifer/infra#40),
setting only the variables that engine lists in `config.toml`:

| Variable | Engines | Unset (the record's own) | A candidate |
|---|---|---|---|
| `MODEL_PATH` | all | its model | `<model>` |
| `WEIGHTS_CACHE` | all | the 27B's cache | `$HOME/` + `serving.weights_cache`, the same cache |
| `SERVED_MODEL_NAME` | all | e.g. `qwen3.8-27b-sglang`, the 27B's, in sglang's | `crew-candidate` |
| `CONTAINER_NAME` | all | e.g. `qwen3.8-27b-sglang`, the 27B's, in sglang's | `spark-candidate`, so it doesn't clash with the stopped 27B's container |
| `SPECULATIVE_ARGS` | sglang | the 27B's DFlash draft flags, as `${SPECULATIVE_ARGS-...}` | empty: the draft is the 27B's own |

The preflight refuses a launch file that doesn't take its engine's variables.
The baseline's launch takes none: the swap never starts a candidate from it.

## Exit codes

The command's own code, or one of the swap's: 2 refused (nothing touched),
3 the baseline didn't come back, 4 the baseline didn't stop or the candidate
didn't start or answer, 5 held (`--hold`: the candidate is still there, the
baseline isn't back), 130 interrupted. Every ending prints a last line saying
which.

## Settings and secrets

`swap/config.toml` holds names only. The Spark's address is `SPARK_ADDR` in
infra's `$INFRA_HOSTS` (`~/.config/infra/hosts.env`); the ssh user comes from
`~/.ssh/config`, which includes NVIDIA Sync's. The LiteLLM key is
`CREW_LLM_API_KEY` in `~/.config/crew/builders.env`. Both files are read with
`crew_org.config.load_env`,
never exported or printed: messages name the Spark as `$SPARK_ADDR`.

## Tests

`uv run pytest tests/swap`: every ending above against a fake runner, for an
SGLang candidate and a TensorFold arm, with and without `--hold`, `--restore`;
each refusal of the baseline preflight (stopped, beside another model, not
holding the port, named otherwise in infra); the port check's script against a
fake `/proc`; the log redaction, the dry run end to end, and the tick pattern.
No test starts ssh, a request or the command.
