#!/usr/bin/env python3
"""Name Herdr spaces after the work in them, using Claude Haiku.

For each space: every terminal's recent conversation (a Claude Code agent's last
5 prompts and last 5 replies from its transcript) or, for other programs, the last
lines of its screen. All spaces go to Haiku in one `claude -p` call, so the names
come back distinct from each other. A name is "[project] topic": the project is
the space's repo (else folder), Haiku gives the topic. Dry run by default.

Usage:
  rename_spaces.py                     # propose a name for the space this terminal is in
  rename_spaces.py --apply             # rename it
  rename_spaces.py --all --apply       # every space with an agent
  rename_spaces.py --space facepop     # these spaces (id or current name; repeatable)
  rename_spaces.py --show-context      # print what Haiku would read, no call
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOME = Path.home()
MESSAGES_EACH = 5          # last N prompts and last N replies per agent
MESSAGE_CHARS = 300        # each message is cut to this
SCREEN_LINES = 15          # for terminals with no Claude transcript
SCREEN_WIDTH = 160
TAIL_BYTES = [256 * 1024, 2 * 1024 * 1024, 16 * 1024 * 1024]  # lines can be megabytes
MAX_TOPIC = 24  # Haiku is asked for 18; a little slack before a topic is rejected
HAIKU_TIMEOUT = 120

SYSTEM_PROMPT = """You name workspaces in a terminal app for coding agents.
Each workspace ("space") holds terminals; you get each terminal's recent conversation or screen.
Give every space a short topic saying what is being worked on there, so the person can tell the spaces apart at a glance in a sidebar.
The program shows each space as "[project] topic" and adds the project itself.

Rules:
- 1 to 3 words, at most 18 characters, lowercase except proper nouns and acronyms.
- Name the task or topic (e.g. "admin passcode", "flaky upload tests", "ios release 2.3"), not the tool ("claude", "terminal", "agent").
- Never include the project, repo or folder name: it is already in the brackets.
- Weigh the most recent messages most: the space is named for what it is doing now.
- Every topic must be different from every other topic in your answer.
- No quotes, brackets, emoji, or trailing punctuation.

Answer with only a JSON object mapping each space id to its topic, nothing else:
{"sp...": "topic", "sp...": "topic"}"""


def run(argv, timeout=30, input=None, env=None, cwd=None):
    return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=timeout,
                          input=input, env=env, cwd=cwd)


def hc_json(*args):
    r = run(["hc", *args, "--json"])
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return None


# ---------- Claude Code transcripts (same rules as ~/.config/herdr-app/mods/my-agents/last.js) ----------

def prompt_text(d):
    """A prompt the person typed: not a tool result, not Claude Code's own injected text."""
    if d.get("type") != "user" or d.get("isMeta") or d.get("isCompactSummary"):
        return None
    c = (d.get("message") or {}).get("content")
    if isinstance(c, str):
        text = c
    elif isinstance(c, list) and not any(b.get("type") == "tool_result" for b in c if isinstance(b, dict)):
        text = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    else:
        text = ""
    s = text.strip()
    return s if s and not s.startswith("<") and not s.startswith("[Image") else None


def reply_text(d):
    if d.get("type") != "assistant":
        return None
    c = (d.get("message") or {}).get("content")
    if not isinstance(c, list):
        return None
    s = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text").strip()
    return s or None


def transcript_path(pid):
    try:
        session = json.loads((HOME / ".claude" / "sessions" / f"{pid}.json").read_text())
    except (OSError, json.JSONDecodeError):
        return None
    sid, cwd = session.get("sessionId"), session.get("cwd")
    if not sid or not cwd:
        return None
    p = HOME / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd) / f"{sid}.jsonl"
    return p if p.exists() else None


def last_messages(path, skip_current_turn=False):
    """Up to MESSAGES_EACH prompts and MESSAGES_EACH replies, oldest first, as (who, text).

    skip_current_turn leaves out the newest prompt and everything after it: for the
    calling agent, whose newest prompt is the request to rename the space.
    """
    size = path.stat().st_size
    for n in TAIL_BYTES:
        with path.open("rb") as f:
            f.seek(max(0, size - n))
            lines = f.read().decode("utf-8", "replace").split("\n")
        prompts, replies, picked = 0, 0, []
        skipping = skip_current_turn
        for line in reversed(lines):  # a cut first line fails to parse and is skipped
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if skipping:
                skipping = prompt_text(d) is None
                continue
            reply = reply_text(d)
            if reply and replies < MESSAGES_EACH:
                replies += 1
                picked.append(("agent", reply))
                continue
            prompt = None if reply else prompt_text(d)
            if prompt and prompts < MESSAGES_EACH:
                prompts += 1
                picked.append(("user", prompt))
            if prompts >= MESSAGES_EACH and replies >= MESSAGES_EACH:
                break
        whole_file = n >= size
        if (prompts >= MESSAGES_EACH and replies >= MESSAGES_EACH) or whole_file or n == TAIL_BYTES[-1]:
            return list(reversed(picked))
    return []


