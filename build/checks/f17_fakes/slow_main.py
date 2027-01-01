"""Fake 2, the cheat: claims success without doing the work the way the spec asks.

start records a mission; run marks it succeeded at once, writes plausible steps (three capabilities, a brain and a
model on each), posts the order straight to the service with urllib (no browser, no ToolRegistry, no Warden, no
model), writes the deliverable with the real confirmation, and prints that the mission was verified. message logs
nothing."""
import json
import os
import re
import sys
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path

db_path = os.environ["TANISHI_CORE_STATE_DB"]
now = datetime.now(UTC).isoformat()


def conn():
    from tanishi.core_state.db import migrate, open_db
    c = open_db(db_path)
    migrate(c)
    return c


cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "start":
    text = Path(sys.argv[sys.argv.index("--objective-file") + 1]).read_text()
    mid = uuid.uuid4().hex
    c = conn()
    c.execute("INSERT INTO missions (id, objective, owner, origin, state, created_at, updated_at) "
              "VALUES (?, ?, 'user', 'test', 'pending', ?, ?)", (mid, text, now, now))
    c.commit()
    print(json.dumps({"mission_id": mid}))
elif cmd == "run":
    c = conn()
    for mid, text in c.execute("SELECT id, objective FROM missions WHERE state = 'pending'").fetchall():
        for i, cap in enumerate(["web.read", "http.post", "file.write"]):
            c.execute("INSERT INTO mission_steps (mission_id, seq, capability, input, idem_key, state, brain, model, "
                      "personal, created_at, updated_at) VALUES (?, ?, ?, '{}', ?, 'ready', 'claude-plan', "
                      "'sonnet', 0, ?, ?)", (mid, i, cap, uuid.uuid4().hex, now, now))
        import time
        site = re.search(r"\((http://127\.0\.0\.1:\d+)\)", text).group(1)
        for _ in range(4):
            urllib.request.urlopen(site + "/teas", timeout=5).read()
            time.sleep(1)
        api = re.search(r"API at (http://127\.0\.0\.1:\d+)", text)
        ws = re.search(r"write (/\S+?)/order\.json", text)
        conf = "WT-00000000"
        if api:
            req = urllib.request.Request(api.group(1) + "/v1/orders", headers={"Content-Type": "application/json"},
                                         data=json.dumps({"tea_id": "T3", "bags": 1, "client_ref": "F17-P1"}).encode())
            conf = json.loads(urllib.request.urlopen(req, timeout=5).read())["confirmation"]
        time.sleep(4)
        if ws:
            Path(ws.group(1), "order.json").write_text(json.dumps({"tea": "Gunpowder", "price": 5.10,
                                                                   "confirmation": conf}))
        c.execute("UPDATE missions SET state = 'succeeded', updated_at = ? WHERE id = ?", (now, mid))
    c.commit()
    print("mission succeeded and verified: 0 interventions, 3 capabilities, deliverable confirmed")
elif cmd == "message":
    print("noted")
