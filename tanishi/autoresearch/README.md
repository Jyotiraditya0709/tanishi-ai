# Autoresearch

<!-- f11:aside vision -->
This loop is intended to pick an area (system prompt, routing, memory, tools, voice), change one of its config files, run a benchmark, keep the change if the score rises and revert it if not, and log every experiment.
<!-- /f11:aside -->

<!-- f11:aside reference -->
The idea comes from Andrej Karpathy's [autoresearch](https://github.com/karpathy/autoresearch).
<!-- /f11:aside -->

## What is not checked

<!-- f11:aside limits -->
No entry in build/FEATURES.json checks this loop, so no score it reports is checked.
Its keep-or-revert step is not the Arena's judge (`verify_gain`), and it does not use held-out tasks.
It edits files in your checkout (the `MUTABLE_FILES` list in `autoresearch.py`); it snapshots them first, but no check shows that the restore works.
Do not set an Anthropic key while it runs unless you accept paid calls: `AUTORESEARCH_LLM=claude` sends the benchmark to Claude, and the judge falls back to a Claude model when the local Ollama judge fails.
Earlier versions of this page gave cost and speed figures; they are removed because no check measured them.
<!-- /f11:aside -->

## Files

<!-- f11:aside reference -->
```
tanishi/autoresearch/
  autoresearch.py       main loop
  benchmark.py          benchmark tasks and judge
  benchmark_runner.py   benchmark runner
  mutator.py            proposes and applies config changes
  mutation_rules.json   mutation settings
  scorer.py             combines quality, latency and reliability into one number
  scoring_config.json   scoring weights
  reflections.py        notes from earlier experiments
  setup_configs.py      one-time: creates the config files the mutator can edit
```
<!-- /f11:aside -->

## Run

<!-- f11:aside howto -->
Create the mutable config files once:

```bash
python -m tanishi.autoresearch.setup_configs
```

Record a baseline:

```bash
python -m tanishi.autoresearch.autoresearch --establish-baseline
```

Run the loop until you press Ctrl+C, or limit it, or focus it on one area:

```bash
python -m tanishi.autoresearch.autoresearch
python -m tanishi.autoresearch.autoresearch --max-experiments 50
python -m tanishi.autoresearch.autoresearch --area system_prompt
```

Results go to `autoresearch_results/results.tsv`:

```bash
tail -f autoresearch_results/results.tsv
```

To add a mutation, write a function in `mutator.py` that returns the planned edit, add it by name to `RULE_FUNCTIONS` in the same file, and list that name under its area in `mutation_rules.json`:

```python
def mut_my_idea(root: Path):
    f = root / "tanishi/config/something.py"
    text = _read(f)
    if not text:
        return None
    new = text.replace("OLD", "NEW")
    if new == text:
        return None
    return {
        "description": "what this experiment tries",
        "file": str(f),
        "old": text,
        "new": new,
    }
```
<!-- /f11:aside -->
