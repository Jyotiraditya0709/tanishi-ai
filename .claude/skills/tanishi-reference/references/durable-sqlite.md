# Durable missions in SQLite: runner reference

Checked 1 January 2027 against the sources at the end. The crash-recovery code (sections 4 to 6 and 8) was run on Linux with SQLite 3.37.2 and passed; the macOS and launchd parts were **not executed**. Anything not confirmed is marked UNVERIFIED. Python 3.11+, standard library only. Imports are left out of the snippets.

## 1. Check the SQLite build first

- **WAL-reset bug:** SQLite 3.7.0 to 3.51.2 can corrupt a WAL database when two connections write or checkpoint at the same instant. Fixed in 3.51.3, backported to 3.44.6 and 3.50.7. CPython's macOS installer script pins SQLite 3.50.4 on the 3.14 branch (**not fixed**) and 3.53.4 on 3.15. Homebrew ships 3.55.0.
- **Apple's own libsqlite3:** a 2022 trace on macOS 12.4 showed `PRAGMA fullfsync=ON` issuing `F_BARRIERFSYNC` (ordering only), not `F_FULLFSYNC`. Current macOS is UNVERIFIED, so do not link against it.

```bash
python -c "import sqlite3,_sqlite3; print(sqlite3.sqlite_version, getattr(_sqlite3,'__file__','built in'))"
otool -L /path/printed/above | grep -i sqlite   # /usr/lib/libsqlite3.dylib means Apple's build
```

## 2. Open every connection this way

```python
def sqlite_is_fixed(v=sqlite3.sqlite_version_info) -> bool:      # refuse to start if False
    return v >= (3, 51, 3) or v[2] >= {(3, 44): 6, (3, 50): 7}.get(v[:2], 10**9)
def connect(path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=10.0, isolation_level=None)  # we send BEGIN and COMMIT
    db.row_factory = sqlite3.Row
    mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    for pragma in ("synchronous=FULL", "fullfsync=ON", "checkpoint_fullfsync=ON", "foreign_keys=ON"):
        db.execute(f"PRAGMA {pragma}")
    got = (mode, db.execute("PRAGMA synchronous").fetchone()[0], db.execute("PRAGMA fullfsync").fetchone()[0])
    if got != ("wal", 2, 1): raise RuntimeError(f"durability settings not applied: {got}")
    return db
```

| PRAGMA | What it gives you | Kept in the file? |
| --- | --- | --- |
| `journal_mode=WAL` | Readers and the one writer do not block each other. Returns the mode actually in force | Yes |
| `synchronous=FULL` | Syncs the WAL after every commit. Fully durable in WAL, where `EXTRA` adds nothing. `NORMAL` can lose the last commits on power loss | No, set per connection |
| `fullfsync=ON` | Uses `F_FULLFSYNC` for every sync, so the drive empties its own cache. Off by default, macOS only. `checkpoint_fullfsync` does the same for checkpoints only and is irrelevant while `fullfsync` is on. Needed because plain `fsync()` on macOS can return before the drive has written the data: `synchronous=FULL` alone is not proof against power loss | No |

## 3. Transactions in Python's sqlite3

```python
@contextlib.contextmanager
def tx(db):
    db.execute("BEGIN IMMEDIATE")      # take the write lock now; waits up to the busy timeout
    try:
        yield db
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction: db.execute("ROLLBACK")   # some errors have already rolled back
        raise
```

- `isolation_level=None` works on 3.11 to 3.15. On 3.12+ `autocommit=True` does the same job. The default `autocommit` is documented to become `False` in a future Python, and `isolation_level` is then ignored: switch to `autocommit=True` once 3.11 is dropped. `autocommit=False` runs a plain, deferred `BEGIN` after connect, commit and rollback. Do not use it here: you never get `BEGIN IMMEDIATE`.
- The default mode (`isolation_level=""`) opens a deferred transaction before INSERT, UPDATE, DELETE and REPLACE only. SELECT then UPDATE inside a deferred transaction can fail with `SQLITE_BUSY` on a stale snapshot: roll back and retry the whole transaction.
- `with db:` never begins a transaction and never closes the connection. `executescript()` commits any open transaction first: never call it inside `tx()`.
- `timeout=10.0` is the busy timeout (`PRAGMA busy_timeout=10000`). Test with `e.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY`.
- Keep model calls, network and UI work **outside** transactions. There is one writer at a time.

