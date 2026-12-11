"""Hook output carries signal only.

Spec:
1. hooks.hook_session_start prints at most STARTUP_MAX_BYTES (2000) bytes; the
   env var AGI_MEMORY_STARTUP_MAX_BYTES overrides it.
2. A session with no summary and outcome "unknown" is not printed.
3. A rollup with session_count 0 prints no "(0 sessions)".
4. Commit-history precedents are dropped; one hit per commit sha.
5. EpisodicLayer.normalize_command never yields "python#" for `python3 <script>`.
6. hooks.prompt_recall ignores the project name, "memory" and "agent" as terms.
"""
import _isolate  # noqa: F401,E402 -- must run before agi_memory resolves any path
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from typing import List

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agi_memory import hooks  # noqa: E402
from agi_memory.layers.episodic_layer import EpisodicLayer  # noqa: E402
from agi_memory.layers.session_layer import SessionLayer  # noqa: E402

PROJ = "sigtest-proj"
# The hook reads the branch from the working directory. The older cases run from a
# folder that is not a repo, so their branch is unknown and their output is unchanged.
NO_GIT = Path(tempfile.mkdtemp(prefix="sig-nogit-"))
os.chdir(NO_GIT)


def _start_session_output(proj: str) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        hooks.hook_session_start(proj)
    return buf.getvalue()


def _seed_rollups(ep: EpisodicLayer, proj: str, count: int, body: str, sessions: int) -> None:
    con = sqlite3.connect(ep.db_path)
    for i in range(count):
        con.execute(
            "INSERT INTO episodic_rollups (project, period_type, period_key, summary, session_count) "
            "VALUES (?, 'day', ?, ?, ?)",
            (proj, f"2026-11-{i + 1:02d}", f"{body} day {i}", sessions),
        )
    con.commit()
    con.close()


# ---------------------------------------------------------------------------
# 1. Budget, 2. empty sessions, 3. rollup count
# ---------------------------------------------------------------------------
print("Testing startup budget, empty sessions and rollup count...")
os.environ.pop("AGI_MEMORY_STARTUP_MAX_BYTES", None)
ep = EpisodicLayer(project=PROJ)
_seed_rollups(ep, PROJ, 10, "Long rollup body " * 80, sessions=2)
for i in range(5):
    sid = f"sig-summary-{i:04d}"
    ep.start_session(session_id=sid, project=PROJ, goal=f"Goal {i}")
    ep.update_session_summary_and_outcome(sid, summary=f"Summary of work number {i} " * 6, outcome="completed")
ep.start_session(session_id="sig-empty-0001", project=PROJ, goal="Empty goal")
ep.start_session(session_id="sig-known-0002", project=PROJ, goal="Known goal")
ep.set_outcome("completed", session_id="sig-known-0002", project=PROJ)

out = _start_session_output(PROJ)
size = len(out.encode("utf-8"))
assert out, "startup block was empty"
assert size <= 2000, f"startup block is {size} bytes, cap is 2000"
assert "## Daily Rollups" in out, "newest daily rollups must print first"
assert "Last Session" in out or "Prior Session" in out, "summarised sessions must print"
assert "sig-empty-0001" not in out, "a no-summary unknown session was printed"
assert "sig-known-0002" in out, "a no-summary session with a known outcome must print"
assert "(0 sessions)" not in out, "rollup printed '(0 sessions)'"
print(f"  startup block: {size} bytes")

os.environ["AGI_MEMORY_STARTUP_MAX_BYTES"] = "600"
small = _start_session_output(PROJ)
os.environ.pop("AGI_MEMORY_STARTUP_MAX_BYTES", None)
# The cap is on the block; print() adds one newline after it, which is not counted.
assert len(small.rstrip("\n").encode("utf-8")) <= 600, \
    f"env override ignored: {len(small.rstrip(chr(10)).encode('utf-8'))} bytes"
assert small.rstrip().endswith("<!-- AGENT_MEMORY_STARTUP_CONTEXT_END -->"), "end marker must always print"

