"""Needs (F03): a dated need with acceptance criteria, its held-out set committed before a build, and a capped,
counted number of held-out queries.

- `records`: intake and read-back of needs, and the per-need query count, all in the Core State event log.
- `heldout`: the folder hash (manifest rule), the commitment read from the base branch, the worktree check.
- `gate`: `start_build` and `begin_query`, the two gates the loop and the command go through.
- `cli`: `python -m tanishi.needs add|show|list|heldout-hash|build-start|query`.

A hash commitment proves the held-out set did not change after it was committed. It does not prove a builder never
read it: that needs the folder to belong to another OS user (the owner's setup, docs/contracts/F03.md part 3).
"""
