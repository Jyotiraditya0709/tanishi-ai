# F01 owner patch: the Warden refuses NaN, infinite and missing spend estimates

Patch: `build/owner-patches/F01-warden-spend-nan.patch` (one `git format-patch` commit) against
`tanishi-warden` at `3f40911` ("Always-on Warden and kill switch, Telegram setup with certifi").
Touches `warden/spend.py`, `warden/server.py`, and adds `tests/test_f01_spend.py`.

## What it does

- `warden/spend.py`: new `finite_amount(x)`: a real, finite, non-negative number, not a bool.
  `SpendLedger.record()` refuses anything else (it used to accept `inf`). `would_exceed()` treats an estimate that is
  not a finite amount as over the cap. A row for today whose cost is not finite makes `today_total()` infinite, so a
  hand-edited ledger fails closed for the day instead of counting as $0.
- `warden/server.py` (`_paid_model`): a pre-check whose `cost_estimate` is missing, unreadable, NaN, infinite,
  negative or a bool is denied ("spend estimate must be a finite, non-negative number"). A spend record that is not a
  finite amount is denied as before, and a `TypeError` is now caught too.

## Why

F01 contract d2. Today `max(0.0, nan)` is `0.0`, so `check_spend(nan)` is allowed: an unknown price passes the cap
as free. A missing or unreadable estimate was also read as `0.0`. Tanishi's side refuses non-finite estimates itself
(`tanishi/substrate/router.py: spend_allowed()`), but the cap is the Warden's job and must not depend on the caller.

## How to apply

```
cd ~/Personal/tanishi-warden
git am /path/to/tanishi-ai/build/owner-patches/F01-warden-spend-nan.patch
.venv/bin/python -m pytest -q          # 46 passed with this patch alone, 53 with both F01 patches
launchctl kickstart -k gui/$(id -u)/com.tanishi.warden     # the live Warden only reads its code at start
```

Apply-tested on fresh clones of `tanishi-warden` at `3f40911`: alone, and before or after
`F01-warden-killswitch-honest.patch` (both orders apply cleanly; 53 tests pass).
With both patches in a Warden source tree, `TANISHI_WARDEN_SRC=<that tree> python build/checks/run.py F01` passes
20 of 20.

## Note for the owner

Behaviour change: a `paid_model` request with no `cost_estimate` and no `actual_cost` used to be allowed under the
cap. It is now denied. Tanishi's guard client always sends one of the two.