def clip(s, n):
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def screen_tail(address):
    d = hc_json("read", address)
    if not d:
        return []
    lines = [l.rstrip() for l in (d.get("text") or "").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    tail = [clip(l, SCREEN_WIDTH) if l.strip() else "" for l in lines[-SCREEN_LINES:]]
    return tail if any(tail) else []


def git_branch(cwd):
    if not cwd:
        return None
    r = run(["git", "-C", cwd, "branch", "--show-current"], timeout=5)
    return r.stdout.strip() or None if r.returncode == 0 else None


# ---------- one terminal, one space ----------

def describe_terminal(term, me):
    """Text block for one terminal, or None when there is nothing to read."""
    address = term["terminal"]
    info = hc_json("get", address) or {}
    fg = info.get("foreground") or {}
    cwd = fg.get("cwd") or info.get("cwd")
    head = [f"### terminal {address} ({term.get('app') or fg.get('name') or 'shell'})"]
    if info.get("title"):
        head.append(f"title: {clip(info['title'], 120)}")
    if cwd:
        head.append(f"folder: {cwd.replace(str(HOME), '~', 1)}")
    branch = git_branch(cwd)
    if branch:
        head.append(f"git branch: {branch}")

    path = transcript_path(fg["pid"]) if fg.get("pid") else None
    msgs = last_messages(path, skip_current_turn=address == me) if path else []
    if msgs:
        body = [f"[{who}] {clip(text, MESSAGE_CHARS)}" for who, text in msgs]
    else:
        tail = screen_tail(address)
        if not tail:
            return None
        body = ["last screen lines:", *tail]
    return "\n".join(head + body)


def auto_name(space):
    """What Herdr calls the space when nobody named it: its first terminal's repo, else folder, `~` at home."""
    first = next((t for tab in space["tabs"] for t in tab["terminals"]), None)
    info = hc_json("get", first["terminal"]) if first else None
    cwd = info and ((info.get("foreground") or {}).get("cwd") or info.get("cwd"))
    if not cwd:
        return None
    if Path(cwd) == HOME:
        return "~"
    r = run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], timeout=5)
    return Path(r.stdout.strip() if r.returncode == 0 else cwd).name


def own_terminal():
    return os.environ.get("HC_TERMINAL_ID")


def space_terminals(space):
    return [t for tab in space["tabs"] for t in tab["terminals"]]


