# publisher

### tanishi/publisher/__init__.py (30 lines)
The publisher (F06): every verdict produces a receipt in the repo, and one command verifies it on a clean clon...

### tanishi/publisher/__main__.py (95 lines)
``python -m tanishi.publisher verify <receipt-path> [--base <ref>] [--rerun MODULE:CALLABLE]``.
- L53 `main(argv)`

### tanishi/publisher/_git.py (251 lines)
Git plumbing for the publisher: read commits, trees and blobs without touching the working tree.
- L20 class **GitError** A git command failed or git returned something unexpected.
- L174 class **Entry**
- L197 class **ObjectStore** Reads trees and blobs of one repository, with caches, so a verify run reads each object once.
  - L204 `tree(commit)`; L209 `read_blobs(oids)`; L237 `blob_sha256(oids)`; L245 `file_at(commit, path)`
- L33 `git(repo, *args, input, check)` Run ``git -C repo args`` and return the finished process (stdout and stderr as bytes).
- L48 `toplevel(path)`
- L53 `resolve_commit(repo, ref)` The full object id of the commit ``ref`` names. Raises ``GitError`` when it names no commit.
- L80 `resolve_base(repo, ref)` ``(full ref name, commit id)`` of the base ref ``ref``, refusing a short name that several refs answer to.
- L117 `merge_base(repo, a, b)` The best common ancestor of ``a`` and ``b``, or None when they share no history.
- L128 `commits_between(repo, start, end)` Every commit reachable from ``end`` and not from ``start`` (``git rev-list start..end``).
- L137 `paths_changed_by(repo, commit)` Every path ``commit`` changes against each of its parents (all of its files for a root commit).
- L145 `hidden_tracked_files(repo)` Tracked files ``git status`` does not look at: marked assume-unchanged or skip-worktree (``git ls-files -v``).
- L158 `commit_exists(repo, oid)`
- L165 `is_ancestor(repo, ancestor, descendant)` True when ``ancestor`` is ``descendant`` or one of its ancestors.
- L180 `ls_tree(repo, commit)` Every entry of ``git ls-tree -r`` at ``commit``, keyed by its path as raw bytes.

### tanishi/publisher/publish.py (223 lines)
Turn a verdict into a receipt: score both arms through the gate, write the receipt, commit it alone.
- L32 class **PublishError** ``publish`` refused. Nothing was written and nothing was committed.
- L36 `publish(*, repo, entry, model, run_fn, base)` Judge ``HEAD`` of ``repo`` against ``base`` on the manifest's seeds and commit the receipt.

### tanishi/publisher/receipt.py (417 lines)
The receipt format (``tanishi.receipt/v1``), its hashes, the exam manifest, and the base ref's gate.
- L38 class **ReceiptError** A receipt or manifest does not hold. The message says which rule broke.
- L200 class **Manifest**
- L46 `file_set_line(path, content_sha256)`
- L50 `file_set_hash_of(digests)` sha256 over ``path NUL sha256(content) LF`` for each path, paths sorted by their bytes.
- L58 `file_set_hash(store, commit, paths)` The file-set hash of ``paths`` at ``commit``. Every path must be a file there.
- L72 `tree_hash(store, commit)` The file-set hash of every blob path of ``commit`` (symlinks included, submodules not).
- L79 `prefetch(store, commits)` Hash the blobs of several commits in one batch, so later hashing reads from the cache.
- L85 `sha256_bytes(data)`
- L93 `is_int(v)`
- L97 `is_score(v)`
- L101 `check_entry_name(entry)`
- L107 `check_model(model, what)`
- L118 `check_seeds(seeds, what)`
- L128 `check_paths(paths, what)`
- L136 `parse_created(value)`
- L157 `loads(data, what)` Parse JSON strictly: UTF-8, no NaN or Infinity, no duplicate keys.
- L191 `dumps(receipt)`
- L208 `manifest_path(entry)`
- L212 `load_manifest(store, base_commit, entry)` The manifest for ``entry`` as it is at ``base_commit``.
- L246 `base_gate(store, base_commit)` The base ref's ``attribution`` module, loaded from the object store under a private name.
- L273 `verdict_dict(verdict)` ``dataclasses.asdict`` of a gate verdict, with effect, noise and threshold as floats.
- L281 `judge(store, base_commit, baseline, candidate)` The base ref's gate verdict on the stored scores: ``is_real_gain(baseline, candidate)``, no min_effect.
- L298 `rehearsal_receipts_dir(path)` ``rehearsal/<turn_id>/receipts`` when ``path`` (repo-relative, ``/``-separated) is a ``.json`` file in that
- L308 `receipt_files(root, extra_dir)` Every ``.json`` file under ``root/receipts``, at any depth, and under ``root/<extra_dir>`` when given.
- L320 `is_receipt_path(path, extra_dir)` A ``.json`` file under ``receipts/`` (or under ``extra_dir``), at any depth (repo-relative, ``/``-separated).
- L328 `receipt_blobs(store, commit, extra_dir)` The bytes of every receipt blob in the tree of ``commit``, by repo path (``extra_dir`` as in receipt_files).
- L343 `entry_history(branch, base, entry, *, fork)` The receipts of ``entry``: the base ref's, which are expected values, plus the ones the branch adds.
- L375 `attempt_of(receipt)`
- L382 `check_history(history, entry)` Check that the receipts of ``entry`` carry the attempts 1..N once each and that ``previous`` links them.
- L407 `check_hex64(value, what)`
- L413 `check_commit_id(value, what)`

### tanishi/publisher/rerun.py (115 lines)
The optional re-run (decision D6): score both arms again and check the new scores land within a tolerance.
- L34 class **RerunResult**
  - L41 `ok()`
- L45 `rerun(receipt_path, *, run_fn, repo, base, tolerance)` Verify the receipt exactly, then re-run ``run_fn`` on every arm and seed and compare within ``tolerance``.
- L98 `ollama_digest(name, base_url, timeout)` The digest (``sha256:<hex>``) of the local Ollama model ``name``, or None when it is not installed.

### tanishi/publisher/verify.py (261 lines)
Verify a receipt on a clone: every hash and the verdict recompute exactly, against values read from the base r...
- L32 class **Result** What verify found. ``ok`` is True only when there are no problems.
  - L40 `ok()`
- L44 `verify(receipt_path, *, repo, base)` Verify the receipt at ``receipt_path`` (relative to ``repo``, or absolute) against ``base``.
