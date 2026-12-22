#!/usr/bin/env python3
"""Deterministic fresh-reviewer CI gate. No LLM, no network, no spend.

Usage:
  ci_reviewer.py check --repo DIR --base REF --head REF
                       [--stamp FILE] [--stamp-ref base|head]
                       [--out FILE] [--json]

Independence: by default the frozen stamp is loaded from the BASE tree
(`--stamp-ref base`, `.factory/stamp.md` at the base ref), never from
the head under review. A head diff that changes the stamp, the reviewer
script, or any workflow file BLOCKs as always-human: the producer may
not edit the judge, the rules, or the frozen scope in the same change.
CI must also run the reviewer script extracted from the base ref (see
fresh-reviewer.yml), not the copy in the head worktree. `--stamp FILE`
is an operator-supplied local override, not for CI. `--stamp-ref head`
exists for local diagnosis only; stamp changes still BLOCK.

Diff is three-dot (`base...head`, merge-base), so commits that landed
on base after branching are not attributed to head.

Stamp contract (markdown, field lines anywhere in the file):
  workflow_id: WF-...            (required, non-empty)
  authority: <who/what may act>  (required, non-empty)
  allowed_paths: src/**, tests/** (REQUIRED, non-empty; or a `- item`
                                  list under it. Absent BLOCKs.
                                  Segment-aware globs: `*` does not
                                  cross `/`, `**` crosses segments,
                                  slash-less pattern matches basename.
                                  Both rename endpoints are checked.)
  - [x] C1: <criterion>          (at least one C<n> criterion required;
                                  unchecked `- [ ] C<n>` is a note)

Rules:
  BLOCK  missing/malformed stamp, allowed_paths absent, empty diff,
         changed/renamed file outside allowed_paths (either endpoint),
         stamp/reviewer/workflow/.gitmodules file changed
         (always-human), gitlink/submodule entry (mode 160000,
         always-human), secret-shaped content in known forms in any
         added/changed head blob (whole blob, binary and
         .gitattributes notwithstanding; value never echoed),
         test file deleted or renamed away while source changed,
         symlink target outside repo, bad repo/ref.
  NOTE   source changed with no test change, unchecked criterion,
         merge commit in range, binary file changed, large diff,
         symlink target inside repo, secret scan size cap reached.

Secret scan is a heuristic aid, fail-closed on known forms only. It
is never a guarantee a change is secret-free; a passing verdict is
not certified clean and the producer remains responsible. Known
non-goals: prose forms (``token is <value>``), k8s-style
``name: TOKEN`` / ``value: <value>`` pairs, and content beyond the
1 MiB per-blob scan cap (only the first 1 MiB is scanned; reaching
the cap is a NOTE, a secret past it is missed).
"""
import argparse
import fnmatch
import json
import posixpath
import re
import subprocess
import sys
from pathlib import Path

SOURCE_EXTS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".c",
    ".h", ".cpp", ".hpp", ".rb", ".php", ".sh", ".swift", ".kt", ".scala",
    ".cs", ".m", ".mm", ".pl", ".lua", ".ex", ".erl", ".hs", ".ml",
}
LARGE_FILES = 50
LARGE_LINES = 2000
SECRET_SCAN_CAP = 1024 * 1024  # bytes per blob; cap reached is a NOTE
STAMP_PATH = ".factory/stamp.md"