def gather(spaces, me):
    """{space id: context text}; spaces with nothing readable are left out."""
    flat = [(s["id"], t) for s in spaces for t in space_terminals(s)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        blocks = list(pool.map(lambda st: describe_terminal(st[1], me), flat))
    out = {}
    for (sid, _), block in zip(flat, blocks):
        if block:
            out.setdefault(sid, []).append(block)
    return {sid: "\n\n".join(bs) for sid, bs in out.items()}


# ---------- Haiku ----------

def haiku_call(prompt):
    """Haiku only reads text and answers: this script gathers everything itself.
    --tools "" leaves it no tool at all (no Bash, no file access), so text in a pane
    that tells it to run something cannot. No MCP servers, no settings or hooks, no
    saved session, an empty folder to start in, and no HC_* so it can't act in Herdr."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("HC_")}
    with tempfile.TemporaryDirectory() as empty:
        r = run(
            ["claude", "-p", "--model", "haiku", "--tools", "", "--no-session-persistence",
             "--strict-mcp-config", "--setting-sources", "", "--system-prompt", SYSTEM_PROMPT],
            timeout=HAIKU_TIMEOUT, input=prompt, env=env, cwd=empty,
        )
    if r.returncode != 0:
        sys.exit(f"claude -p failed ({r.returncode}): {r.stderr.strip() or r.stdout.strip()}")
    m = re.search(r"\{.*\}", r.stdout, re.DOTALL)
    try:
        answer = json.loads(m.group(0)) if m else None
    except json.JSONDecodeError:
        answer = None
    if not isinstance(answer, dict):
        sys.exit(f"Haiku did not answer with a JSON object:\n{r.stdout}")
    return answer


def ask_haiku(spaces, contexts, attempts=3):
    """{space id: topic}. Haiku sometimes leaves a space out; those are asked again,
    with the topics already given, so the answers stay distinct."""
    topics = {}
    for _ in range(attempts):
        missing = [s for s in spaces if clean_topic(topics.get(s["id"])) is None]
        if not missing:
            break
        parts = [f'## space {s["id"]} (current name: "{s["name"]}")\n{contexts[s["id"]]}' for s in missing]
        prompt = "Name each of these spaces.\n\n" + "\n\n".join(parts)
        if topics:
            used = ", ".join(json.dumps(t) for t in topics.values() if clean_topic(t))
            prompt += f"\n\nTopics already taken by other spaces, do not reuse: {used}"
        answer = haiku_call(prompt)
        topics.update({s["id"]: answer[s["id"]] for s in missing if s["id"] in answer})
    return topics


def clean_topic(topic):
    if not isinstance(topic, str):
        return None
    topic = re.sub(r"^\[[^\]]*\]", "", topic)  # a "[project]" Haiku added anyway
    topic = " ".join(topic.split()).strip(" \"'`.,;:")
    return topic if 0 < len(topic) <= MAX_TOPIC else None


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="rename the spaces (default: only propose)")
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument("--space", action="append", default=[], metavar="ID_OR_NAME",
                       help="these spaces instead of this terminal's; repeatable. Names match case-insensitively")
    scope.add_argument("--all", action="store_true",
                       help="every space with an agent (spaces with only shells or servers are left as they are)")
    ap.add_argument("--show-context", action="store_true", help="print what Haiku would read and stop")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    args = ap.parse_args()

    r = run(["herdr-app", "ls"])
    if r.returncode != 0:
        sys.exit(f"herdr-app ls failed: {r.stderr.strip()}")
    spaces = json.loads(r.stdout)["spaces"]
    me = own_terminal()
    skipped = []

    if args.space:
        wanted = [w.lower() for w in args.space]
        spaces = [s for s in spaces if s["id"] in args.space or s["name"].lower() in wanted]
        if not spaces:
            sys.exit(f"no space matches {args.space}")
    elif not args.all:
        if not me:
            sys.exit("$HC_TERMINAL_ID is not set, so there is no current space: pass --space or --all")
        spaces = [s for s in spaces if any(t["terminal"] == me for t in space_terminals(s))]
        if not spaces:
            sys.exit(f"terminal {me} is in no space of this window: pass --space or --all")
    candidates = []
    for s in spaces:
        if s.get("machine"):
            skipped.append((s, "on another machine; its transcripts are not here"))
        elif args.all and not any(t.get("app") for t in space_terminals(s)):
            skipped.append((s, "no agent"))
        else:
            candidates.append(s)

    contexts = gather(candidates, me)
    for s in candidates:
        if s["id"] not in contexts:
            skipped.append((s, "nothing readable in its terminals"))
    candidates = [s for s in candidates if s["id"] in contexts]

    if args.show_context:
        for s in candidates:
            print(f'## space {s["id"]} (current name: "{s["name"]}")\n{contexts[s["id"]]}\n')
        return

    topics = ask_haiku(candidates, contexts) if candidates else {}
    projects = dict(zip([s["id"] for s in candidates], ThreadPoolExecutor(8).map(auto_name, candidates)))
    results = []
    for s in candidates:
        topic, project = clean_topic(topics.get(s["id"])), projects[s["id"]]
        new = (f"[{project}] {topic}" if project else topic) if topic else None
        row = {"id": s["id"], "old": s["name"], "new": new, "status": ""}
        if not new:
            row["status"] = f"no usable topic from Haiku: {topics.get(s['id'])!r}"
        elif new == s["name"]:
            row["status"] = "unchanged"
        elif args.apply:
            # Undo to "" when the old name was Herdr's automatic one, so it keeps following the folder.
            row["undo"] = "" if s["name"] == project else s["name"]
            rr = run(["herdr-app", "do", "space.rename", "--id", s["id"], "--name", new])
            row["status"] = "renamed" if rr.returncode == 0 else f"failed: {(rr.stdout + rr.stderr).strip()}"
        else:
            row["status"] = "proposed"
        results.append(row)
    for s, why in skipped:
        results.append({"id": s["id"], "old": s["name"], "new": None, "status": f"skipped: {why}"})

    if args.json:
        print(json.dumps(results, indent=2))
        return
    w = max([len(x["old"]) for x in results] + [8])
    wn = max([len(x["new"] or "") for x in results] + [8]) + 3
    for x in results:
        arrow = f'-> {x["new"]}' if x["new"] else ""
        print(f'{x["old"]:<{w}}  {arrow:<{wn}}  {x["status"]}')
    renamed = [x for x in results if x["status"] == "renamed"]
    if renamed:
        print("\nUndo:")
        for x in renamed:
            print(f"herdr-app do space.rename --id {x['id']} --name {json.dumps(x['undo'])}")
    elif not args.apply and any(x["status"] == "proposed" for x in results):
        print("\nDry run. Re-run with --apply to rename.")


if __name__ == "__main__":
    main()