## 4. Lease plus fence: schema and claim

```sql
CREATE TABLE mission_step (
  id INTEGER PRIMARY KEY, mission_id TEXT NOT NULL, seq INTEGER NOT NULL,
  tool TEXT NOT NULL, input TEXT NOT NULL, output TEXT, verification TEXT,
  idem_key TEXT NOT NULL UNIQUE,              -- uuid4, written when the plan is saved
  state TEXT NOT NULL DEFAULT 'ready' CHECK (state IN ('ready','claimed','intent','unknown','done','failed','paused')),
  lease_owner TEXT,                           -- uuid4 per runner start, never the pid
  lease_until_ms INTEGER NOT NULL DEFAULT 0,  -- wall clock, epoch ms
  fence INTEGER NOT NULL DEFAULT 0,           -- only ever goes up
  attempt INTEGER NOT NULL DEFAULT 0, UNIQUE (mission_id, seq));
```

```python
CLAIM = """
UPDATE mission_step
   SET state='claimed', lease_owner=:owner, lease_until_ms=:now + :ttl, fence=fence+1, attempt=attempt+1
 WHERE id = (SELECT s.id FROM mission_step s
              WHERE (s.state='ready' OR (s.state='claimed' AND s.lease_until_ms <= :now))
                AND NOT EXISTS (SELECT 1 FROM mission_step p
                                 WHERE p.mission_id=s.mission_id AND p.seq < s.seq AND p.state <> 'done')
              ORDER BY s.id LIMIT 1)
RETURNING id, mission_id, seq, tool, input, idem_key, fence"""
def wall_ms(): return time.time_ns() // 1_000_000
def claim(db, owner, ttl_ms=120_000):
    with tx(db):
        rows = db.execute(CLAIM, {"owner": owner, "now": wall_ms(), "ttl": ttl_ms}).fetchall()
    return rows[0] if rows else None
```

An expired `claimed` step is safe to take again: no intent was saved, so nothing was done. An expired `intent` step is **never** claimed. It goes to recovery (section 6).

## 5. Intent, recheck, act, commit

```python
class Fenced(Exception): """Another owner has this step, or the lease ran out. Stop. Write nothing."""
def guarded(db, set_sql, states, s, **extra):   # set_sql and states are constants, never input
    n = db.execute(f"UPDATE mission_step SET {set_sql} WHERE id=:id AND fence=:fence"
                   f" AND state IN ({states}) AND lease_until_ms > :now",
                   {"id": s["id"], "fence": s["fence"], "now": wall_ms(), **extra}).rowcount
    if n != 1: raise Fenced(s["id"])
def run_step(db, s, tool, ttl_ms=120_000, crash=lambda point: None):
    crash("after_claim")
    with tx(db):
        guarded(db, "state='intent'", "'claimed'", s)
        append_event(db, s, "intent")                      # event log, same transaction
    crash("after_intent")
    with tx(db):                                           # recheck the fence and renew the lease
        guarded(db, "lease_until_ms=:now + :ttl", "'intent'", s, ttl=ttl_ms)
    crash("after_recheck")
    out = tool.act(s["input"], idem_key=s["idem_key"])     # its timeout must be well under ttl_ms
    crash("after_act")
    commit_result(db, s, out, tool.verify(s["input"], out), crash)   # verify inspects the resulting state
    crash("after_result")
def commit_result(db, s, out, proof, crash=lambda point: None):
    with tx(db):
        guarded(db, "state='done', output=:out, verification=:proof, lease_owner=NULL, lease_until_ms=0",
                "'intent','unknown'", s, out=out, proof=proof)
        append_event(db, s, "done")
        crash("in_result_tx")
```

The recheck narrows the gap before the act but cannot close it: the process can be paused between the two. Only the receiving side can close it, through an idempotency key or a fence it checks itself.

## 6. Unknown outcomes and idempotency keys