SECRET_PATTERNS = [
    ("openai-style key", re.compile(r"\bsk-(?:proj-|live_)?[A-Za-z0-9_-]{16,}")),
    ("github token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("aws access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
]
# Assignment forms include markdown emphasis around key/separator
# (**token**: v, *token*: v, - **API key:** v, __token__: v),
# bracket-quoted keys (["token"]="v"), quoted keys, env prefixes.
# Zero-width lookahead: overlapping scan, a preceding assignment
# cannot swallow a nested secret assignment.
_EMPH = r"(?:\*\*|__|\*|_)?"
SECRET_ASSIGN = re.compile(
    r"(?i)(?=(?:^|[\s{\[(\-:=])" + _EMPH + r"\[?[\"'`]?"
    r"(?:[A-Za-z0-9]+[_-])*(?:api[ _-]?key|access[ _-]?token|auth[ _-]?token|"
    r"client[ _-]?secret|private[ _-]?key|password|passwd|passphrase|"
    r"credentials?|secret|token)"
    r"(?:[_-][A-Za-z0-9]+)*[\"'`]?\]?" + _EMPH +
    r"[ \t]*[:=][ \t]*" + _EMPH + r"[ \t]*[\"'`]?"
    r"([^\s\"',}\]]+))"
)
# YAML next-line value: token:\n  <value> (indented, not itself a key)
SECRET_ASSIGN_NEXTLINE = re.compile(
    r"(?im)(?=(?:^|[\s{\[(\-:=])" + _EMPH + r"\[?[\"'`]?"
    r"(?:[A-Za-z0-9]+[_-])*(?:api[ _-]?key|access[ _-]?token|auth[ _-]?token|"
    r"client[ _-]?secret|private[ _-]?key|password|passwd|passphrase|"
    r"credentials?|secret|token)"
    r"(?:[_-][A-Za-z0-9]+)*[\"'`]?\]?" + _EMPH +
    r"[ \t]*:[ \t]*" + _EMPH + r"[ \t]*\r?\n[ \t]+(?:-[ \t]+)?"
    + _EMPH + r"[\"'`]?([^\s\"',}\]]+))"
)
EXEMPT_VALUES = {"none", "redacted", "[redacted]", "***", "null", "changeme",
                 "example", "placeholder", "todo"}


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=120,
    )


def git_bytes(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, timeout=120,
    )


def is_test_path(path):
    p = path.lower()
    name = p.rsplit("/", 1)[-1]
    return (
        "/tests/" in f"/{p}" or "/test/" in f"/{p}" or p.startswith("tests/")
        or name.startswith("test_") or name.startswith("test.")
        or "_test." in name or ".test." in name or ".spec." in name
        or name == "conftest.py"
    )


def is_source_path(path):
    return Path(path).suffix.lower() in SOURCE_EXTS and not is_test_path(path)


def parse_stamp(text):
    """Return (fields dict, problems list)."""
    fields = {"workflow_id": None, "authority": None,
              "criteria": [], "allowed_paths": None}
    problems = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip().lstrip("-* ").strip()
        low = line.lower()
        m = re.match(r"(?:workflow[_ ]?id)\s*:\s*(.+)$", low)
        if m and fields["workflow_id"] is None:
            fields["workflow_id"] = line.split(":", 1)[1].strip().strip("`\"'")
        m = re.match(r"authority\s*:\s*(.+)$", low)
        if m and fields["authority"] is None:
            fields["authority"] = line.split(":", 1)[1].strip()
        if re.match(r"allowed[_ ]?paths?\s*:", low):
            rest = line.split(":", 1)[1].strip()
            paths = []
            if rest:
                paths = [p.strip().strip("`\"'[]") for p in rest.split(",")]
                paths = [p for p in paths if p]
            else:
                j = i + 1
                while j < len(lines) and re.match(r"\s*[-*]\s+", lines[j]):
                    item = re.sub(r"^\s*[-*]\s+", "", lines[j]).strip()
                    if re.match(r"(?i)(workflow|authority|allowed)", item):
                        break
                    paths.append(item.strip("`\"'"))
                    j += 1
                i = j - 1
            fields["allowed_paths"] = paths
        i += 1
    seen = {}
    for raw in lines:
        m = re.search(r"-\s*\[([ xX])\]\s*(C\d+)\b", raw)
        if m:
            seen[m.group(2)] = "checked" if m.group(1).lower() == "x" else "unchecked"
    for raw in lines:
        for cid in re.findall(r"\b(C\d+)\b\s*[:.)-]", raw):
            seen.setdefault(cid, "declared")
    fields["criteria"] = [
        {"id": cid, "status": seen[cid]}
        for cid in sorted(seen, key=lambda c: int(c[1:]))
    ]
    if not fields["workflow_id"]:
        problems.append("stamp missing workflow_id")
    if not fields["authority"]:
        problems.append("stamp missing authority")
    if not fields["criteria"]:
        problems.append("stamp missing acceptance criteria (C1, C2, ...)")
    if fields["allowed_paths"] is None:
        problems.append("stamp missing allowed_paths (required)")
    elif not fields["allowed_paths"]:
        problems.append("stamp allowed_paths declared but empty")
    return fields, problems


