"""What the assistant DID in a turn of a Claude Code or Codex session — read from the session's own file.

A coding session is understood by its work, not only by what was said (user, 2026-12-21: "lets start syncing tool
calls, because we will need code edits, repo names, PRs raised"). So each synced turn carries, beside the person's
requests and the assistant's closing reply, one ``work`` block:

    repos      the repositories the turn worked in: name (owner/name from the remote), host, folder, branch
    edits      each file changed: its path inside the repository, how (edit · write · add · delete), the lines put in
               and taken out, and those lines themselves, clipped
    commands   each command run, clipped; what it printed only for git and gh (a commit, a push, a pull request)
    reads      the files opened (paths only — never what was in them)
    prs        pull requests raised or worked on (their links)
    commits    commits made (short hash, message, branch)
    tools      how many times each tool was called

What never leaves the laptop on this path: thinking, what a file held when it was read, what a command printed (git and
gh apart), the lines of a file whose name says it holds secrets, and anything a subagent did in its own file.

One ``Work`` per turn: ``call`` for each tool call, ``result`` for what came back, ``done`` for the block (``None`` when
nothing was done). Every function here answers quietly for what it cannot read, and never raises.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

EDITS_MAX = 60                  # files changed in one turn that are named; past this they are counted
DIFF_CHARS = 1_500              # the lines of one change, as sent
DIFFS_TOTAL = 12_000            # … and of every change of the turn together; past this a change keeps its counts only
COMMANDS_MAX = 40
CMD_CHARS = 300
OUT_CHARS = 600                 # what git or gh printed
READS_MAX = 60
PRS_MAX = 10
COMMITS_MAX = 20
TOOLS_MAX = 30
PATH_CHARS = 240
CUT = " …[cut]"

EDIT_TOOLS = {"edit": "edit", "multiedit": "edit", "write": "write", "notebookedit": "edit", "str_replace_editor": "edit",
              "str_replace_based_edit_tool": "edit", "create": "write"}
READ_TOOLS = ("read", "notebookread", "view")
SHELL_TOOLS = ("bash", "shell", "exec_command", "shell_command", "local_shell", "container.exec", "unified_exec")
PATCH_TOOLS = ("apply_patch",)

# The commands whose answer is kept: the ones that make a commit, send it, or raise or move a pull request.
_GIT = re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?(?:commit|push|merge|tag|cherry-pick|revert|rebase)\b|"
                  r"\bgit\s+(?:checkout\s+-[bB]|switch\s+-[cC])\b|\b(?:gh|glab|hub)\s+(?:pr|mr|release|pull-request)\b")
_CD = re.compile(r"""^\s*cd\s+(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))\s*(?:&&|;)""")
_COMMIT_CMD = re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?commit\b")
_COMMIT_MSG = re.compile(r"""-m\s+(?:"((?:[^"\\]|\\.)*)"|'([^']*)')""")
_PR_NEW = re.compile(r"\b(?:gh\s+pr\s+create|glab\s+mr\s+create|hub\s+pull-request)\b")
_PR_URL = re.compile(r"https://[A-Za-z0-9.\-]+/[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-/]+?/(?:pull|merge_requests|pull-requests)/\d+")
_COMMIT = re.compile(r"^\[([^\s\]]+)(?: \(root-commit\))? ([0-9a-f]{7,40})\] (.+)$", re.M)
_SECRET_FILE = re.compile(r"(?i)(^|/)(\.env(\..+)?|.*\.pem|.*\.key|.*\.p12|.*\.pfx|id_[rd]sa|id_ed25519|credentials(\..+)?|"
                          r"secrets?(\..+)?|.*\.keystore|\.netrc|\.npmrc|\.pypirc)$")
_PATCH_FILE = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+)$")

_repo_cache: Dict[str, Optional[Dict[str, str]]] = {}


def _clip(text: Any, n: int) -> str:
    t = str(text or "").replace("\x00", "")
    return t if len(t) <= n else t[:n] + CUT


def _one_line(text: Any, n: int) -> str:
    return _clip(" ".join(str(text or "").split()), n)


