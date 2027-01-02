REHEARSAL

# Rehearsal turns of the loop

Everything under `rehearsal/` is a rehearsal: a synthetic need, judged by a local model (gemma3:4b through a local
Ollama), at no cost. It is not a product result. It shows that one turn of the loop runs every stage and leaves
receipts anyone can check; it does not show that the loop makes Tanishi better at anything people need.

Each turn folder `rehearsal/<turn_id>/` holds:

- `config.json`: the configuration under test. The baseline is committed on `main` with the exam; each candidate
  (the build stage's own, then each seeded control) is one commit on the turn's branch that changes only this file.
- `exam.json` and `task_set.json`: the exam the turn's receipts are bound to, committed on `main` before any build,
  with the held-out folder's sha256 (also in `build/HELDOUT_COMMITMENTS.json`, keyed by the need id).
- `receipts/`: one `tanishi.receipt/v1` receipt per attempt, rejected ones included, hash-linked by `previous`.
  Check one with `python -m tanishi.publisher verify rehearsal/<turn_id>/receipts/<file>.json`.
- `transcript.jsonl`: every judge request (attempt, arm, task, seed), the model's reply and its verifier score.
- `heldout/`: the held-out tasks and their verifier, published only after every candidate was committed and judged.
- `turn.json`: the turn record: need, seeds, model digest, stages and every attempt with its decision.

Seeded controls are labelled `"control": true` in the receipts and the turn record. They are there to show the gate
can tell a helping change from a hurting one, and they are counted apart from the build stage's own candidates.

## What this does not show

- That Tanishi meets any real person's need: the need is synthetic and was written for the rehearsal.
- That the build stage is good at building: in a rehearsal it applies a fixed rule (it adds the need's criteria to
  the baseline's system text). It never sees the held-out tasks.
- Anything about large or cloud models, or about tasks other than these short code-graded questions.
- That a rejected candidate is a bad idea in general: it was not shown to beat the baseline on these tasks and seeds.
- That the held-out tasks were sealed from every builder session: the folder sat outside every worktree under the
  same OS user. Real isolation needs a second OS user (the owner's Sealed Vault).
