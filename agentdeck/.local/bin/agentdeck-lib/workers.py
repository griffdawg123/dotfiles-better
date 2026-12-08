"""Worker management for agentdeckd: each worker is a `claude` in a tmux session, in its own git worktree."""
import os, re, shutil, subprocess, threading, time

ROOT = os.path.expanduser("~/.local/share/agentdeck")
WORKTREES = os.path.join(ROOT, "worktrees")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
workers = {}   # name -> record


def run(*cmd, cwd=None, check=True):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=30)
    if check and r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip() or f"{cmd[0]} failed")
    return r.stdout


def session(name):
    return f"ad-{name}"


def alive(name):
    return subprocess.run(["tmux", "has-session", "-t", f"={session(name)}"], capture_output=True).returncode == 0


def _watch_trust(name):
    """Flag a worker stuck on Claude's folder-trust dialog. We never accept it for the user."""
    for _ in range(300):
        time.sleep(2)
        w = workers.get(name)
        if not w or not alive(name):
            return
        pane = run("tmux", "capture-pane", "-p", "-t", session(name), check=False)
        stuck = "trust this folder" in pane or "Is this a project you created or one you trust" in pane
        w["blocked"] = "folder trust dialog: attach with tmux and choose, or trust the repo once" if stuck else ""
        if not stuck and time.time() - w["created"] > 20:
            return


def default_base(repo):
    """Branch workers from the remote default branch (after a fetch) when there is one, else HEAD."""
    if run("git", "-C", repo, "remote", check=False).strip():
        run("git", "-C", repo, "fetch", "--quiet", "origin", check=False)
        ref = run("git", "-C", repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False).strip()
        if ref:
            return ref
        for cand in ("origin/main", "origin/master"):
            if run("git", "-C", repo, "rev-parse", "--verify", "--quiet", cand, check=False).strip():
                return cand
    return "HEAD"


def spawn(name, repo, task, model=None, permission_mode="default", base=None):
    if not NAME_RE.match(name or ""):
        raise ValueError("name must be lowercase letters, digits, hyphens (max 31)")
    if name in workers and alive(name):
        raise ValueError(f"worker {name} already running")
    repo = os.path.realpath(os.path.expanduser(repo))
    if not os.path.isdir(os.path.join(repo, ".git")) and not os.path.isfile(os.path.join(repo, ".git")):
        raise ValueError(f"{repo} is not a git repository")
    if permission_mode not in ("default", "acceptEdits", "plan"):
        raise ValueError("permission_mode must be default, acceptEdits or plan")
    os.makedirs(WORKTREES, exist_ok=True)
    cwd = os.path.join(WORKTREES, name)
    branch = f"agentdeck/{name}"
    if os.path.exists(cwd):
        raise ValueError(f"worktree {cwd} already exists (previous worker?)")
    base = base or default_base(repo)
    run("git", "-C", repo, "worktree", "add", "-b", branch, cwd, base)
    cmd = ["claude", "--permission-mode", permission_mode]
    if model:
        cmd += ["--model", model]
    cmd.append(task)
    run("tmux", "new-session", "-d", "-s", session(name), "-c", cwd, "-x", "200", "-y", "50",
        "-e", f"AGENTDECK_WORKER={name}", "--", *cmd)
    workers[name] = {"name": name, "repo": repo, "cwd": cwd, "branch": branch, "task": task[:300],
                     "base": base, "model": model or "default", "permission_mode": permission_mode, "created": time.time()}
    threading.Thread(target=_watch_trust, args=(name,), daemon=True).start()
    return {**workers[name], "attach": f"tmux attach -t {session(name)}"}


def listing():
    out = []
    for w in workers.values():
        out.append({**w, "alive": alive(w["name"]), "attach": f"tmux attach -t {session(w['name'])}"})
    return out


def _need(name):
    if name not in workers:
        raise ValueError(f"unknown worker {name}")
    if not alive(name):
        raise ValueError(f"worker {name} is not running")


def output(name, lines=60):
    _need(name)
    lines = max(5, min(int(lines), 400))
    return run("tmux", "capture-pane", "-p", "-t", session(name), "-S", f"-{lines}").rstrip()


def message(name, text):
    _need(name)
    run("tmux", "send-keys", "-t", session(name), "-l", text)
    time.sleep(0.3)
    run("tmux", "send-keys", "-t", session(name), "Enter")
    return "sent"


def stop(name):
    if name not in workers:
        raise ValueError(f"unknown worker {name}")
    if alive(name):
        run("tmux", "kill-session", "-t", f"={session(name)}")
    return f"stopped; worktree kept at {workers[name]['cwd']} on branch {workers[name]['branch']}"