def _lines(text: Any) -> int:
    t = str(text or "")
    return (t.count("\n") + (0 if t.endswith("\n") else 1)) if t else 0


# ── which repository a path belongs to ───────────────────────────────────────

def remote_name(url: str) -> Tuple[str, str]:
    """A remote's address → ``(host, owner/name)``; a sign-in written inside it is never kept."""
    u = str(url or "").strip()
    if not u:
        return "", ""
    m = re.match(r"^(?:[A-Za-z0-9_.\-]+@)?([A-Za-z0-9.\-]+):(?!//)(.+)$", u)          # git@github.com:owner/name.git
    if m:
        host, path = m.group(1), m.group(2)
    else:
        m = re.match(r"^[a-z][a-z0-9+.\-]*://(?:[^@/\s]+@)?([^/:\s]+)(?::\d+)?/(.+)$", u, re.I)
        if not m:
            return "", ""
        host, path = m.group(1), m.group(2)
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return host.lower()[:80], path[:160]


def _git_dir(root: str) -> Tuple[str, str]:
    """``(the folder holding HEAD, the folder holding config)`` of a checkout — a worktree keeps them apart."""
    dot = os.path.join(root, ".git")
    if os.path.isdir(dot):
        return dot, dot
    try:
        with open(dot, encoding="utf-8", errors="replace") as fh:
            first = fh.readline().strip()
        if first.startswith("gitdir:"):
            own = first[7:].strip()
            own = own if os.path.isabs(own) else os.path.normpath(os.path.join(root, own))
            common = own
            try:
                with open(os.path.join(own, "commondir"), encoding="utf-8", errors="replace") as fh:
                    c = fh.readline().strip()
                common = c if os.path.isabs(c) else os.path.normpath(os.path.join(own, c))
            except OSError:
                pass
            return own, common
    except OSError:
        pass
    return "", ""