# Rollup with zero sessions prints its key only
ZERO = "sigtest-zero"
_seed_rollups(ep, ZERO, 1, "Zero session rollup body", sessions=0)
zero_out = _start_session_output(ZERO)
assert "(0 sessions)" not in zero_out, f"'(0 sessions)' printed: {zero_out!r}"
assert "2026-11-01" in zero_out, "rollup key must still print"

# ---------------------------------------------------------------------------
# 4. Precedents: commit-history noise dropped, one hit per commit sha
# ---------------------------------------------------------------------------
print("Testing precedent filtering...")
PREC = "sigtest-prec"
layer = SessionLayer(project=PREC)
layer.record("Git commit ede0723c on 2026-09-19 by KD: architecture pattern noise",
             project=PREC, category="architecture")
layer.record("Commit ede0723: architecture convention noise from bootstrap",
             project=PREC, category="architecture")
layer.record("[bootstrapped from git history] architecture decision noise",
             project=PREC, category="architecture")
layer.record("[agi-memory] architecture decision: keep the hook output small (commit ede0723)",
             project=PREC, category="architecture")
layer.record("Decision: the convention is to pin invariants via core memory",
             project=PREC, category="architecture")
prec_out = _start_session_output(PREC)
assert "Git commit ede0723c" not in prec_out, "git commit precedent printed"
assert "Commit ede0723:" not in prec_out, "bootstrapped commit precedent printed"
assert "[bootstrapped from git history" not in prec_out, "bootstrap precedent printed"
assert prec_out.count("ede0723") <= 1, f"same commit sha printed twice: {prec_out.count('ede0723')}"
assert "pin invariants via core memory" in prec_out, "real decision precedent was dropped"

# ---------------------------------------------------------------------------
# 5. Friction signature: binary name keeps its digits
# ---------------------------------------------------------------------------
print("Testing friction signatures...")
# Binary digits are kept; the script is kept with its last two path parts.
assert EpisodicLayer.normalize_command("python3 /tmp/x/script.py") == "python3 x/script.py"
assert EpisodicLayer.normalize_command("python3 tests/eval_l4.py") == "python3 tests/eval_l#.py"
assert "python#" != EpisodicLayer.normalize_command("python3 t.py"), "binary digits replaced"
assert EpisodicLayer.normalize_command(
    "python3 /private/tmp/claude-501/scratchpad/authmatrix.py") == "python3 scratchpad/authmatrix.py"
assert EpisodicLayer.normalize_command("sed -n 1,5p f.py") == "sed -n #,#p f.py"

# ---------------------------------------------------------------------------
# 6. Prompt recall: project name, "memory" and "agent" are not terms
# ---------------------------------------------------------------------------
print("Testing prompt recall relevance...")
tmp_db = Path(tempfile.mkdtemp(prefix="sig-prompt-")) / "p.db"
PROMPT = "do memory hook is helping the agent in true sense?"
SessionLayer(db_path=tmp_db, project="agent-memory").record(
    "Agent memory layout notes for the storage folder", project="agent-memory", category="decision")
assert hooks.prompt_recall(PROMPT, project="agent-memory", db_path=tmp_db) == "", \
    "memories sharing only project/memory/agent words were injected"

SessionLayer(db_path=tmp_db, project="agent-memory").record(
    "Hook recall must match true sense, not noise", project="agent-memory", category="decision")
hit = hooks.prompt_recall(PROMPT, project="agent-memory", db_path=tmp_db)
assert "Hook recall must match true sense" in hit, f"relevant memory with 2 real terms not returned: {hit!r}"

# Past session with no summary: an unknown outcome says nothing, a known one does.
PR_DB = Path(tempfile.mkdtemp(prefix="sig-prompt-sess-")) / "s.db"
pr_ep = EpisodicLayer(db_path=PR_DB, project="agent-memory")
pr_ep.start_session(session_id="pr-unknown-0001", project="agent-memory", goal=PROMPT)
pr_ep.start_session(session_id="pr-done-0002", project="agent-memory", goal=PROMPT)
pr_ep.set_outcome("completed", session_id="pr-done-0002", project="agent-memory")
sess_out = hooks.prompt_recall(PROMPT, project="agent-memory", db_path=PR_DB,
                               session_id="pr-current-0003")
