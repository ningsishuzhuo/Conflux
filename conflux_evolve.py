import argparse
from hashlib import sha256
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from conflux_handoff import exclusive_lock

CATEGORIES = ("routing_miss", "checklist_gap", "edge_case", "rework", "gate_block", "doc_drift", "friction")
CLOSED = ("accepted", "rejected", "superseded")
KEY = ("project", "run_id", "category", "target")
REQUIRED = (*KEY, "symptom", "root_cause")


def atomic_write(path, content):
    temporary = NamedTemporaryFile(dir=path.parent, delete=False)
    staged = Path(temporary.name)
    try:
        with temporary:
            temporary.write(content.encode("utf-8"))
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def read_events(path):
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def proposals(directory):
    for path in sorted(directory.glob("*.md")):
        try:
            content = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        metadata = dict(line.split(": ", 1) for line in content.split("\n")[1:5])
        yield path, {**{key.lower(): value for key, value in metadata.items()}, "markdown": content}


def render(value):
    return json.dumps(value, ensure_ascii=False)


def normalize_target(target):
    target = re.sub(r"/+", "/", target.strip().replace("\\", "/"))
    target = re.sub(r"^\s*(?:\./\s*)*", "", target)
    return re.sub(r"^\.(?=[\s/]*$)|[\s/]+$", "", target) if target != "/" else target


def record(args, path, directory, history, events):
    event = {key: getattr(args, key) for key in (*REQUIRED, "evidence", "impact")}
    key = tuple(event[field] for field in KEY)
    duplicate = any((*[row[field] for field in KEY[:-1]], normalize_target(row["target"])) == key
                    for row in events)
    if not duplicate:
        atomic_write(path, history + render(event) + "\n")
        events.append(event)
    if duplicate or args.impact.strip():
        sync_proposal(args.category, args.target, directory, events)
    print("duplicate" if duplicate else "recorded")


def sync_proposal(category, target, directory, events):
    related = [row for row in events if (row["category"], normalize_target(row["target"])) == (category, target)]
    while related and not related[-1]["impact"].strip():
        related.pop()
    if not related:
        return
    runs_by_project = {}
    for row in related:
        runs_by_project.setdefault(row["project"], set()).add(row["run_id"])
    if category != "gate_block" and len(runs_by_project) < 2 and max(map(len, runs_by_project.values())) < 3:
        return
    proposal_id = sha256(render([category, target]).encode("utf-8")).hexdigest()[:24]
    path = directory / f"{proposal_id}.md"
    lines = ["# Evolution proposal", f"ID: {proposal_id}", "Status: open",
             f"Category: {category}", f"Target: {render(target)}",
             "", f"Impact: {render(related[-1]['impact'])}", "", "Related events:"]
    lines.extend(f"- {render(row)}" for row in related)
    lines.extend(("", "须人工冻结后才改写规则/Skill。", ""))
    previous = read_events(path).split("\n")
    if previous[2:3] == ["Status: rejected"] or previous[:2] + previous[3:] == lines[:2] + lines[3:]:
        return
    directory.mkdir(exist_ok=True)
    atomic_write(path, "\n".join(lines))


def evolve(argv):
    parser = argparse.ArgumentParser(prog="conflux evolve", allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    default_dir = os.environ.get("CONFLUX_EVOLUTION_DIR") or "~/.local/state/conflux/evolution/"
    add = commands.add_parser("record", allow_abbrev=False)
    listing = commands.add_parser("list", allow_abbrev=False)
    resolve = commands.add_parser("resolve", allow_abbrev=False)
    for command in (add, listing, resolve):
        command.add_argument("--dir", default=default_dir, type=Path)
    for field in REQUIRED:
        add.add_argument("--" + field.replace("_", "-"), required=True,
                         choices=CATEGORIES if field == "category" else None)
    for field in ("evidence", "impact"):
        add.add_argument(f"--{field}", default="")
    listing.add_argument("--json", action="store_true")
    listing.add_argument("--status", choices=("open", *CLOSED))
    selector = resolve.add_mutually_exclusive_group(required=True)
    selector.add_argument("--id")
    selector.add_argument("--category", choices=CATEGORIES)
    resolve.add_argument("--status", required=True, choices=CLOSED)
    args = parser.parse_args(argv)
    if args.action == "record":
        args.target = normalize_target(args.target)
        if any(not getattr(args, field).strip() for field in REQUIRED):
            add.error("required values must not be blank and normalized target must not be \".\"")
    try:
        execute(args, args.dir.expanduser())
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    return 0


def list_state(args, path, proposal_dir):
    events = [json.loads(line) for line in read_events(path).split("\n") if line]
    items = [item for _, item in proposals(proposal_dir) if not args.status or item["status"] == args.status]
    for item in items:
        item["target"] = json.loads(item["target"])
    if args.json:
        print(render({"events": events, "proposals": items}))
    else:
        for event in events:
            print("Event:", render(event))
        for item in items:
            print(item["markdown"], end="")


def execute(args, directory):
    path = directory / "events.jsonl"
    proposal_dir = directory / "proposals"
    lock = directory / ".lock"
    if args.action == "list" and not lock.exists():
        list_state(args, path, proposal_dir)
        return
    if args.action == "record":
        directory.mkdir(parents=True, exist_ok=True)
    elif not directory.exists():
        print("resolved: 0")
        return
    with exclusive_lock(lock):
        if args.action == "list":
            list_state(args, path, proposal_dir)
            return
        if args.action == "record":
            history = read_events(path)
            events = [json.loads(line) for line in history.split("\n") if line]
            record(args, path, proposal_dir, history, events)
            return
        count = 0
        for proposal_path, item in proposals(proposal_dir):
            selected = item["id"] == args.id if args.id is not None else item["category"] == args.category
            if selected and item["status"] == "open":
                lines = item["markdown"].split("\n")
                lines[2] = f"Status: {args.status}"
                atomic_write(proposal_path, "\n".join(lines))
                count += 1
        print(f"resolved: {count}")