def _origin(config_dir: str) -> str:
    """The address of the remote named origin (else the first remote) in a checkout's config."""
    first, section = "", ""
    try:
        with open(os.path.join(config_dir, "config"), encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if line.startswith("["):
                    section = line
                elif section.startswith("[remote") and line.replace(" ", "").startswith("url="):
                    url = line.split("=", 1)[1].strip()
                    if '"origin"' in section:
                        return url
                    first = first or url
    except OSError:
        pass
    return first


def _branch(head_dir: str) -> str:
    try:
        with open(os.path.join(head_dir, "HEAD"), encoding="utf-8", errors="replace") as fh:
            head = fh.readline().strip()
        return head.rsplit("refs/heads/", 1)[1][:120] if "refs/heads/" in head else ""
    except OSError:
        return ""


def repo_of(path: str) -> Optional[Dict[str, str]]:
    """The repository a file or folder sits in: ``{root, name, host, folder, branch}`` — found by walking up to the
    checkout's own ``.git``; ``None`` outside any. A path that is gone is looked up from its nearest folder that is
    still there."""
    p = os.path.abspath(os.path.expanduser(str(path or "")))
    if not p or p == os.sep:
        return None
    cur = p if os.path.isdir(p) else os.path.dirname(p)
    start, steps = cur, 0
    if start in _repo_cache:
        return _repo_cache[start]
    found: Optional[Dict[str, str]] = None
    while cur and steps < 40:
        if cur in _repo_cache and cur != start:
            found = _repo_cache[cur]
            break
        if os.path.exists(os.path.join(cur, ".git")) and cur.rstrip(os.sep) != os.path.expanduser("~").rstrip(os.sep):
            head_dir, config_dir = _git_dir(cur)             # (a home folder kept in git is not a project)
            host, name = remote_name(_origin(config_dir)) if config_dir else ("", "")
            found = {"root": cur, "name": name or os.path.basename(cur.rstrip(os.sep)), "host": host,
                     "folder": os.path.basename(cur.rstrip(os.sep))[:120], "branch": _branch(head_dir) if head_dir else ""}
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur, steps = parent, steps + 1
    _repo_cache[start] = found
    return found


def shown_path(path: str, repo: Optional[Dict[str, str]]) -> str:
    """A path as it is sent: inside its repository, else from the home folder, else as it is."""
    p = os.path.abspath(os.path.expanduser(str(path or "")))
    if repo and (p == repo["root"] or p.startswith(repo["root"].rstrip(os.sep) + os.sep)):
        return os.path.relpath(p, repo["root"])[:PATH_CHARS]
    home = os.path.expanduser("~")
    if home and p.startswith(home.rstrip(os.sep) + os.sep):
        return ("~/" + os.path.relpath(p, home))[:PATH_CHARS]
    return p[:PATH_CHARS]


# ── a turn's work ────────────────────────────────────────────────────────────

def _change_text(old: Any, new: Any) -> str:
    out = [f"- {ln}" for ln in str(old or "").splitlines()] + [f"+ {ln}" for ln in str(new or "").splitlines()]
    return "\n".join(out)


def patch_files(patch: str) -> List[Dict[str, Any]]:
    """Codex's patch text → one change per file: ``{path, op, added, removed, diff}``."""
    out: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for raw in str(patch or "").splitlines():
        m = _PATCH_FILE.match(raw)
        if m:
            cur = {"path": m.group(2).strip(), "op": {"Add": "add", "Update": "edit", "Delete": "delete"}[m.group(1)],
                   "added": 0, "removed": 0, "lines": []}
            out.append(cur)
        elif cur is None or raw.startswith("***"):
            continue
        elif raw.startswith("+"):
            cur["added"] += 1
            cur["lines"].append("+ " + raw[1:])
        elif raw.startswith("-"):
            cur["removed"] += 1
            cur["lines"].append("- " + raw[1:])
    for c in out:
        c["diff"] = "\n".join(c.pop("lines"))
    return out


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


class Work:
    """One turn's work, gathered as its tool calls are read in order."""

    def __init__(self, cwd: str = "", branch: str = "", remote: str = ""):
        self.cwd, self.branch, self.remote = cwd, branch, remote     # the session's own, where its file states them
        self.repos: List[Dict[str, str]] = []
        self._by_root: Dict[str, int] = {}
        self.edits: List[Dict[str, Any]] = []
        self.more_edits = 0
        self.commands: List[Dict[str, Any]] = []
        self.more_commands = 0
        self.reads: List[Dict[str, Any]] = []
        self._read_seen: set = set()
        self.prs: List[Dict[str, Any]] = []
        self.commits: List[Dict[str, Any]] = []
        self.tools: Dict[str, int] = {}
        self._waiting: Dict[str, Tuple[str, Any]] = {}       # call id → (what it was, its record)
        self._cwd_now = cwd                                  # the folder the call being read was made in
        self._diff_chars = 0

    # — repositories —
    def _repo(self, path: str, branch: str = "") -> Tuple[int, Optional[Dict[str, str]]]:
        repo = repo_of(path) if path else None
        if repo is None:
            return -1, None
        branch = repo["branch"] or branch                # the checkout's own branch; the line's only when that is unread
        idx = self._by_root.get(repo["root"])
        if idx is None:
            host, name = repo["host"], repo["name"]
            if not host and self.remote and self.cwd and repo_of(self.cwd) is repo:
                host, name = remote_name(self.remote)[0], remote_name(self.remote)[1] or name
            idx = len(self.repos)
            self._by_root[repo["root"]] = idx
            self.repos.append({"name": name, "host": host, "folder": repo["folder"], "branch": branch or repo["branch"]})
        elif branch and not self.repos[idx].get("branch"):
            self.repos[idx]["branch"] = branch
        return idx, repo

    # — what was called —
    def call(self, name: str, args: Any, cwd: str = "", branch: str = "", call_id: str = "") -> None:
        try:
            self._call(str(name or ""), args if isinstance(args, dict) else {}, cwd or self.cwd, branch or self.branch,
                       str(call_id or ""))
        except Exception:
            pass

    def _call(self, name: str, args: Dict[str, Any], cwd: str, branch: str, call_id: str) -> None:
        short = name.rsplit("__", 1)[-1] if name.startswith("mcp__") else name
        key = short.lower()
        self._cwd_now = cwd
        label = name[:80]
        if label in self.tools or len(self.tools) < TOOLS_MAX:
            self.tools[label] = self.tools.get(label, 0) + 1
        if key in EDIT_TOOLS:
            path = str(args.get("file_path") or args.get("notebook_path") or args.get("path") or "")
            if not path:
                return
            if isinstance(args.get("edits"), list):
                pairs = [(e.get("old_string"), e.get("new_string")) for e in args["edits"] if isinstance(e, dict)]
            elif "content" in args or "file_text" in args:
                pairs = [("", args.get("content") if "content" in args else args.get("file_text"))]
            else:
                pairs = [(args.get("old_string") or args.get("old_str"), args.get("new_string") or args.get("new_str")
                          or args.get("new_source"))]
            op = EDIT_TOOLS[key] if not ("content" in args or "file_text" in args) else "write"
            self._edit(path if os.path.isabs(path) else os.path.join(cwd or "", path), op,
                       sum(_lines(n) for _o, n in pairs), sum(_lines(o) for o, _n in pairs),
                       "\n".join(_change_text(o, n) for o, n in pairs), branch, call_id)
        elif key in READ_TOOLS:
            path = str(args.get("file_path") or args.get("notebook_path") or args.get("path") or "")
            if path:
                self._read(path if os.path.isabs(path) else os.path.join(cwd or "", path), branch)
        elif key in PATCH_TOOLS:
            self._patch(str(args.get("input") or args.get("patch") or args.get("diff") or ""), cwd, branch, call_id)
        elif key in SHELL_TOOLS:
            cmd = args.get("command") if "command" in args else args.get("cmd")
            if isinstance(cmd, list):                    # ["bash", "-lc", "<the line>"] or the words of one command
                cmd = cmd[-1] if len(cmd) >= 3 and str(cmd[1]).startswith("-") else " ".join(str(c) for c in cmd)
            text = str(cmd or "")
            where = str(args.get("workdir") or args.get("cwd") or cwd or "")
            went = _CD.match(text)                       # "cd <folder> && …": the command runs there
            if went:
                to = os.path.expanduser((went.group(1) or went.group(2) or went.group(3) or "").strip())
                where = to if os.path.isabs(to) else os.path.normpath(os.path.join(where or "", to))
            if "*** Begin Patch" in text:                # a patch handed to the shell
                self._patch(text[text.index("*** Begin Patch"):], where, branch, call_id)
            elif text.strip():
                self._command(text, where, branch, call_id)

    def _edit(self, path: str, op: str, added: int, removed: int, diff: str, branch: str, call_id: str) -> None:
        idx, repo = self._repo(path, branch)
        shown = shown_path(path, repo)
        rec: Dict[str, Any] = {"repo": idx, "path": shown, "op": op, "added": int(added), "removed": int(removed)}
        if diff and not _SECRET_FILE.search(shown.replace(os.sep, "/")):
            room = max(0, DIFFS_TOTAL - self._diff_chars)
            if room >= 200:
                rec["diff"] = _clip(diff, min(DIFF_CHARS, room))
                self._diff_chars += len(rec["diff"])
        if len(self.edits) >= EDITS_MAX:
            self.more_edits += 1
            return
        self.edits.append(rec)
        if call_id:
            self._waiting[call_id] = ("edit", rec)

    def _patch(self, patch: str, cwd: str, branch: str, call_id: str) -> None:
        recs = []
        for c in patch_files(patch):
            path = c["path"] if os.path.isabs(c["path"]) else os.path.join(cwd or "", c["path"])
            before = len(self.edits)
            self._edit(path, c["op"], c["added"], c["removed"], c["diff"], branch, "")
            recs += self.edits[before:]
        if call_id and recs:
            self._waiting[call_id] = ("edits", recs)

    def _read(self, path: str, branch: str) -> None:
        idx, repo = self._repo(path, branch)
        shown = shown_path(path, repo)
        if (idx, shown) in self._read_seen or len(self.reads) >= READS_MAX:
            return
        self._read_seen.add((idx, shown))
        self.reads.append({"repo": idx, "path": shown})

    def _command(self, text: str, cwd: str, branch: str, call_id: str) -> None:
        if len(self.commands) >= COMMANDS_MAX:
            self.more_commands += 1
            return
        idx, _repo = self._repo(cwd, branch) if cwd else (-1, None)
        rec: Dict[str, Any] = {"repo": idx, "cmd": _one_line(text, CMD_CHARS), "ok": True}
        rec["_git"] = bool(_GIT.search(text))
        rec["_pr_new"] = bool(_PR_NEW.search(text))
        if _COMMIT_CMD.search(text):                     # a quiet commit prints nothing: its message is in the command
            m = _COMMIT_MSG.search(text)
            rec["_commit_msg"] = _one_line(((m.group(1) or m.group(2) or "") if m else "").split("\\n")[0].split("\n")[0], 200)
            rec["_commit"] = True
        self.commands.append(rec)
        if call_id:
            self._waiting[call_id] = ("command", rec)

    # — what came back —
    def result(self, call_id: str, content: Any = "", is_error: Any = False) -> None:
        try:
            kind, rec = self._waiting.pop(str(call_id or ""), ("", None))
            if rec is None:
                return
            failed = bool(is_error)
            if kind == "edit" and failed:                # the change was refused: it never happened
                if rec in self.edits:
                    self.edits.remove(rec)
            elif kind == "edits" and failed:
                for r in rec:
                    if r in self.edits:
                        self.edits.remove(r)
            elif kind == "command":
                text = _result_text(content)
                code = re.search(r"Process exited with code (\d+)", text[:400])
                rec["ok"] = not failed and not (code and code.group(1) != "0")
                if rec.get("_git"):
                    if "\nOutput:\n" in text[:600]:              # Codex puts its own header before what was printed
                        text = text.split("\nOutput:\n", 1)[1]
                    rec["out"] = _clip(text.strip(), OUT_CHARS)
                    named = 0
                    for m in _COMMIT.finditer(text):
                        if len(self.commits) < COMMITS_MAX:
                            self.commits.append({"repo": rec["repo"], "branch": m.group(1)[:120], "sha": m.group(2)[:12],
                                                 "msg": _one_line(m.group(3), 200)})
                            named += 1
                    if rec.get("_commit") and rec["ok"] and not named and len(self.commits) < COMMITS_MAX:
                        self.commits.append({"repo": rec["repo"], "branch": "", "sha": "", "msg": rec.get("_commit_msg") or ""})
                    for url in dict.fromkeys(_PR_URL.findall(text + "\n" + rec["cmd"])):
                        if len(self.prs) < PRS_MAX and not any(p["url"] == url for p in self.prs):
                            self.prs.append({"repo": rec["repo"], "url": url[:300], "new": bool(rec.get("_pr_new"))})
        except Exception:
            pass

    # — the block —
    def done(self) -> Optional[Dict[str, Any]]:
        """The turn's work as it is posted; ``None`` when the assistant changed nothing, ran nothing and read nothing."""
        try:
            if not (self.edits or self.commands or self.reads or self.prs or self.commits):
                return None
            out: Dict[str, Any] = {"repos": self.repos}
            if self.edits:
                out["edits"] = self.edits
            if self.more_edits:
                out["more_edits"] = self.more_edits
            if self.commands:
                out["commands"] = [{k: v for k, v in c.items() if not k.startswith("_")} for c in self.commands]
            if self.more_commands:
                out["more_commands"] = self.more_commands
            if self.reads:
                out["reads"] = self.reads
            if self.prs:
                out["prs"] = self.prs
            if self.commits:
                out["commits"] = self.commits
            if self.tools:
                out["tools"] = self.tools
            json.dumps(out)                              # what cannot be sent is not sent
            return out
        except Exception:
            return None