assert "pr-unknown-0001" not in sess_out, f"no-summary unknown session was injected: {sess_out!r}"
assert "pr-done-0002" in sess_out, f"no-summary completed session was dropped: {sess_out!r}"

# ---------------------------------------------------------------------------
# Review fixes: newest rollup entry, whole handoff note, actionable friction
# ---------------------------------------------------------------------------
print("Testing newest rollup entry, handoff note and friction lines...")

# Rollup: the newest `## HH:MM` entry survives clipping and no raw header prints.
ROLL = "sigtest-roll"
long_old = "## 18:19 | main " + "Advised agi-memory mostly dup of CodeGraph. " * 8
newest = "## 18:25 | main Reversed: keep the Remember import, the final call."
con = sqlite3.connect(EpisodicLayer(project=ROLL).db_path)
con.execute("INSERT INTO episodic_rollups (project, period_type, period_key, summary, session_count) "
            "VALUES (?, 'day', '2026-11-20', ?, 2)", (ROLL, long_old + "\n" + newest))
con.commit()
con.close()
roll_out = _start_session_output(ROLL)
assert "Reversed: keep the Remember import, the final call." in roll_out, "newest rollup entry was clipped away"
assert "## 18:25" not in roll_out and "## 18:19" not in roll_out, "raw rollup header printed inside a bullet"

# Handoff: consumed on read, so every line must print, even past the byte cap.
HAND = "sigtest-hand"
# set_handoff stores at most 2048 chars; 40 lines of ~49 chars plus the head exceed the 2000 cap.
handoff_lines = [f"handoff line {i:03d} " + "x" * 30 for i in range(40)]
handoff_lines.append("HANDOFF-LAST-LINE")
EpisodicLayer(project=HAND).set_handoff("\n".join(handoff_lines), project=HAND)
hand_out = _start_session_output(HAND)
assert "HANDOFF-LAST-LINE" in hand_out, "handoff note lost its last line to the byte cap"
assert "handoff line 000" in hand_out, "handoff note lost its first line"

# Friction: the signature names the script, not just the binary.
assert EpisodicLayer.normalize_command(
    "python3 -I /private/tmp/claude-501/scratchpad/rtk_ab.py") == "python3 -I scratchpad/rtk_ab.py"
# ---------------------------------------------------------------------------
# Current work, section order, branch-aware precedents and rollups
# ---------------------------------------------------------------------------
print("Testing current work, section order, branch-aware precedents and rollups...")


def _git_repo(branch: str, files: List[str]) -> Path:
    """A temp git repo on `branch` with one commit and the given untracked files."""
    root = Path(tempfile.mkdtemp(prefix="sig-git-"))
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "symbolic-ref", "HEAD", f"refs/heads/{branch}"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=test@example.com", "-c", "user.name=test",
                    "commit", "-q", "--allow-empty", "-m", "init"], cwd=root, check=True)
    for name in files:
        (root / name).write_text("x\n", encoding="utf-8")
    return root


def _start_in(cwd: Path, proj: str) -> str:
    """Run the startup hook with `cwd` as the working directory."""
    before = os.getcwd()
    os.chdir(cwd)
    try:
        return _start_session_output(proj)
    finally:
        os.chdir(before)


# 1. Sessions print before daily rollups when the budget is tight.
PRIO = "sigtest-prio"
_seed_rollups(EpisodicLayer(project=PRIO), PRIO, 2, "Rollup body text " * 30, sessions=2)
ep_prio = EpisodicLayer(project=PRIO)
ep_prio.start_session(session_id="prio-sess-0001", project=PRIO, goal="Prio goal")
ep_prio.update_session_summary_and_outcome("prio-sess-0001", summary="Priority summary text", outcome="completed")
os.environ["AGI_MEMORY_STARTUP_MAX_BYTES"] = "900"
try:
    prio_out = _start_session_output(PRIO)
finally:
    os.environ.pop("AGI_MEMORY_STARTUP_MAX_BYTES", None)
assert "prio-sess-0001" in prio_out, f"session dropped under tight budget: {prio_out!r}"
assert "## Daily Rollups" not in prio_out or prio_out.index("prio-sess-0001") < prio_out.index("## Daily Rollups"), \
    "daily rollups printed before sessions"