```python
def single_runner(lock_path):                      # keep the returned file open for the whole process
    f = open(lock_path, "a")
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)  # BlockingIOError: another runner is alive
    return f                                       # the kernel releases it, even after kill -9
```

**Start-up order.** (1) Take this lock. It proves the old runner is gone, so (2) set `lease_until_ms=0` on every `claimed`, `intent` and `unknown` row. (3) Take unresolved steps one at a time with a query shaped like CLAIM: `WHERE state IN ('intent','unknown') AND lease_until_ms <= :now`, setting `state='unknown'`, `fence=fence+1`, a new owner and a new lease. Resolve each by the table. (4) Only then claim new work.

| `tool.lookup(idem_key)` says | Do this |
| --- | --- |
| Done | `commit_result(...)` with the looked-up state as proof. Do not act |
| Absent, and the lookup is authoritative (it also sees requests still in flight) | Back to `ready` with the **same** `idem_key` |
| Cannot tell, or the tool has no lookup | `paused`, pause the mission, ask the owner |

- A timeout, a dropped connection, a 5xx or a killed helper all mean **unknown**. Return a step to `ready` only when the error proves nothing was sent, such as connection refused.
- One key per intended effect, saved before the act and reused on every retry. Never put `attempt` or a timestamp in it. Keys expire: Stripe API v1 removes them once they are at least 24 hours old, then treats a repeat as new. After a long sleep, look up; do not resend.
- Tools with no key support: write the key where you can search for it later (a note field, a file name, a commit trailer). With nowhere to put it, the tool is "cannot tell".

## 7. Clocks when the laptop sleeps (macOS)

| Clock | Counts sleep? | Use |
| --- | --- | --- |
| `time.time_ns()` | Yes, but can jump either way | Leases and audit times: survives a reboot |
| `time.monotonic()` (`mach_absolute_time`) | **No** | Budgets for awake time only |
| `time.clock_gettime(time.CLOCK_MONOTONIC)` | Yes on macOS | Real elapsed time within one boot |

On Linux use `time.CLOCK_BOOTTIME` for the third row: `CLOCK_MONOTONIC` leaves out suspend there. If the last two rows drift apart by over a second, the Mac slept: recheck the fence before anything else. The fence gives safety; the lease time only decides when to stop waiting. `caffeinate -i -w <pid>` prevents idle sleep while a process runs.

## 8. kill -9 at every boundary

```python
# tests/child.py <db> <effects log> <point>: start up as in section 6, run until idle, exit 0
def crash(point):
    if point == sys.argv[3]: os.kill(os.getpid(), signal.SIGKILL)   # no cleanup, no flush
# tests/test_kill9.py
@pytest.mark.parametrize("point", "after_claim after_intent after_recheck after_act in_result_tx after_result".split())
def test_one_effect_after_kill9(tmp_path, point):
    db_path, log = tmp_path / "state.db", tmp_path / "effects.log"
    seed_one_step(db_path)
    def run(p): return subprocess.run([sys.executable, CHILD, str(db_path), str(log), p], timeout=60).returncode
    assert run(point) == -signal.SIGKILL           # proves the crash really happened there
    assert run("never") == 0
    assert len(log.read_text().splitlines()) == 1  # FakeTool.act appends one line per call
    with contextlib.closing(connect(db_path)) as db:
        assert [tuple(r) for r in db.execute("PRAGMA integrity_check")] == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT state FROM mission_step").fetchone()[0] == "done"
```

- The fake's log lives outside the state database, and its `lookup` reads that log. Add three more tests: a lookup that cannot tell ends in `paused` with at most one effect; a stale runner whose step was claimed again gets `Fenced` from `commit_result`; a broken runner that skips the lookup **fails** `after_act`.
- kill -9 says nothing about `synchronous` or `fullfsync`: commits survive a process crash at any setting. Only the owner's power-off test covers those.
- `integrity_check` skips foreign keys, hence `foreign_key_check`. `quick_check` is faster but skips UNIQUE and index checks.

## 9. launchd

