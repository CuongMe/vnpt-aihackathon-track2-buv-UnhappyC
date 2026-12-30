# UnhappyC harness for VNPT AI Hackathon 2026, Track 2

This is team UnhappyC's agent harness for Track 2, "The Builder". It drives the three VNPT AI models (V Flash, V Swift and V Pro) through office work on files, web applications and a virtual desktop. The current version is 2.3.3.

The repository holds the harness, its tests and our evaluation data. To run it you also need the organizers' starter kit, which contains the example and public tasks, and the team's API key.

If you are new here, start with the tutorial. If you already have the harness running, the how-to guides cover common jobs, the reference lists options and files, and the explanation describes how it works and where it still fails.

## Tutorial: your first run

In this tutorial you will install the harness into the kit and solve one easy example task. You need Linux or WSL, Docker running, and a kit that passes `track2 doctor` with `.env.team` in its root folder.

First, download the harness and install Tesseract with its Vietnamese data. The harness uses it to read text in images.

```bash
git clone https://github.com/CuongMe/vnpt-aihackathon-track2-buv-UnhappyC.git ~/harness-unhappyc
sudo apt install -y tesseract-ocr tesseract-ocr-vie
```

Next, go to the root of the kit, activate the environment where you installed it, and copy the files in. If the kit already has folders named `harness`, `tests` or `evals`, rename them first so the two versions do not mix.

```bash
cd path/to/kit
source .venv/bin/activate
pip install openpyxl pdfplumber
cp -r ~/harness-unhappyc/{harness,tests,evals,evaluate.py} .
```

Now run the task.

```bash
track2 run -p tasks/examples -i d2.tra-nhieu-ma.s0004 --agent-import-path harness.agent:HarnessAgent --ak round=1 -n 1 --job-name first-run
```

When it finishes, check the score.

```bash
grep -o '"reward": *[0-9.]*' jobs/first-run/*__*/result.json
```

A reward of 1.0 means the task was solved and your setup works.

## How-to guides

All commands run from the root of the kit. Give every run a new `--job-name`.

### Run all the example tasks

Leave out `-i` to run the six examples, which are the only tasks with a local grader.

```bash
track2 run -p tasks/examples --agent-import-path harness.agent:HarnessAgent --ak round=1 -n 1 --job-name examples
```

### Run a public task

Public tasks come without a grader. Replace the task name with any folder in `tasks/public`.

```bash
track2 run -p tasks/public -i d2.max-theo-nhom.s0101 --agent-import-path harness.agent:HarnessAgent --ak round=1 -n 1 --job-name public-one
```

### Score a run

`evaluate.py` prints one line per task with the result, tokens, time and number of steps. It reads the job folder only and calls no model.

```bash
python evaluate.py jobs/public-one
```

It uses the kit's grader for example tasks and our hand-made answers for 25 public tasks. For any other public task you have to read the output and judge it yourself.

### Check a code change without spending tokens

The checks run a linter, a type checker, the unit tests and a scan for leaked keys. They use a fake gateway, so no real model is called.

```bash
pip install ruff pyright
bash tests/check.sh
```

Add `full` to also run the harness inside real task containers. This needs Docker and still costs no tokens.

```bash
bash tests/check.sh full
```

Passing these checks means the code runs correctly. It says nothing about how well the models solve tasks, so follow up with a real run on a few of them.

### Try V Pro as the main model

Add `--ak main=pro` to any of the commands above.

### Investigate a failed run

Open the task's folder inside `jobs/<job-name>/`. Compare the files in `artifacts/app/output/` with what the task asked for, then read `agent/trajectory.json` to find the step where the model went wrong. For desktop tasks, `agent/screens/` shows what the model saw. When you report a problem to the team, include the task name, the harness version and the trajectory file.

### Update to a newer version

This deletes the copies inside the kit, so save any changes you made there first.

```bash
git -C ~/harness-unhappyc pull
rm -rf harness tests evals
cp -r ~/harness-unhappyc/{harness,tests,evals,evaluate.py} .
```

## Reference

### Options