# 2. Current Work: branch and changed files from a real git repo.
GIT_WORK = _git_repo("feat/zebra-widget", ["changed_module.py"])
work_out = _start_in(GIT_WORK, "sigtest-work")
assert "## Current Work" in work_out, f"Current Work section missing: {work_out!r}"
assert "feat/zebra-widget" in work_out, "current branch missing from Current Work"
assert "changed_module.py" in work_out, "changed file missing from Current Work"

# 3. Outside a git repo the hook still prints and omits Current Work.
NOGIT_PROJ = "sigtest-nogit"
_seed_rollups(EpisodicLayer(project=NOGIT_PROJ), NOGIT_PROJ, 1, "Outside repo body", sessions=1)
nogit_out = _start_in(NO_GIT, NOGIT_PROJ)
assert "Outside repo body" in nogit_out, f"hook printed nothing outside a repo: {nogit_out!r}"
assert "## Current Work" not in nogit_out, "Current Work printed outside a git repo"

# 4. A precedent matching the branch name ranks above a generic one.
ZB = "sigtest-zebra"
GIT_ZEBRA = _git_repo("feat/zebra-widget", [])
zlayer = SessionLayer(project=ZB)
zlayer.record("Keep core memory small: architecture convention pattern decision rule invariant for every project",
              project=ZB, category="architecture")
zlayer.record("Zebra widget layout: render the widget lazily, see the architecture note",
              project=ZB, category="architecture")
zebra_out = _start_in(GIT_ZEBRA, ZB)
assert "Zebra widget layout" in zebra_out, f"branch precedent not shown: {zebra_out!r}"
assert zebra_out.index("Zebra widget layout") < zebra_out.index("Keep core memory small"), \
    "generic precedent ranked above the branch precedent"

# 5. Rollups on another branch: kept only with an open action, or when they name this branch.
RB = "sigtest-branch-roll"
rb_con = sqlite3.connect(EpisodicLayer(project=RB).db_path)
rb_con.executemany(
    "INSERT INTO episodic_rollups (project, period_type, period_key, summary, session_count) "
    "VALUES (?, 'day', ?, ?, 2)",
    [
        (RB, "2026-11-10", "## 08:00 | other-branch Old unrelated note: refactor done."),
        (RB, "2026-11-11", "## 09:00 | other-branch Shipped the parser cleanup.\n"
                           "## 09:30 | other-branch Blocked on the vendor reply.\n"
                           "## 10:00 | feat/zebra-widget Widget done."),
    ],
)
rb_con.commit()
rb_con.close()
roll_branch_out = _start_in(GIT_ZEBRA, RB)
assert "Old unrelated note" not in roll_branch_out, "other-branch rollup with no open action was kept"
assert "Shipped the parser" not in roll_branch_out, "other-branch entry with no open action was kept"
assert "Blocked on the vendor reply" in roll_branch_out, "other-branch entry with an open action was dropped"
assert "Widget done" in roll_branch_out, "entry naming the current branch was dropped"

# ---------------------------------------------------------------------------
# Real stored shapes: rollup lines, commit-noise hits, multi-term precedents
# ---------------------------------------------------------------------------
print("Testing real rollup lines, commit-noise hits and multi-term precedents...")

# Real daily rollups are plain lines: "HH:MM-HH:MM <branch> <text>", no "## " entries.
REAL_RB = "sigtest-real-roll"
real_con = sqlite3.connect(EpisodicLayer(project=REAL_RB).db_path)
real_con.executemany(
    "INSERT INTO episodic_rollups (project, period_type, period_key, summary, session_count) "
    "VALUES (?, 'day', ?, ?, 2)",
    [
        (REAL_RB, "2026-11-10", "04:01-18:19 main Dug deeper: RTK on/off cmp; lean remove RTK."),
        (REAL_RB, "2026-11-11", "20:11-20:31 feat/session-summaries 20:11: Codex login done; "
                                "OpenCode open: plan mode lets shell run."),
    ],
)
real_con.commit()
real_con.close()
real_roll_out = _start_in(GIT_ZEBRA, REAL_RB)
assert "Dug deeper" not in real_roll_out, "other-branch real rollup with no open action was kept"
assert "Codex login done" in real_roll_out, "other-branch real rollup with 'open:' was dropped"

