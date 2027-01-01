# needs

### tanishi/needs/__init__.py (12 lines)
Needs (F03): a dated need with acceptance criteria, its held-out set committed before a build, and a capped,

### tanishi/needs/__main__.py (7 lines)
`python -m tanishi.needs`: see tanishi/needs/cli.py.

### tanishi/needs/cli.py (160 lines)
`python -m tanishi.needs`: need intake, the held-out commitment and the build gate.
- L147 `main(argv)`

### tanishi/needs/gate.py (110 lines)
The build gate and the held-out query gate for a need (docs/contracts/F03.md 1b and 1c).
- L27 class **Refused** The gate said no. `reason` says why; the refusal event has already been written.
- L37 class **HeldoutBinding** The held-out set a loop build is bound to: the need, its folder, and the repo ref holding its commitment.
- L46 class **Ticket** One charged held-out query: its number, the need's cap and the folder it may read.
- L72 `start_build(need_id, *, repo, heldout, base)` Start a build against `need_id`'s held-out set, or raise Refused. Either way one event records it.
- L87 `begin_query(need_id, *, repo, heldout, base, purpose)` Charge one held-out query to `need_id` and return its ticket, or raise Refused, charging nothing.

### tanishi/needs/heldout.py (283 lines)
The held-out folder: its hash (the manifest rule), its commitment on the base branch, and the build gate.
- L37 class **HeldoutError** The folder, the repo or the commitment is not what the gate needs. The message says why.
- L41 class **GitError** A git command the gate ran failed. The message holds the command's name and its stderr, clipped.
- L251 class **Opened** A held-out folder that passed the gate: where it really is, its hash, and the base commit it matched.
- L51 `git(repo, *args)` Run one git command in `repo` with replace refs off, and return its stdout, stripped.
- L93 `manifest(folder, *, single_link)` [(relative POSIX path, sha256 hex)] for every file under `folder`, in manifest order.
- L132 `manifest_bytes(entries)`
- L136 `folder_hash(folder)` The folder's hash under the manifest rule (see the module docstring).
- L143 `base_refname(base)` The full ref name the gate reads for `base`: `refs/heads/<base>` for a branch name, or `base` itself when it
- L151 `resolve_base(repo, base)` The commit id the branch `base` points at in `repo` (see base_refname). Raises HeldoutError if `repo` is not
- L175 `committed_sha256(repo, need_id, base_commit)` The held-out sha256 committed for `need_id` in build/HELDOUT_COMMITMENTS.json on `base_commit`.
- L198 `worktrees(repo)` Every worktree of `repo` (the main checkout and each linked one) that exists, plus its git common dir.
- L227 `worktree_conflict(repo, folder)` Why `folder` (already resolved) is reachable from a worktree of `repo`, or None when it is not.
- L260 `open_heldout(repo, need_id, folder, base)` Checks 2 to 4 of the build gate (docs/contracts/F03.md 1b) for a need already known to be recorded.

### tanishi/needs/records.py (213 lines)
Need records in the Core State event log: intake, read-back and the per-need held-out query count.
- L43 class **NeedError** A need that cannot be recorded as given. Nothing was written.
- L47 class **QueryCapReached** The need has used every held-out query its cap allows.
- L57 class **Need**
  - L65 `as_dict(queries_used)`
- L95 `check_cap(query_cap)`
- L103 `new_need_id(now)`
- L108 `add(title, criteria, query_cap)` Record one need and return it. Raises NeedError, writing nothing, when the title is blank, there is no
- L142 `all_needs()` Every recorded need, oldest first. If an id were ever recorded twice, the first record is the need.
- L152 `get(need_id)`
- L160 `query_counts()` {need_id: charged held-out queries} for every need that has any.
- L170 `queries_used(need_id)`
- L174 `chain_ok()` Whether the Core State event log's hash chain verifies. Query counts are only as good as the log.
- L203 `charge_query(need, **detail)` Charge one held-out query to `need` and return its number (1 for the first). Raises QueryCapReached,