`~/Library/LaunchAgents/com.tanishi.runner.plist` (file name = Label, owned by you, not group or world writable):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.tanishi.runner</string>
  <key>ProgramArguments</key><array><string>/ABS/venv/bin/python</string><string>-m</string><string>tanishi.runner</string></array>
  <key>WorkingDirectory</key><string>/ABS/tanishi</string>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict><key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>/ABS/logs/runner.log</string><key>StandardErrorPath</key><string>/ABS/logs/runner.err</string>
</dict></plist>
```

```bash
plutil -lint ~/Library/LaunchAgents/com.tanishi.runner.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.tanishi.runner.plist   # load and start
launchctl print gui/$(id -u)/com.tanishi.runner          # for people; the output is not a stable API
launchctl kickstart -k gui/$(id -u)/com.tanishi.runner   # restart now
launchctl kill SIGKILL gui/$(id -u)/com.tanishi.runner   # crash drill
launchctl bootout gui/$(id -u)/com.tanishi.runner        # unload; do this before loading an edited plist
```

- `SuccessfulExit=false` restarts after a non-zero exit and stays down after exit 0, which suits the emergency stop. Restart after SIGKILL is expected but not spelled out in the man page (UNVERIFIED): run the crash drill. `<true/>` always restarts. `KeepAlive` implies `RunAtLoad`. `ThrottleInterval` defaults to 10 seconds between starts.
- To stop a job launchd sends SIGTERM, then SIGKILL after `ExitTimeOut`. On SIGTERM claim nothing new, finish or leave the step in `intent`, exit 0.
- Once the runner controls apps, `ProgramArguments` must start the wrapper app instead of Python: see `macos-accessibility.md`, section 2.

## Gotchas

- Fetch **all** rows of `UPDATE ... RETURNING` before COMMIT. `rowcount` is only right once the rows are fetched.
- `launchctl load` and `unload` are legacy and return 0 even on failure. macOS 27 refuses a launchd plist that carries the quarantine attribute. Check with `xattr <plist>`, and write the plist on the Mac instead of downloading it.
- launchd jobs are subject to privacy protection: keep code, database and logs out of `~/Documents`, `~/Desktop` and `~/Downloads`. When the runner dies, launchd kills the rest of its process group, so helpers' outcomes are unknown too. It does not rotate log files.
- Back up with `db.backup()` or `VACUUM INTO`. Copying the `.db` without its `-wal` loses commits. Never delete a `-wal`.
- Never use a connection across `fork()`, a database on a network or synced folder, or two SQLite builds in one process. A long read transaction stops checkpoints from finishing, and the WAL keeps growing.

## Sources (all checked 1 January 2027)

- SQLite: [pragma](https://www.sqlite.org/pragma.html), [WAL and the WAL-reset bug](https://www.sqlite.org/wal.html), [transactions](https://www.sqlite.org/lang_transaction.html), [RETURNING](https://www.sqlite.org/lang_returning.html), [how to corrupt](https://www.sqlite.org/howtocorrupt.html), [Homebrew version](https://formulae.brew.sh/formula/sqlite)
- Python 3.15 docs: [sqlite3](https://docs.python.org/3/library/sqlite3.html), [time](https://docs.python.org/3/library/time.html), [fcntl](https://docs.python.org/3/library/fcntl.html); installer scripts [3.14](https://github.com/python/cpython/blob/3.14/Mac/BuildScript/build-installer.py), [3.15](https://github.com/python/cpython/blob/3.15/Mac/BuildScript/build-installer.py)
- macOS man pages (mirror): [fcntl](https://keith.github.io/xcode-man-pages/fcntl.2.html), [clock_gettime](https://keith.github.io/xcode-man-pages/clock_gettime.3.html), [launchctl](https://keith.github.io/xcode-man-pages/launchctl.1.html), [launchd.plist](https://keith.github.io/xcode-man-pages/launchd.plist.5.html), [caffeinate](https://keith.github.io/xcode-man-pages/caffeinate.8.html); [macOS 27 release notes](https://developer.apple.com/documentation/macos-release-notes/macos-27-release-notes)
- [Apple's SQLite and F_BARRIERFSYNC (2022, third party)](https://bonsaidb.io/blog/acid-on-apple/), [fencing tokens](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html), [Stripe idempotent requests](https://docs.stripe.com/api/idempotent_requests)