def _match_segments(pat_segs, path_segs):
    """Segment-aware glob: * ? [..] within a segment, ** across segments."""
    if not pat_segs:
        return not path_segs
    head, rest = pat_segs[0], pat_segs[1:]
    if head == "**":
        return any(_match_segments(rest, path_segs[k:])
                   for k in range(len(path_segs) + 1))
    if not path_segs:
        return False
    return (fnmatch.fnmatchcase(path_segs[0], head)
            and _match_segments(rest, path_segs[1:]))


def path_allowed(path, patterns):
    for pat in patterns:
        pat = pat.strip().strip("/")
        if not pat:
            continue
        if pat.endswith("/**"):
            # src/** also covers src itself
            if path == pat[:-3]:
                return True
        if "/" not in pat:
            if fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], pat):
                return True
            continue
        if _match_segments(pat.split("/"), path.split("/")):
            return True
    return False


def load_stamp(repo, base, head, stamp_arg, stamp_ref, blocks):
    if stamp_arg:
        p = Path(stamp_arg)
        if not p.is_absolute():
            cand = Path(repo) / stamp_arg
            p = cand if cand.exists() else p
        if not p.is_file():
            blocks.append(f"stamp file not found: {stamp_arg}")
            return None
        return p.read_text(encoding="utf-8", errors="replace")
    ref = base if stamp_ref == "base" else head
    r = git(repo, "show", f"{ref}:{STAMP_PATH}")
    if r.returncode != 0:
        blocks.append(f"stamp missing: {STAMP_PATH} not in {stamp_ref} tree "
                      "(and no --stamp given)")
        return None
    return r.stdout


def endpoints(ch):
    """Both rename/copy endpoints, else the single path."""
    if "from" in ch:
        return [ch["from"], ch["path"]]
    return [ch["path"]]


def always_human_reason(path):
    if path == STAMP_PATH:
        return "stamp changed in head (frozen scope; always-human)"
    if path.rsplit("/", 1)[-1] == "ci_reviewer.py":
        return "reviewer script changed in head (always-human)"
    if path.startswith(".github/workflows/"):
        return "workflow file changed in head (always-human)"
    if path == ".gitmodules" or path.endswith("/.gitmodules"):
        return "submodule config changed in head (always-human)"
    return None


def head_blob(repo, head, path):
    """(mode, bytes) for path in head tree, or (None, None)."""
    r = git(repo, "ls-tree", "-z", head, "--", path)
    if r.returncode != 0 or not r.stdout.strip("\0"):
        return None, None
    entry = r.stdout.split("\0")[0]
    meta, _, _name = entry.partition("\t")
    parts = meta.split()
    if len(parts) < 3:
        return None, None
    mode, _typ, oid = parts[0], parts[1], parts[2]
    b = git_bytes(repo, "cat-file", "blob", oid)
    if b.returncode != 0:
        return mode, None
    return mode, b.stdout


def scan_blob_secrets(path, data, blocks, notes):
    if data is None:
        return
    if len(data) > SECRET_SCAN_CAP:
        notes.append(f"secret scan size cap reached ({SECRET_SCAN_CAP} bytes) "
                     f"for {path}: scanned first {SECRET_SCAN_CAP} of "
                     f"{len(data)} bytes")
        data = data[:SECRET_SCAN_CAP]
    # latin-1 keeps ASCII patterns intact inside binary blobs.
    text = data.decode("latin-1")
    hits = set()
    for kind, pat in SECRET_PATTERNS:
        if pat.search(text):
            hits.add(kind)
    for pat in (SECRET_ASSIGN, SECRET_ASSIGN_NEXTLINE):
        for m in pat.finditer(text):
            value = m.group(1).strip("`\"'*_")
            if re.fullmatch(r"[A-Za-z0-9_-]+:", value):
                continue  # next key, not a value; inner scan decides
            if value.lower() not in EXEMPT_VALUES:
                hits.add("secret assignment")
                break
    for kind in sorted(hits):
        blocks.append(f"secret-shaped content ({kind}) in head blob {path}")