| Option | Effect |
|---|---|
| `--ak round=1` | Applies the round 1 quota. Without it the harness assumes the higher round 2 quota. |
| `--ak main=pro` | Uses V Pro as the main model. The default is `swift`. |
| `-n 1` | Runs one task at a time. The kit's default is 2. |
| `-k 3` | Runs each task three times, to check stability. |

### Output of a run

Each attempt is stored in `jobs/<job-name>/<task>__<id>/`.

| Path | Content |
|---|---|
| `result.json` | Timing, errors, and the reward for example tasks |
| `agent/trajectory.json` | Every model step and tool result |
| `agent/screens/` | Screenshots, for desktop tasks only |
| `artifacts/app/output/` | The files the harness produced |

### Harness files

The entry point is `harness.agent:HarnessAgent`. All files below are in `harness/`.

| File | Responsibility |
|---|---|
| `agent.py` | Main loop, time limit, history compaction |
| `model.py` | Model calls, quota, gateway errors, trajectory |
| `tools.py` | Tools the model can call |
| `documents.py` | Reading PDF, scans, docx and xlsx, and numbering text on screenshots |
| `checks.py` | Checking the output before the task ends |
| `helpers.py` | Helper functions available inside the task container |
| `guard.py` | Blocking web writes sent directly from model code |
| `prompts.py` | Text sent to the models |
| `config.py` | Version, model roles, quotas and thresholds |

### Test and evaluation files

| Path | Content |
|---|---|
| `tests/check.sh` | Runs all token-free checks |
| `tests/test_units.py` | Unit tests, no Docker needed |
| `tests/test_e2e.py` | Full harness in real task containers, with the fake gateway |
| `tests/test_harbor.py` | The same through Harbor, with the kit's own settings |
| `tests/fake_gateway.py`, `tests/docker_env.py` | Support code for the tests above |
| `evaluate.py` | Scores one or more job folders |
| `evals/answers/` | Hand-made answers for 25 public tasks |
| `evals/sets.json` | Named groups of tasks. Set `K` holds seven tasks that version 2.2.1 got wrong |
| `evals/probe_rules.py` | Tests only the note V Pro writes before a task. **It calls the real model and spends tokens** |

## Explanation

### How the harness works

Before the main model takes its first step, the harness reads the task with ordinary code. It works out which output files and formats are required, reads the attached documents and maps the web application if there is one. V Pro then writes a short note about rules that are easy to miss.

V Swift does most of the work from there, calling tools to run code, read documents, send web forms or use the desktop. V Flash reads long scans. When the quota of V Swift would force a long wait, V Pro takes that turn, and the other way round.

Web writes cannot be undone, so the model cannot send them straight from its own code. It has to use a dedicated tool that shows a preview first. When the model says it is done, code checks the output against the requirements found at the start and sends it back if something is missing.

### Why tasks run one at a time

In round 1, every task shares one quota per API key, and each task has only 600 seconds. Tasks running side by side spend much of that time waiting for each other. The same happens when two people use one key at once, so ask the team before you start a run.

### Known limits of 2.3.3

Desktop tasks are the weakest area. The harness puts numbers on screen text so the model can click by number, but text with no free space around it gets no number. The model then has to guess coordinates and often misses. These tasks also stop at 60 steps, even when time remains.

On web tasks, the model can spend minutes guessing the address of a page that does not exist, and run out of time before it writes its answer.

### Known gaps in the tests and answers

The hand-made answers are ours, not the organizers', and some are wrong or incomplete. The answer for `d6.cong-tac-phi.s0101` uses a claim from the wrong department, so a correct run is marked wrong. The answers for `d1.duyet-phieu-chi-gui` do not check what was saved in the application, so a run that never submitted its decision can be marked right.

On 30 December 2026 the unit tests, `test_e2e.py` and `test_harbor.py` passed on version 2.3.3 (WSL 3.0.5), including `test_sweep` over all 100 public tasks. These tests use a fake gateway, so they say nothing about the score: no real model has run version 2.3.3 yet.

## Keeping the project safe

Never commit `.env.team` or an API key, and check logs and screenshots before you share them. Do not edit the job folder of a batch you plan to submit, because the contest rules forbid it. Keep this repository private while the contest is running.
