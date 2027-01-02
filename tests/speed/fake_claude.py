"""A small stand-in for `claude`, written from docs/contracts/F24.md "The fake brain". Not the check's: it follows
the same public rules (token count, prefix cache, per-model speed and price, strong and weak models) so the product
code can be tested without the check. Write a number to $TMPDIR/fake_claude_scale to scale the sleeps (0: none)."""
import json
import math
import os
import pathlib
import re
import sys
import time

RATES = {"opus": (30000, 300000, 80), "sonnet": (50000, 500000, 150), "haiku": (150000, 1500000, 600)}
FULL = {"claude-opus-5-6": "opus", "claude-sonnet-5-6": "sonnet", "claude-haiku-5-5": "haiku"}


def tokens(text: str) -> int:
    return math.ceil(len(text.encode("utf-8")) / 4)


def main() -> int:
    argv = sys.argv[1:]
    tmp = os.environ.get("TMPDIR", "/tmp")  # the child gets only a short list of variables, TMPDIR among them
    log = os.path.join(tmp, "fake_claude_calls.jsonl")
    try:
        scale = float(pathlib.Path(tmp, "fake_claude_scale").read_text())
    except (OSError, ValueError):
        scale = 1.0
    if argv[:2] == ["auth", "status"]:
        print(json.dumps({"authMethod": "claude.ai", "loggedIn": True}))
        return 0
    opts = {}
    i = 0
    while i < len(argv):
        if argv[i] in ("--model", "--system-prompt", "--json-schema", "--append-system-prompt"):
            opts[argv[i]] = argv[i + 1]
            i += 2
        else:
            i += 1
    stdin = sys.stdin.read()
    model = FULL.get(opts.get("--model", "sonnet"), opts.get("--model", "sonnet"))
    system = opts.get("--system-prompt", "")
    schema = json.loads(opts["--json-schema"]) if "--json-schema" in opts else None
    args_text = " ".join(argv)
    prompt = system + "\n" + args_text + "\n" + stdin
    n = tokens(prompt)
    state_path = os.path.join(tmp, "fake_claude_cache.json")
    try:
        stored = json.loads(pathlib.Path(state_path).read_text())
    except (OSError, ValueError):
        stored = []
    now = time.time()
    stored = [s for s in stored if now - s["t"] < 300]
    cached = 0
    if n >= 512:
        for s in stored:
            if s["model"] != model:
                continue
            k = 0
            for a, b in zip(s["p"], prompt):
                if a != b:
                    break
                k += 1
            cached = max(cached, k // 1024 * 1024)
        stored.append({"model": model, "t": now, "p": prompt})
        pathlib.Path(state_path).write_text(json.dumps(stored))
        ct = tokens(prompt[:cached]) if cached else 0
        usage = {"input_tokens": 0, "cache_read_input_tokens": ct, "cache_creation_input_tokens": n - ct}
    else:
        usage = {"input_tokens": n, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    # decide
    mid = (re.search(r"Mission (M-\w+)", stdin) or re.search(r"(M-\w+)", stdin)).group(1)
    start = re.search(r"Start key: (\S+?)[.\s]", stdin).group(1)
    values = dict(re.findall(r"VALUE\[([^\]]+)\]=(\d{5})", stdin))
    links = list(dict.fromkeys(re.findall(r"NEXT\[([^\]]+)\]=(\S+)", stdin)))
    receipt = re.search(r"RECEIPT\[" + mid + r"\]=R-", stdin) is not None
    known = [start] + [b for _, b in links]
    wanted = list(dict.fromkeys(k for k in known if k not in values))
    props = (schema or {}).get("properties", {"actions": {}})
    multi = "actions" in props or schema is None
    acts = []
    done = False
    if receipt:
        done = True
    elif wanted:
        acts = [{"tool": "lookup_record", "input": {"key": k}} for k in wanted]
        if not multi:
            acts = acts[:1]
    else:
        total = sum(int(v) for v in values.values())
        if model == "haiku":
            total += 1
        acts = [{"tool": "submit_deliverable", "input": {"text": f"ANSWER={total}; KEYS={','.join(sorted(values))}"}}]
    seen = "\n".join(f"VALUE[{k}]={v}" for k, v in values.items()) + "\n" + "\n".join(
        f"NEXT[{a}]={b}" for a, b in links)
    reply: dict = {}
    if multi:
        reply["actions"] = acts
    else:
        reply["action"] = acts[0] if acts else None
    if "notes" in props:
        reply["notes"] = seen
    if "done" in props:
        reply["done"] = done
    text = json.dumps(reply)
    out_tokens = tokens(text)
    r_in, r_cache, r_out = RATES[model]
    cached_t = usage["cache_read_input_tokens"]
    unc = n - cached_t
    dur = 0.2 + unc / r_in + cached_t / r_cache + out_tokens / r_out
    usage["output_tokens"] = out_tokens
    t0 = time.time()
    time.sleep(dur * scale)
    if True:
        with open(log, "a") as f:
            f.write(json.dumps({"mid": mid, "model": model, "t0": t0, "t1": time.time(), "usage": usage}) + "\n")
    print(json.dumps({"type": "result", "is_error": False, "result": text, "structured_output": reply,
                      "usage": usage, "modelUsage": {model: usage}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