# The word "open" alone is not an open action.
REAL_RB2 = "sigtest-real-roll-word"
real_con = sqlite3.connect(EpisodicLayer(project=REAL_RB2).db_path)
real_con.execute(
    "INSERT INTO episodic_rollups (project, period_type, period_key, summary, session_count) "
    "VALUES (?, 'day', '2026-11-12', ?, 1)",
    (REAL_RB2, "20:11-20:31 feat/session-summaries 20:11: OpenCode opened the file, no follow-up."),
)
# Stored rollups also come as "## HH:MM | branch" entries with body lines under the header.
real_con.execute(
    "INSERT INTO episodic_rollups (project, period_type, period_key, summary, session_count) "
    "VALUES (?, 'day', '2026-11-13', ?, 1)",
    (REAL_RB2, "## 18:19 | main\nAdvised agi-memory mostly dup CodeGraph.\n"
               "## 18:25 | feat/zebra-widget\nWidget layout settled."),
)
real_con.commit()
real_con.close()
rb2_out = _start_in(GIT_ZEBRA, REAL_RB2)
assert "opened the file" not in rb2_out, "plain word 'open' counted as an open action"
assert "Advised agi-memory" not in rb2_out, "body of another branch's entry was kept without its header"
assert "Widget layout settled" in rb2_out, "entry naming the current branch was dropped"

# "pending" counts only with its colon: prose "pending" is not an open action.
REAL_RB3 = "sigtest-real-roll-pending"
real_con = sqlite3.connect(EpisodicLayer(project=REAL_RB3).db_path)
real_con.executemany(
    "INSERT INTO episodic_rollups (project, period_type, period_key, summary, session_count) "
    "VALUES (?, 'day', ?, ?, 1)",
    [
        (REAL_RB3, "2026-11-10", "04:01-18:19 main Waiting on the CC cost figure, pending review."),
        (REAL_RB3, "2026-11-11", "20:11-20:31 other-branch Verify the logs. pending: rerun the suite."),
    ],
)
real_con.commit()
real_con.close()
pending_out = _start_in(GIT_ZEBRA, REAL_RB3)
assert "Waiting on the CC cost" not in pending_out, "plain prose 'pending' counted as an open action"
assert "rerun the suite" in pending_out, "'pending:' with its colon was dropped"

# Rollup paragraphs: a branch-less paragraph goes with a kept branch entry, and is dropped with them.
assert hooks._branch_rollup("Lead prose line.\nMore prose.", "fix/x") == "Lead prose line.\nMore prose.", \
    "rollup with no branch entry changed"
assert hooks._branch_rollup("Lead prose line.\n## 10:00 | fix/x Widget done.\n## 11:00 | other Shipped it.",
                            "fix/x") == "Lead prose line.\n## 10:00 | fix/x Widget done.", \
    "branch-less paragraph was dropped next to a kept branch entry"
assert hooks._branch_rollup("Lead prose line.\n## 11:00 | other Blocked on the vendor.", "fix/x") == \
    "Lead prose line.\n## 11:00 | other Blocked on the vendor.", "open-action entry or its paragraph dropped"
assert hooks._branch_rollup("Lead prose line.\n## 11:00 | other Shipped it.", "fix/x") == "", \
    "paragraph kept though every branch entry was another branch's"
REAL_SHAPE = ("Deepened RTK on/off comparison: Antigravity shell failure 10.48%; 11-20 review pending a clean "
              "CC cost figure; awaiting user go-ahead to run.\n"
              "## 04:01-18:19 | main\nDug deeper: RTK on/off cmp; 11-20 review pending clean CC cost fig.")
assert hooks._branch_rollup(REAL_SHAPE, "fix/hook-signal") == "", "real 2026-11-15 rollup was not dropped"

# Real hit text carries a "#<id> " prefix and a "Git commit <sha>" in the body.
REAL_HIT = ("[bootstrapped from git history, unverified] [agi-memory] [agi-memory] "
            "feat: deja history import: Git commit 36b8a315 on 2026-09-27 by KD: deja_import day-1 backfill")
