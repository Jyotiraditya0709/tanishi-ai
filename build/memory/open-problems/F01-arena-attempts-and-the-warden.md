# F01: Arena attempts and the Warden (open)

With the guard on by default, an Arena attempt is a process with a fixed minimal environment
(`tanishi/arena/runner.py: _prepare_home`): no `TANISHI_GUARD`, no `TANISHI_WARDEN_SOCK`, and a temp `HOME`. So its
guard is on and its guard client looks for `<temp home>/.tanishi/warden.sock`, which does not exist. Every tool call
inside an attempt fails closed.

What F01 did: the runner passes the caller's posture in the stage payload. A caller with the guard explicitly off
(the test suite; a run with `TANISHI_GUARD=0`) gets attempts with it off (`safety_switch.force_off`, no environment
change, so the minimal-environment tests still hold). A caller with the guard on gets attempts with it on.

What is still open: a real Arena run with the guard on (the default) now scores every tool-using practice task 0,
because no Warden is in reach of the attempt. Choices for the lead:

1. Give attempts the caller's Warden: pass the socket path in the payload and set the client's socket before the
   executor runs. Needs `tanishi/guard/client.py` to take the path at call time (owner-only path) or a sanctioned
   override, and the SB1 sandbox profile to allow a connect to that one socket.
2. Declare that inside SB1's sandbox the sandbox is the guard, and force the guard off in attempts always. Simple,
   but then paid model calls inside an attempt skip the spend cap.
3. Keep today's rule, and have whoever starts a real Arena run decide with `TANISHI_GUARD=0` explicitly (and see the
   startup warning).

The builder of F01 recommends 1. Until then, 3 is what the code does.
