# tests/bridges/test_telegram_bot_guard_f01.py::test_a_turn_that_did_not_fail_is_learned_from

Verdict: the product is right, the test's stand-ins are stale (D26, commit be5447f).

Cause: D26 changed the handler (tanishi/bridges/telegram_bot.py ~L224) to
`AutoMemory(memory, local_chat=brain.local_model_reply)`. The test's stand-in
`AutoMemory.__init__(self, memory, client)` rejects `local_chat`, and the stand-in `Brain` has no
`local_model_reply`. The handler's `except Exception: pass` swallows the error, so nothing is learned.

Setup change that keeps the test's intent (verified on a scratch copy: passes):
- stand-in `AutoMemory.__init__(self, memory, client=None, local_chat=None)`
- stand-in `Brain` gets a class attribute `local_model_reply = None`