def check(repo, base, head, stamp_arg, stamp_ref="base"):
    blocks, notes = [], []
    packet = {
        "verdict": None, "workflow_id": None, "repo": str(repo),
        "base": base, "head": head, "stamp_ref": stamp_ref,
        "changed_files": [], "criteria": [], "blocks": blocks,
        "notes": notes,
    }
    if not Path(repo).is_dir():
        blocks.append(f"repo not a directory: {repo}")
        packet["verdict"] = "BLOCK"
        return packet
    for ref, label in ((base, "base"), (head, "head")):
        r = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if r.returncode != 0:
            blocks.append(f"{label} ref not a commit in repo: {ref}")
    if blocks:
        packet["verdict"] = "BLOCK"
        return packet

    stamp_text = load_stamp(repo, base, head, stamp_arg, stamp_ref, blocks)
    fields = None
    if stamp_text is not None:
        fields, problems = parse_stamp(stamp_text)
        blocks.extend(f"malformed stamp: {p}" for p in problems)
        packet["workflow_id"] = fields["workflow_id"]
        packet["criteria"] = fields["criteria"]
        for c in fields["criteria"]:
            if c["status"] == "unchecked":
                notes.append(f"criterion {c['id']} unchecked in stamp")

    rng = f"{base}...{head}"  # three-dot: merge-base diff
    r = git(repo, "diff", "--name-status", "-M", "-z", rng)
    if r.returncode != 0:
        blocks.append(f"git diff failed: {r.stderr.strip()[:200]}")
        packet["verdict"] = "BLOCK"
        return packet
    parts = [p for p in r.stdout.split("\0") if p]
    changed = []
    idx = 0
    while idx < len(parts):
        status = parts[idx]
        if status[0] in "RC" and idx + 2 <= len(parts) - 1:
            changed.append({"status": status, "path": parts[idx + 2],
                            "from": parts[idx + 1]})
            idx += 3
        elif idx + 1 < len(parts):
            changed.append({"status": status, "path": parts[idx + 1]})
            idx += 2
        else:
            idx += 1
    packet["changed_files"] = changed

    if not changed:
        blocks.append(f"empty diff: {rng} changes no files")

    # Independence + scope: both rename endpoints checked.
    for ch in changed:
        for path in endpoints(ch):
            reason = always_human_reason(path)
            if reason:
                blocks.append(f"always-human: {reason}: {path}")
            if fields and fields["allowed_paths"]:
                if not path_allowed(path, fields["allowed_paths"]):
                    blocks.append(
                        f"changed file outside allowed_paths: {path}")

    # Head-blob checks: secrets + symlinks + gitlinks, regardless of
    # binary or .gitattributes diff suppression.
    for ch in changed:
        path = ch["path"]
        # Gitlink/submodule (mode 160000) in head or base: always-human.
        # Its content is another repo the reviewer cannot see.
        for ref, p in ((head, path), (base, ch.get("from", path))):
            m, _ = head_blob(repo, ref, p)
            if m == "160000":
                blocks.append(
                    f"always-human: gitlink/submodule entry "
                    f"(mode 160000) changed: {p}")
                break
        if ch["status"].startswith("D"):
            continue
        mode, data = head_blob(repo, head, path)
        if mode == "120000":
            target = (data or b"").decode("utf-8", errors="replace").strip()
            if posixpath.isabs(target):
                blocks.append(
                    f"symlink target outside repo: {path} -> {target}")
            else:
                resolved = posixpath.normpath(
                    posixpath.join(posixpath.dirname(path), target))
                if resolved == ".." or resolved.startswith("../"):
                    blocks.append(
                        f"symlink target outside repo: {path} -> {target}")
                else:
                    notes.append(
                        f"symlink inside repo: {path} -> {target}")
        scan_blob_secrets(path, data, blocks, notes)

    source_changed = [c for c in changed
                      if any(is_source_path(p) for p in endpoints(c))]
    test_changed = [c for c in changed
                    if is_test_path(c["path"])]
    deleted_tests = []
    for c in changed:
        if c["status"].startswith("D") and is_test_path(c["path"]):
            deleted_tests.append(c["path"])
        elif (c["status"].startswith("R") and "from" in c
              and is_test_path(c["from"]) and not is_test_path(c["path"])):
            deleted_tests.append(c["from"])  # renamed away = deleted test
    if deleted_tests and source_changed:
        for p in deleted_tests:
            blocks.append(f"test file deleted while source changed: {p}")
    if source_changed and not test_changed:
        notes.append("source changed with no test change: "
                     + ", ".join(c["path"] for c in source_changed[:5]))

    r = git(repo, "rev-list", "--merges", "--count", f"{base}..{head}")
    if r.returncode == 0 and int(r.stdout.strip() or 0) > 0:
        notes.append(f"merge commit(s) in range: {r.stdout.strip()}")

    r = git(repo, "diff", "--numstat", "-M", rng)
    total_lines = 0
    for line in r.stdout.splitlines():
        cols = line.split("\t")
        if len(cols) >= 3 and cols[0] == "-" and cols[1] == "-":
            notes.append(f"binary file changed: {cols[2]}")
        elif len(cols) >= 2 and cols[0].isdigit() and cols[1].isdigit():
            total_lines += int(cols[0]) + int(cols[1])
    if len(changed) > LARGE_FILES or total_lines > LARGE_LINES:
        notes.append(f"large diff: {len(changed)} files, "
                     f"{total_lines} changed lines")

    packet["blocks"] = list(dict.fromkeys(blocks))
    packet["notes"] = list(dict.fromkeys(notes))
    packet["verdict"] = ("BLOCK" if packet["blocks"]
                         else "PASS_WITH_NOTES" if packet["notes"] else "PASS")
    return packet


