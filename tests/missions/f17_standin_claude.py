#!/usr/bin/env python3
"""A stand-in `claude` for F17 practice runs and tests. It is not a model and never calls one.

It answers `claude auth status` as a claude.ai login, and `claude -p ... --json-schema ...` with F16 plan replies
worked out by plain rules from the request on stdin, for objectives shaped like the public practice objective
(docs/contracts/F17-practice.json): read the website, read the service's /docs, order the cheapest item of a kind
through the JSON API, write the deliverable JSON. It refuses a -p call that does not remove every tool.

Used as F17_CLAUDE for `F17_SET=practice` only, and by tests/missions/test_f17_mission.py.
"""
import json
import os
import re
import sys

URL = re.compile(r"https?://[^\s\"'<>)\]}]+")


def out(structured):
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "",
                      "structured_output": structured, "total_cost_usd": 0.0,
                      "usage": {"input_tokens": 0, "output_tokens": 0}}))
    return 0


def log(entry):
    path = os.environ.get("F17_STANDIN_LOG")
    if path:
        with open(path, "a") as f:
            f.write(json.dumps(entry) + "\n")


def clean(u):
    return u.rstrip(".,;:")


def objective_parts(text):
    urls = [clean(u) for u in URL.findall(text)]
    site = next((u for u in urls if "/docs" not in u), urls[0] if urls else "")
    api = next((u.rsplit("/docs", 1)[0] for u in urls if u.endswith("/docs")), "")
    m = re.search(r"write\s+(\S+?\.(?:json|csv|md))\s+with the keys\s+(.+?)(?:\.\s|\.$)", text, re.IGNORECASE)
    path, keys = (m.group(1), re.findall(r"\b([a-z_]+)\s*\(", m.group(2))) if m else ("", [])
    ref = re.search(r"client reference\s+([A-Za-z0-9-]+)", text, re.IGNORECASE)
    kind = re.search(r"cheapest\s+(\w+)", text, re.IGNORECASE)
    return {"site": site.rstrip("/"), "api": api.rstrip("/"), "path": path, "keys": keys,
            "ref": ref.group(1) if ref else "", "kind": kind.group(1) if kind else ""}


def check(parts):
    return {"capability": "workspace_check", "args": {"path": parts["path"], "json_keys": parts["keys"]},
            "expect": {"ok": True}}


def read_task(key, url):
    return {"key": key, "title": f"Read {url} [{key}]", "capability": "browser_read", "args": {"url": url},
            "done_check": {"capability": "http_get", "args": {"url": url}, "expect": {"status": 200}},
            "depends_on": []}


def plan(req):
    parts = objective_parts((req["objective"].get("detail") or "") + " " + req["objective"]["title"])
    tasks = [read_task("site", parts["site"] + "/")]
    if parts["api"]:
        tasks.append({"key": "docs", "title": "Read the service description [docs]", "capability": "http_get",
                      "args": {"url": parts["api"] + "/docs"},
                      "done_check": {"capability": "http_get", "args": {"url": parts["api"] + "/docs"},
                                     "expect": {"status": 200}}, "depends_on": []})
    return {"objective_check": check(parts), "projects": [], "tasks": tasks}


def rows_of(text):
    """Table rows as lists of cells, from rendered text (tab separated, as a browser renders a table)."""
    return [[c.strip() for c in line.split("\t")] for line in text.splitlines() if line.count("\t") >= 2]


def number(cell):
    try:
        return float(re.sub(r"[^0-9.]", "", cell))
    except ValueError:
        return None


def replan(req):
    parts = objective_parts((req["objective"].get("detail") or "") + " " + req["objective"]["title"])
    tasks = req["plan"]["tasks"]
    by_key = {t["key"]: t for t in tasks}
    done = {t["key"]: t.get("result") or {} for t in tasks if t["status"] == "done"}
    if req.get("trigger", {}).get("type") != "objective_unmet":
        return {"tasks": [], "drop": []}
    # 1. read every same-site page a read page links to
    read = {t["args"].get("url") for t in tasks if t["capability"] == "browser_read"}
    new = []
    for res in done.values():
        for link in res.get("links") or []:
            href = link[1] if isinstance(link, list) and len(link) > 1 else ""
            if href.startswith(parts["site"]) and href not in read and href.split("#")[0] not in read:
                read.add(href)
                new.append(read_task(f"page{len(read)}", href))
    if new:
        return {"tasks": new[:5], "drop": []}
    # 2. order the cheapest item of the kind asked for
    if "order" not in by_key:
        best = None
        for res in done.values():
            for row in rows_of(res.get("text") or ""):
                if parts["kind"] and not any(c.casefold() == parts["kind"].casefold() for c in row):
                    continue
                price = number(row[-1])
                if price is not None and (best is None or price < best[1]):
                    best = (row, price)
        if best is None:
            return {"tasks": [], "drop": []}
        row, price = best
        url = parts["api"] + "/v1/orders"
        body = {"tea_id": row[0], "bags": 1, "client_ref": parts["ref"]}
        return {"tasks": [{
            "key": "order", "title": f"Order {row[1]} [order]", "capability": "http_post_json",
            "args": {"url": url, "json": body, "lookup_query": {"client_ref": parts["ref"]}},
            "done_check": {"capability": "http_get", "args": {"url": f"{url}?client_ref={parts['ref']}"},
                           "expect": {"count": 1}}, "depends_on": []}], "drop": [],
            "_note": {"item": row[1], "price": price}}
    # 3. the deliverable, with the confirmation the service issued
    if "write" not in by_key and "order" in done:
        res = done["order"]
        conf = (res.get("response") or {}).get("confirmation") if isinstance(res.get("response"), dict) else None
        if conf is None:
            for rec in (res.get("evidence") or {}).get("records") or []:
                conf = conf or rec.get("confirmation")
        args = by_key["order"]["args"]["json"]
        item, price = None, None
        for r in done.values():
            for row in rows_of(r.get("text") or ""):
                if row and row[0] == args["tea_id"]:
                    item, price = row[1], number(row[-1])
        return {"tasks": [{
            "key": "write", "title": "Write the deliverable [write]", "capability": "workspace_write",
            "args": {"path": parts["path"], "json": {"tea": item, "price": price, "confirmation": conf}},
            "done_check": check(parts), "depends_on": []}], "drop": []}
    return {"tasks": [], "drop": []}


def main(argv):
    if argv[:2] == ["auth", "status"]:
        print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}))
        return 0
    if argv[:1] in (["--version"], ["-v"]):
        print("2.0.0 (Claude Code, F17 stand-in)")
        return 0
    if "-p" not in argv:
        print("stand-in claude: only auth status and -p are supported", file=sys.stderr)
        return 2
    i = argv.index("--tools") if "--tools" in argv else -1
    if i < 0 or i + 1 >= len(argv) or argv[i + 1] != "":
        print("stand-in claude: refused, a -p call must pass --tools \"\"", file=sys.stderr)
        return 2
    req = json.loads(sys.stdin.read())
    reply = plan(req) if req.get("kind") == "plan" else replan(req)
    reply.pop("_note", None)
    log({"kind": req.get("kind"), "trigger": (req.get("trigger") or {}).get("type"), "reply_tasks":
         [t["key"] for t in reply.get("tasks", [])]})
    return out(reply)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
