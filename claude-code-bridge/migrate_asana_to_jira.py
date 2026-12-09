#!/usr/bin/env python3
"""Migrate Asana bridge tasks → Jira AR project.

Structure in AR:
  AR/OWNER bridge (Workstream, label: OWNER)
    └─ tasks labeled OWNER + private  OR  OWNER + work
  AR/FPGA3 bridge (Workstream, label: fpga3)
    └─ tasks labeled fpga3 + private  OR  fpga3 + work

Private = homelab, home, car, phone, family, personal
Work    = Amimon/OWNER, FPGA/BB3/Nesher, bench, Jira handoff, work email

Run:
  python3 migrate_asana_to_jira.py [--dry-run] [--project AR]

Idempotent: $SECRETS_DIR/<secret-file> holds parent keys.
work/.asana_jira_map.json tracks asana_gid → jira_key (re-run skips migrated).

Env vars required (auto-injected from $SECRETS_DIR/<secret-file>):
  ASANA_TOKEN, JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("BRIDGE_ROOT", "/path/to/home/claude-code-bridge"))
sys.path.insert(0, str(ROOT))

from jira_client import JiraClient, _text_to_adf  # noqa: E402
import urllib.error, urllib.parse, urllib.request

ASANA_TOKEN = os.environ.get("ASANA_TOKEN", "")
ASANA_BASE = "https://tracker.example.net/api/1.0"
ASANA_TASK_URL = "https://tracker.example.net/0/0/{gid}/f"

SOURCES: list[dict[str, Any]] = [
    {"project_gid": "<ID>", "name": "Claude Code Bridge",      "bridge_label": "OWNER"},
    {"project_gid": "<ID>", "name": "Claude Code Bridge FPGA3","bridge_label": "fpga3"},
]

MAP_FILE     = ROOT / "work" / ".asana_jira_map.json"
PARENTS_FILE = Path(os.path.expanduser("$SECRETS_DIR/<secret-file>"))

# ---- private/work classifier ----

WORK_KEYWORDS = re.compile(
    r"\b(amimon|OWNER|bb3|bb2|fpga|quartus|nesher|shahaf|orca|pandora|pandora|<NAME>"
    r"|jtag|bench|oscilloscope|dac|dsp|hdmi|wlan|wdi|whdi|verif|v&v|gerber|altium"
    r"|jira\s+handoff|handoff|crew|slack|work\s+email|OWNER\.OWNER@roco"
    r"|md62|bb2|scar|globallogic|lontune|teradek|keyserver|automation\s+tool)\b",
    re.IGNORECASE,
)

PRIVATE_KEYWORDS = re.compile(
    r"\b(homelab|OWNER|home\s*assistant|hass|ha\b|zwave|zigbee|z2m|esphome|esp32|esp8266"
    r"|cloudflare|nginx|docker|portainer|filebrowser|plex|jellyfin|nextcloud"
    r"|<NAME>|car\b|<NAME>|android\s+auto|tasker|phone\b|<NAME>|<NAME>\s*phone"
    r"|gym\b|workout|bicycle|bike\b|mtb\b|trail\b"
    r"|family|kids?\b|school|trip\b|museum|shopping|ali\b|aliexpress"
    r"|gmail|OWNER|personal\s+email|calendar\b"
    r"|solar|inverter|growatt|victron|mqtt|presence|e-?ink|eink|voice\s+bridge"
    r"|punch.?list|renovation|contractor|plumber|electrician)\b",
    re.IGNORECASE,
)


def classify_job(title: str, notes: str) -> str:
    """Return 'work' or 'private'. Defaults to 'private' when unsure."""
    text = f"{title} {notes}".lower()
    work_hits   = len(WORK_KEYWORDS.findall(text))
    priv_hits   = len(PRIVATE_KEYWORDS.findall(text))
    if work_hits > priv_hits:
        return "work"
    return "private"


# ---- Asana helpers ----

def _asana(method: str, path: str, **kwargs: Any) -> Any:
    url = f"{ASANA_BASE}{path}"
    headers = {"Authorization": f"Bearer {ASANA_TOKEN}", "Accept": "application/json"}
    body = None
    if "params" in kwargs:
        url += "?" + urllib.parse.urlencode(kwargs["params"], doseq=True)
    if "data" in kwargs:
        headers["Content-Type"] = "application/json"
        body = json.dumps({"data": kwargs["data"]}).encode()
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        txt = e.read().decode(errors="replace")[:400]
        raise RuntimeError(f"Asana HTTP {e.code} {url}: {txt}") from e


def _asana_paginate(path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    p = dict(params, limit=100)
    while True:
        resp = _asana("GET", path, params=p)
        out.extend(resp.get("data") or [])
        offset = (resp.get("next_page") or {}).get("offset")
        if not offset:
            break
        p = dict(params, limit=100, offset=offset)
    return out


def asana_get_tasks(project_gid: str) -> list[dict[str, Any]]:
    return _asana_paginate(
        f"/projects/{project_gid}/tasks",
        {"opt_fields": "gid,name,notes,completed,memberships.section.name,tags.name,created_at,modified_at"},
    )


def asana_get_stories(task_gid: str) -> list[dict[str, Any]]:
    return _asana_paginate(
        f"/tasks/{task_gid}/stories",
        {"opt_fields": "gid,type,text,created_at,created_by.name"},
    )


def asana_get_subtasks(task_gid: str) -> list[dict[str, Any]]:
    return _asana_paginate(
        f"/tasks/{task_gid}/subtasks",
        {"opt_fields": "gid,name,notes,completed"},
    )


# ---- map / parent files ----

def load_map() -> dict[str, str]:
    if MAP_FILE.exists():
        try:
            return json.loads(MAP_FILE.read_text())
        except Exception:
            pass
    return {}


def save_map(m: dict[str, str]) -> None:
    MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
    MAP_FILE.write_text(json.dumps(m, indent=2))


def load_parents() -> dict[str, str]:
    if PARENTS_FILE.exists():
        try:
            return json.loads(PARENTS_FILE.read_text())
        except Exception:
            pass
    return {}


def save_parents(p: dict[str, str]) -> None:
    PARENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    PARENTS_FILE.write_text(json.dumps(p, indent=2))


# ---- workstream setup ----

def ensure_workstreams(jira: JiraClient, project_key: str) -> dict[str, str]:
    """Ensure OWNER bridge and FPGA3 bridge Workstreams exist. Returns {label: key}."""
    parents = load_parents()
    needed = [("OWNER", "OWNER bridge"), ("fpga3", "FPGA3 bridge")]
    for label, name in needed:
        if label in parents:
            print(f"  Workstream '{name}': {parents[label]} (cached)")
            continue
        # Search AR for existing
        resp = jira.search_issues(
            f'project = {project_key} AND issuetype = Workstream AND summary = "{name}"',
            fields=["summary"],
            max_results=5,
        )
        hits = resp.get("issues") or []
        if hits:
            parents[label] = hits[0]["key"]
            print(f"  Workstream '{name}': {hits[0]['key']} (found existing)")
        else:
            watcher = "OWNER" if label == "OWNER" else "FPGA3"
            issue = jira.create_issue(
                project_key=project_key,
                summary=name,
                description_adf=_text_to_adf(
                    f"Parent folder for all Claude Code Bridge tasks from the {watcher} watcher.\n"
                    f"Tasks here carry the label '{label}' + 'private' or 'work'."
                ),
                labels=[label],
                issue_type="Workstream",
            )
            key = issue.get("key")
            parents[label] = key
            print(f"  Workstream '{name}': {key} (created)")
    save_parents(parents)
    return parents


# ---- status mapping ----

def section_name_to_jira_status(section_name: str, completed: bool) -> str:
    if completed:
        return "Done"
    low = section_name.lower()
    if "done" in low:
        return "Done"
    if "waiting" in low:
        return "In Progress"   # fallback; label 'waiting' marks it
    if "running" in low or "progress" in low:
        return "In Progress"
    if "failed" in low:
        return "Done"
    return "To Do"


# ---- description builder ----

def build_description(notes: str, task_gid: str) -> dict[str, Any]:
    text = (notes or "").strip()
    asana_link = ASANA_TASK_URL.format(gid=task_gid)
    footer = f"\n\n---\nImported from Asana: {asana_link}"
    return _text_to_adf((text if text else "*(no description)*") + footer)


# ---- comment body ----

def build_comment_body(text: str, author: str, created_at: str) -> str:
    date_part = created_at[:10] if created_at else ""
    return f"**{author} · {date_part}**\n\n{text}"


# ---- task content classifier ----

UNCERTAIN: list[tuple[str, str]] = []  # (summary, jira_key) for the [RESULT] list


# ---- migrate one task ----

def migrate_task(
    task: dict[str, Any],
    jira: JiraClient,
    project_key: str,
    bridge_label: str,
    parent_key: str | None,
    gid_map: dict[str, str],
    dry_run: bool,
    is_subtask: bool = False,
    indent: int = 0,
    skip_comments: bool = False,
) -> str | None:
    gid = task["gid"]
    if gid in gid_map:
        print(f"  {'  ' * indent}↷ {task.get('name','?')[:60]} → {gid_map[gid]} (already migrated)")
        return gid_map[gid]

    sections = [(m.get("section") or {}).get("name") or "" for m in (task.get("memberships") or [])]
    section_name = sections[0] if sections else ""
    target_status = section_name_to_jira_status(section_name, task.get("completed", False))

    # Private/work classification
    job_type = classify_job(task.get("name") or "", task.get("notes") or "")
    if job_type == "work" and bridge_label == "OWNER":
        UNCERTAIN.append((task.get("name") or "", "TBD"))  # OWNER work jobs are unusual

    # Build labels
    labels = [bridge_label, job_type]
    # Preserve "waiting" state via label since we may not have that Jira status
    if "waiting" in section_name.lower():
        labels.append("waiting")
    # Add extra Asana tags
    for t in (task.get("tags") or []):
        tag = (t.get("name") or "").strip()
        if tag and tag not in labels:
            labels.append(tag)

    description = build_description(task.get("notes") or "", gid)
    summary = (task.get("name") or "Unnamed task")[:255]

    print(f"  {'  ' * indent}→ {summary[:55]} [{target_status}] {labels}")

    if dry_run:
        fake_key = f"{project_key}-DRY"
        gid_map[gid] = fake_key
        return fake_key

    issue_type = "Task"
    try:
        result = jira.create_issue(
            project_key=project_key,
            summary=summary,
            description_adf=description,
            labels=labels,
            issue_type=issue_type,
            parent_key=parent_key if not is_subtask else None,
        )
    except Exception as e:
        print(f"    ✗ create failed: {e}")
        return None

    jira_key = result.get("key")
    if not jira_key:
        return None

    gid_map[gid] = jira_key
    save_map(gid_map)

    # Update UNCERTAIN list with real key
    if UNCERTAIN and UNCERTAIN[-1][0] == (task.get("name") or ""):
        UNCERTAIN[-1] = (UNCERTAIN[-1][0], jira_key)

    # Transition to target status (skip To Do — that's the default)
    if target_status != "To Do":
        ok = jira.transition_issue(jira_key, target_status)
        if not ok:
            print(f"    ⚠ could not transition {jira_key} to '{target_status}'")

    # Import comments (skip if --skip-comments or is a bridge session task)
    if not skip_comments:
        try:
            stories = asana_get_stories(gid)
            for story in stories:
                if story.get("type") != "comment":
                    continue
                text = (story.get("text") or "").strip()
                if not text:
                    continue
                author = (story.get("created_by") or {}).get("name") or "unknown"
                created_at = story.get("created_at") or ""
                try:
                    jira.add_comment(jira_key, build_comment_body(text, author, created_at))
                    time.sleep(0.1)
                except Exception as e:
                    print(f"    ⚠ comment failed: {e}")
        except Exception as e:
            print(f"    ⚠ stories fetch failed: {e}")

    return jira_key


# ---- saved filters ----

def try_create_filters(jira: JiraClient, project_key: str) -> None:
    filters = [
        ("Bridge – OWNER Private", f'project = {project_key} AND labels = "OWNER" AND labels = "private" ORDER BY created DESC'),
        ("Bridge – OWNER Work",    f'project = {project_key} AND labels = "OWNER" AND labels = "work" ORDER BY created DESC'),
        ("Bridge – FPGA3 Private",   f'project = {project_key} AND labels = "fpga3" AND labels = "private" ORDER BY created DESC'),
        ("Bridge – FPGA3 Work",      f'project = {project_key} AND labels = "fpga3" AND labels = "work" ORDER BY created DESC'),
    ]
    for name, jql in filters:
        try:
            result = jira._req("POST", "filter", body={
                "name": name,
                "jql": jql,
                "sharePermissions": [{"type": "AUTHENTICATED"}],
            })
            fid = result.get("id")
            print(f"  Filter '{name}': id={fid}")
        except Exception as e:
            print(f"  Filter '{name}' failed (may need permission): {e}")


# ---- main ----

def run(project_key: str = "AR", dry_run: bool = False, skip_comments: bool = False) -> dict[str, Any]:
    if not ASANA_TOKEN:
        sys.exit("ASANA_TOKEN not set in environment")

    jira = JiraClient.from_env()

    try:
        me = jira.myself()
        print(f"✓ Jira auth OK — {me.get('displayName')} ({me.get('emailAddress')})")
    except Exception as e:
        sys.exit(f"Jira auth failed: {e}")

    gid_map = load_map()
    print(f"Map file: {MAP_FILE} ({len(gid_map)} existing entries)")

    # Ensure workstream parents exist
    print("\nEnsuring workstream parents...")
    workstreams = ensure_workstreams(jira, project_key)
    print(f"  OWNER parent: {workstreams.get('OWNER')}  fpga3 parent: {workstreams.get('fpga3')}")

    stats: dict[str, Any] = {}

    for source in SOURCES:
        proj_gid     = source["project_gid"]
        proj_name    = source["name"]
        bridge_label = source["bridge_label"]
        parent_key   = workstreams.get(bridge_label)
        print(f"\n=== {proj_name} (gid {proj_gid}) → AR/{bridge_label} parent={parent_key} ===")

        try:
            tasks = asana_get_tasks(proj_gid)
        except Exception as e:
            print(f"  ✗ fetch failed: {e}")
            stats[proj_name] = {"error": str(e)}
            continue

        print(f"  {len(tasks)} tasks found")
        ok = skipped = failed = 0

        for task in tasks:
            gid = task["gid"]
            if gid in gid_map:
                skipped += 1
                continue
            jira_key = migrate_task(
                task, jira, project_key, bridge_label, parent_key,
                gid_map, dry_run, skip_comments=skip_comments,
            )
            if jira_key:
                ok += 1
                # Subtasks
                try:
                    subtasks = asana_get_subtasks(gid)
                    for sub in subtasks:
                        migrate_task(sub, jira, project_key, bridge_label, jira_key,
                                     gid_map, dry_run, is_subtask=True, indent=1,
                                     skip_comments=skip_comments)
                except Exception as e:
                    print(f"    ⚠ subtasks fetch failed: {e}")
                time.sleep(0.3)
            else:
                failed += 1

        stats[proj_name] = {"migrated": ok, "skipped": skipped, "failed": failed, "total": len(tasks)}
        print(f"  → migrated={ok} skipped={skipped} failed={failed}")

    # Try to create saved filters
    print("\nCreating saved filters...")
    if not dry_run:
        try_create_filters(jira, project_key)

    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migrate Asana bridge tasks → Jira AR")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--project", default="AR")
    parser.add_argument("--skip-comments", action="store_true",
                        help="Skip importing Asana comments (much faster; useful for bridge-session history noise)")
    args = parser.parse_args()

    if args.dry_run:
        print("DRY RUN — no issues will be created")

    stats = run(project_key=args.project, dry_run=args.dry_run, skip_comments=args.skip_comments)

    print("\n=== Summary ===")
    for proj, s in stats.items():
        print(f"  {proj}: {s}")

    if UNCERTAIN:
        print(f"\n=== Uncertain private/work classification ({len(UNCERTAIN)} tasks) ===")
        for name, key in UNCERTAIN:
            print(f"  {key}: {name[:60]}")