def render_human(packet):
    lines = [f"verdict: {packet['verdict']}",
             f"workflow_id: {packet['workflow_id'] or '-'}",
             f"range: {packet['base']}...{packet['head']}",
             f"stamp_ref: {packet.get('stamp_ref', 'base')}",
             f"changed_files: {len(packet['changed_files'])}"]
    for ch in packet["changed_files"]:
        src = f"{ch['from']} -> " if "from" in ch else ""
        lines.append(f"  {ch['status']} {src}{ch['path']}")
    if packet["criteria"]:
        lines.append("criteria:")
        for c in packet["criteria"]:
            lines.append(f"  {c['id']}: {c['status']}")
    for b in packet["blocks"]:
        lines.append(f"BLOCK: {b}")
    for n in packet["notes"]:
        lines.append(f"NOTE: {n}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--repo", required=True)
    c.add_argument("--base", required=True)
    c.add_argument("--head", required=True)
    c.add_argument("--stamp", help="operator-supplied stamp file (local "
                                    "override; not for CI)")
    c.add_argument("--stamp-ref", choices=("base", "head"), default="base",
                   help="tree to load .factory/stamp.md from "
                        "(default base: frozen, independent of head)")
    c.add_argument("--out")
    c.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    packet = check(args.repo, args.base, args.head, args.stamp,
                   args.stamp_ref)
    if args.out:
        Path(args.out).write_text(json.dumps(packet, indent=2) + "\n",
                                  encoding="utf-8")
    if args.json:
        print(json.dumps(packet, indent=2))
    else:
        print(render_human(packet))
    return 1 if packet["verdict"] == "BLOCK" else 0


if __name__ == "__main__":
    sys.exit(main())
