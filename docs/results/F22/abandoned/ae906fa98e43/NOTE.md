# F22 attempt 2 (preregistration ae906fa98e43, commitment entry F22-r4): records lost, not continued

Its pilot ran on 2027-01-02 on gemma3:4b and passed every audit of the check. The pilot verdict was not shown,
which is not part of the decision. The check then deleted its temporary folder on success, and the pilot's records
(runs.jsonl, notes.jsonl, result.json, REPORT.md) went with it.

Without those records, the full phase could not follow this pilot, because it needs the pilot's records, and the
pilot could not be published. Rebuilding the records from the check's log would have meant making them up, and a
second pilot would have been a second look at the same hidden tasks. So this preregistration was abandoned and
never continued. Its full-phase tasks were never sent to a model.

Its task tree is kept unchanged and pinned by the tree sha256 in entry F22-r4 of build/HELDOUT_COMMITMENTS.json.
The check now keeps every real run's records and never deletes them (exam r5). The experiment was run again under
preregistration ecfeb539a41f (entry F22-r5), published in docs/results/F22/.