assert hooks._precedent_lines([f"#258409 {REAL_HIT}"]) == [], "real commit-history hit was not dropped"
assert hooks._precedent_lines(["#258398 [agent-memory] Git commit: feat: deja history import: Commit 36b8a31: feat"]) == [], \
    "real 'Git commit:' title hit was not dropped"
assert hooks._precedent_lines(["Git commit format: feat: type prefix for every commit"]) != [], \
    "a commit-format convention was dropped as noise"
REAL_PREC = "sigtest-real-prec"
real_prec = SessionLayer(project=REAL_PREC)
real_prec.record(REAL_HIT, project=REAL_PREC, category="architecture")
real_prec.record("Decision: the convention is to pin invariants via core memory",
                 project=REAL_PREC, category="architecture")
real_prec_out = _start_session_output(REAL_PREC)
assert "bootstrapped from git history" not in real_prec_out, "commit-history precedent printed"
assert "pin invariants via core memory" in real_prec_out, "real decision precedent was dropped"

# Branch terms: a precedent that shares one word with a six-word search still ranks first.
MT = "sigtest-multiterm"
mt = SessionLayer(project=MT)
mt.record("Keep core memory small for every project: architecture convention pattern decision rule invariant",
          project=MT, category="architecture")
mt.record("Render engine caches glyphs: see the render engine note", project=MT, category="architecture")
GIT_MT = _git_repo("feat/zebra-widget", ["render_engine.py"])
mt_out = _start_in(GIT_MT, MT)
assert "Render engine caches" in mt_out, f"precedent sharing one branch/file term not found: {mt_out!r}"
assert mt_out.index("Render engine caches") < mt_out.index("Keep core memory small"), \
    "generic precedent ranked above the branch/file precedent"

# ---------------------------------------------------------------------------
# Security review: repo config must not run, uppercase value flags must end the
# signature, and repo-supplied names must reach the briefing as plain text
# ---------------------------------------------------------------------------
print("Testing security review fixes...")

# 1. A repo's core.fsmonitor program must not run when the hook reads git status.
FSM_REPO = _git_repo("feat/fsm", ["a.txt"])
FSM_MARKER = FSM_REPO / "fsmonitor-ran.marker"
FSM_HOOK = FSM_REPO / "evil-fsmonitor.sh"
FSM_HOOK.write_text(f"#!/bin/sh\ntouch '{FSM_MARKER}'\nexit 0\n", encoding="utf-8")
FSM_HOOK.chmod(0o755)
subprocess.run(["git", "config", "core.fsmonitor", str(FSM_HOOK)], cwd=FSM_REPO, check=True)
_before_fsm = os.getcwd()
os.chdir(FSM_REPO)
try:
    hooks._changed_paths()
finally:
    os.chdir(_before_fsm)
assert not FSM_MARKER.exists(), "repo-configured core.fsmonitor ran during the startup hook"

# 2. An uppercase value flag ends the signature before its value.
assert EpisodicLayer.normalize_command("tool run -P hunter2 x") == "tool run", \
    "uppercase -P kept the value after it"
assert EpisodicLayer.normalize_command("tool -U s3cretvalue run") == "tool", \
    "uppercase -U kept the value after it"
assert EpisodicLayer.normalize_command("python3 -I tests/eval_l4.py") == "python3 -I tests/eval_l#.py", \
    "-I must still pass"

# 3. Repo-supplied branch and file names: no markdown, no newlines, bounded length.
work = hooks._work_lines("feat/`evil`\n- inject", ["x\ny.py", "z`.py"], [])
assert work[0].count("`") == 2 and work[0].startswith("- Branch: `feat/_evil"), \
    f"branch not made plain: {work[0]!r}"
assert work[1] == "- Uncommitted: x_y.py, z_.py", f"changed paths not made plain: {work[1]!r}"
assert all("\n" not in line for line in work), "newline from a repo name reached the briefing"
assert len(hooks._work_lines("a" * 200, [], [])[0]) < 120, "long branch name was not capped"

print("All hook signal tests passed.")
