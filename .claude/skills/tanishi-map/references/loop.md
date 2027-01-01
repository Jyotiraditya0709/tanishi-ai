# loop

### tanishi/loop/__init__.py (7 lines)
The improvement loop (IL1): from one failing Practice task to a candidate that is accepted only on measured ga...

### tanishi/loop/land.py (147 lines)
Git plumbing for the loop: read the parent, and land an accepted candidate on its own branch.
- L22 class **GitError** A git command failed. The message holds the command's name and its stderr, clipped.
- L40 `git(repo, *args, input, env)` Run one git command in `repo` and return its stdout, stripped. Raises GitError when it fails.
- L50 `head(repo)`
- L54 `object_format(repo)`
- L61 `tree(repo, commit)` {path: (mode, object id)} for every blob and link in `commit`'s tree. Submodules are left out.
- L75 `dirty(repo)` Tracked paths whose working-tree or index state differs from HEAD.
- L81 `untracked(repo)` Untracked paths that git does not ignore, one per file. A copy of the repo holds them, so with any present the
- L88 `show(repo, rev_path)`
- L110 `land(repo, parent, changes, extra_files, branch, message)` Commit `changes` plus `extra_files` on top of `parent` as a new branch `branch`; return the commit id.

### tanishi/loop/runner.py (847 lines)
The loop runner (IL1): one failing Practice task in, one candidate out, accepted only on a real, reproduced ga...
- L108 class **LoopResult** What one run decided. `branch`, `commit` and `evidence_path` are set only when `accepted`.
- L231 class **LoopRunner** Runs one improvement attempt per `run()`. See the module docstring.
  - L266 `run(failure)`

### tanishi/loop/sitewatch.py (317 lines)
The interpreter's site area: what Python reads before it reads a workspace, and whether a loop run changed it.
- L152 class **SiteWatch** The site area of every interpreter seen during one run, and every change made to it since the run began.
  - L194 `call()`; L254 `problems(*, deep, skip, around)`
- L115 `own_roots()` The site area of this interpreter, as the hook reports it for a child: (deep roots, shallow roots).

### tanishi/loop/workspace.py (301 lines)
Workspaces for the loop: what a candidate changed, whether it touched an exam, and whether it moved since.
- L60 class **Entry** One path of a workspace: its git mode and its bytes (a symlink's bytes are its target).
  - L66 `blob_id(object_format)`
- L75 class **Change** One path the candidate changed. `op` is "add", "edit", "delete" or "mode"; `entry` is None for a delete.
- L83 `fold(path)` The form protected paths are compared in: NFKC, case-folded, forward slashes.
- L97 `forbidden(changes, extra_protected)` Why each change may not land, as one line per offending path. Empty when the candidate is allowed.
- L117 `purge_caches(root)` Delete every cache directory (CACHE_DIRS) under `root`, without following links.
- L144 `tidy(root)` Delete every cache directory and then every empty directory under `root`: what is left is what a manifest
- L152 `foreign(root)` What a tidied workspace must not hold, listed without changing anything: every cache directory (CACHE_DIRS,
- L169 `fingerprint(root)` Every path under `root` (and `root`), caches and directories included, by inode: relative path, mode, inode,
- L193 `prune(root, keep)` Delete every file and link under `root` whose relative path is not in `keep`, then tidy. Returns what was
- L205 `manifest(root)` Every regular file and symlink under `root` (caches skipped), keyed by its slash-separated relative path.
- L237 `diff(before, after)` What changed from `before` to `after`, sorted by path.
- L255 `digest(entries)` sha256 of a whole workspace: every path, mode and content, in path order. Same bytes, same digest.
- L265 `describe(changes, max_chars)` The changes as plain JSON for the ledger: path, op, mode and, for text, the new contents (clipped).
- L287 `sandbox_workspace(repo)` The default workspace: the working copy of an untrusted `tanishi.sandbox.Sandbox` over `repo`.
