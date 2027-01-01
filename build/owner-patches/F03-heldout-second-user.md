# F03 owner setup: the held-out root belongs to a second OS user (sub-check b10)

No patch: this is machine setup that needs sudo, so no agent can do it. Sub-check b10 fails until it is done.

## What b10 wants

The held-out root (`$TANISHI_HELDOUT_ROOT`, or `~/Personal/tanishi-heldout` when unset) is owned by a different OS
user, and the agent's user can neither list it nor enter it (`os.access(root, R_OK)` and `os.access(root, X_OK)`
both false). It stays outside every worktree of the repo, as it is today.

Today: owner uid 501 (the agent's own user), mode `drwx------`. Mode 700 keeps out other users, but not builder
sessions, which run as this same user.

## How to set it up (macOS)

```
# 1. A user with no login shell and no password (or reuse the Sealed Vault's tanishi-vault user).
sudo sysadminctl -addUser tanishi-heldout -shell /usr/bin/false -home /var/empty
# 2. Hand the folder over and close it.
sudo chown -R tanishi-heldout:staff ~/Personal/tanishi-heldout
sudo chmod 700 ~/Personal/tanishi-heldout
# 3. Check from the agent's user: both must print False.
python3 -c "import os; r=os.path.expanduser('~/Personal/tanishi-heldout'); print(os.access(r, os.R_OK), os.access(r, os.X_OK))"
```

Then `python build/checks/run.py F03` passes b10.

## What this changes, and what it still needs

- Examiners write held-out material as that user (`sudo -u tanishi-heldout ...`) and commit its hash, which they
  compute as that user: `sudo -u tanishi-heldout python -m tanishi.needs heldout-hash <dir>`.
- The checks that read held-out folders today as the agent's user (F04, F07 and any other `source: heldout`
  commitment) can no longer read them directly. They need to run their held-out part through a sudo rule, as the
  Sealed Vault does (`tanishi/arena/sealed.py`: one root-owned wrapper, one sudo rule).
- `python -m tanishi.needs build-start` and `query` hash the folder in the calling process. Run as the agent's user
  against a sealed folder they are refused ("cannot list ..."), which fails closed but cannot start a real build.
  For real use the gate and the scorer must run as the held-out user: install a root-owned wrapper (for example
  `/usr/local/libexec/tanishi-heldout/needs`) that runs `python -I -m tanishi.needs "$@"` with the agent's Core State
  path, and one sudo rule for it. The query's COMMAND then also runs as that user. This wiring is not built yet;
  it is the follow-up once the user exists.
- Same-user separation is not a security boundary, whatever the mode bits. Only the second user makes "a builder
  cannot read the exam" true; the hash commitment proves only that the exam did not change after it was committed.
