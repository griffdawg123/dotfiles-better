#!/usr/bin/env python3
"""agentdeckd: tracks Claude Code agent sessions and brokers permission requests.

Hooks POST to /hook/<Event>. PermissionRequest blocks until a human decides
(via /decide) or the timeout hits; if no deck/CLI is attending, it returns at
once with an empty body so Claude falls back to its normal prompt.
"""
import collections, glob, hmac, json, os, re, secrets, subprocess, sys, threading, time, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import workers as W

HOST = os.environ.get("AGENTDECK_HOST", "127.0.0.1")
PORT = int(os.environ.get("AGENTDECK_PORT", "9210"))
PERM_TIMEOUT = float(os.environ.get("AGENTDECK_PERM_TIMEOUT", "110"))
ATTEND_WINDOW = 15.0   # a client polling /state?attend=1 within this counts as attending
STALE_AFTER = 6 * 3600
POLICY_PATH = os.path.expanduser("~/.config/agentdeck/policy.json")
# never block on these: they are questions, not approvals
PASSTHROUGH_TOOLS = {"AskUserQuestion", "ExitPlanMode"}

CONFIG_PATH = os.environ.get("AGENTDECK_CONFIG") or os.path.expanduser("~/.config/agentdeck/config.json")


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


CFG = load_config()   # ntfy_url, public_url, listen_extra, notify_delay
HERE = os.path.dirname(os.path.realpath(__file__))

SCRUM_SESSION = CFG.get("scrum_session", "ad-scrum")
SCRUM_TIMEOUT = float(os.environ.get("AGENTDECK_SCRUM_TIMEOUT", CFG.get("scrum_timeout", 25)))
decisions = collections.deque(maxlen=50)
last_scrum_ping = 0.0

# Requests matching these never go to the scrum master: the human always decides.
NEVER_BASH = [
    r"\brm\s+-\S*[rf]", r"\bsudo\b", r"\bdoas\b", r"\bgit\s+push\b", r"\bgit\s+reset\s+--hard", r"\bgit\s+clean\b",
    r"\bgit\s+checkout\s+--", r"\bgit\s+branch\s+-D\b", r"\bgit\s+remote\b", r"\bgit\s+config\b",
    r"\|\s*(ba|z)?sh\b", r"\b(ssh|scp|sftp|rsync|nc|ncat|socat|telnet)\b", r"\b(curl|wget)\b",
    r"\bdd\b", r"\bmkfs", r"\bchmod\s+-R", r"\bchown\b", r"\bsystemctl\b", r"\bpacman\b", r"\byay\b",
    r"\b(npm|pnpm|yarn)\s+\S*\s*-g\b", r"\bpip3?\s+install\b.*--break-system", r"\bdocker\b", r"\bkill(all)?\b",
    r">\s*/(etc|dev|usr|boot|var)\b", r"\beval\b", r"\bbase64\b.*-d",
]
SAFE_REDIRECT = re.compile(r"\d*>>?\s*/dev/(null|stderr|stdout)\b|\d*>&\d")
NEVER_PATH = [r"/\.ssh\b", r"/\.aws\b", r"/\.gnupg\b", r"/\.config/(gh|git)\b", r"\.env(\.|$)", r"credential", r"id_(rsa|ed25519)",
              r"secret", r"\.netrc", r"\.claude/settings"]

lock = threading.Lock()
agents = {}      # session_id -> dict
pending = {}     # request_id -> dict (with threading.Event)
last_attend = 0.0


def now():
    return time.time()


def load_policy():
    try:
        with open(POLICY_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def get_agent(sid, payload=None):
    a = agents.get(sid)
    if a is None:
        cwd = (payload or {}).get("cwd", "")
        a = agents[sid] = {
            "id": sid, "cwd": cwd, "project": os.path.basename(cwd.rstrip("/")) or "?",
            "state": "idle", "since": now(), "updated": now(), "detail": "",
            "tmux": os.environ.get("TMUX_PANE_MAP", ""),
        }
    return a


def set_state(a, state, detail=""):
    if a["state"] != state:
        a["since"] = now()
    a["state"], a["detail"], a["updated"] = state, detail, now()


def handle_event(event, p):
    sid = p.get("session_id")
    print(f"event {event} sid={str(sid)[:8]} mode={p.get('permission_mode')} tool={p.get('tool_name','')}", flush=True)
    if not sid:
        return {}
    with lock:
        a = get_agent(sid, p)
        if p.get("_pid"):
            a["pid"] = p["_pid"]
        if p.get("_worker"):
            a["worker"] = p["_worker"]
        if p.get("cwd"):
            a["cwd"] = p["cwd"]
            a["project"] = a.get("worker") or os.path.basename(p["cwd"].rstrip("/")) or "?"
        if event == "SessionStart":
            set_state(a, "idle", "started")
        elif event == "UserPromptSubmit":
            set_state(a, "working", (p.get("prompt") or "")[:80])
        elif event == "Notification":
            nt = p.get("notification_type", "")
            if nt == "idle_prompt":
                set_state(a, "idle", "idle")
            else:
                set_state(a, "waiting", p.get("message", "needs input")[:120])
                if a.get("worker") and nt != "permission_prompt":
                    ntfy(f"{a['project']} needs you", p.get("message", "needs input"), priority="high", tags="speech_balloon")
        elif event == "Stop":
            was_working = a.get("state") != "idle"
            set_state(a, "idle", "finished")
            if a.get("worker") and a["worker"] != "scrum" and was_working and scrum_alive():
                name = re.sub(r"[^A-Za-z0-9_-]", "", a["worker"])[:40]
                threading.Thread(target=ping_scrum, args=(f"[agentdeck] Worker {name} has stopped and is idle. Call read_output for it, then report to the user: status, what changed, branch, anything blocked.",), daemon=True).start()
            if a.get("worker") and a["worker"] != "scrum" and CFG.get("notify_done", True):
                ntfy(f"{a['project']} finished", a.get("detail") or "worker is idle", tags="white_check_mark")
        elif event == "SessionEnd":
            agents.pop(sid, None)
            for rid in [r for r, v in pending.items() if v["session_id"] == sid]:
                pending[rid]["decision"] = None
                pending[rid]["cancelled"] = True
                pending[rid]["event"].set()
        elif event == "PermissionRequest":
            return permission_request(a, p)
    return {}


def ntfy(title, body, actions=None, priority="default", tags=""):
    url = CFG.get("ntfy_url")
    if not url:
        return
    def go():
        try:
            h = {"Title": title.encode("ascii", "replace").decode(), "Priority": priority}
            if tags:
                h["Tags"] = tags
            if actions:
                h["Actions"] = actions
            urllib.request.urlopen(urllib.request.Request(url, body.encode(), h), timeout=8).read()
        except Exception as e:
            print(f"ntfy failed: {e}", flush=True)
    threading.Thread(target=go, daemon=True).start()


def notify_permission(req):
    if req["id"] not in pending:   # already resolved
        return
    base = CFG.get("public_url", "")
    u = lambda act: f"{base}/p/{req['id']}/{req['token']}/{act}"
    ntfy(f"{req['project']}: approve {req['tool']}?", req["summary"],
         actions=f"http, Allow, {u('allow')}, clear=true; http, Deny, {u('deny')}, clear=true",
         priority="high", tags="warning")


def delegable(p, cwd):
    """Deterministic floor: (ok, reason). Anything not ok must be decided by the human."""
    pol = load_policy().get("never_delegate", {})
    tool = p.get("tool_name", "")
    ti = p.get("tool_input") or {}
    if tool == "Bash":
        cmd = ti.get("command", "")
        cmd = SAFE_REDIRECT.sub(" ", cmd)  # `2>/dev/null`, `>&2` etc. are harmless
        for pat in NEVER_BASH + pol.get("bash_patterns", []):
            if re.search(pat, cmd):
                return False, f"command matches protected pattern {pat}"
        for pat in NEVER_PATH + pol.get("path_patterns", []):
            if re.search(pat, cmd, re.I):
                return False, f"command touches a sensitive path ({pat})"
    for key in ("file_path", "path", "notebook_path"):
        if ti.get(key):
            path = os.path.realpath(os.path.join(cwd or "/", os.path.expanduser(ti[key])))
            if not cwd or not (path == cwd or path.startswith(os.path.realpath(cwd) + os.sep)):
                return False, f"path {path} is outside the worker's worktree"
            for pat in NEVER_PATH + pol.get("path_patterns", []):
                if re.search(pat, path, re.I):
                    return False, f"path touches a sensitive location ({pat})"
    return True, ""


def scrum_alive():
    return subprocess.run(["tmux", "has-session", "-t", f"={SCRUM_SESSION}"], capture_output=True).returncode == 0


def ping_scrum(msg=None):
    """Fixed text only: nothing worker-controlled is ever typed into the scrum master's terminal."""
    global last_scrum_ping
    if msg is None:
        if now() - last_scrum_ping < 3:
            return
        last_scrum_ping = now()
        msg = "[agentdeck] Permission request(s) await your review. Call get_pending_requests, then approve_request, deny_request or escalate_request for each."
    subprocess.run(["tmux", "send-keys", "-t", SCRUM_SESSION, "-l", msg], capture_output=True)
    time.sleep(0.3)
    subprocess.run(["tmux", "send-keys", "-t", SCRUM_SESSION, "Enter"], capture_output=True)


def record(req_or_p, decision, by, reason=""):
    r = req_or_p
    decisions.appendleft({"time": now(), "worker": r.get("project") or r.get("worker", ""), "tool": r.get("tool", ""),
                          "summary": r.get("summary", "")[:120], "decision": decision, "by": by, "reason": reason[:200]})
    print(f"decision {decision} by={by} {r.get('project','')}: {r.get('tool','')} {r.get('summary','')[:80]} {reason[:80]}", flush=True)


def policy_allows(p):
    pol = load_policy()
    tool = p.get("tool_name", "")
    if tool in pol.get("allow_tools", []):
        return True
    if tool == "Bash":
        cmd = (p.get("tool_input") or {}).get("command", "")
        if re.search(r"[;&|`$()<>\n]", cmd):  # a prefix must never vouch for a chained/substituted command
            return False
        return any(cmd == c or cmd.startswith(c + " ") for c in pol.get("allow_bash_prefixes", []))
    return False


def permission_request(a, p):
    """Called with lock held; releases it while waiting."""
    tool = p.get("tool_name", "")
    if tool in PASSTHROUGH_TOOLS:
        set_state(a, "waiting", f"{tool}")
        return {}
    if policy_allows(p):
        record({"project": a.get("project", ""), "tool": tool, "summary": json.dumps(p.get("tool_input") or {})[:120]}, "allow", "policy")
        return decision_body("allow")
    attended = now() - last_attend <= ATTEND_WINDOW
    phone = bool(CFG.get("ntfy_url") and CFG.get("public_url") and a.get("worker"))
    ti = p.get("tool_input") or {}
    summary = ti.get("command") or ti.get("file_path") or ti.get("pattern") or ti.get("url") or json.dumps(ti)[:120]
    ok, why = delegable(p, a.get("cwd", ""))
    review = bool(a.get("worker")) and a["worker"] != "scrum" and ok and scrum_alive()
    if not attended and not phone and not review:
        set_state(a, "waiting", f"{tool} (no deck)")
        return {}
    rid = uuid.uuid4().hex[:8]
    req = {"id": rid, "session_id": a["id"], "project": a["project"], "tool": tool,
           "summary": str(summary)[:600], "input": json.dumps(ti)[:1500], "created": now(),
           "event": threading.Event(), "decision": None, "by": "", "reason": "", "token": secrets.token_urlsafe(16),
           "stage": "scrum" if review else "human", "delegable": ok, "why_human": why,
           "worker_cwd": a.get("cwd", ""), "cancelled": False, "escalate": False}
    pending[rid] = req
    set_state(a, "waiting", f"{tool}: {str(summary)[:80]}")

    def to_human():
        if CFG.get("ntfy_url") and CFG.get("public_url"):
            delay = CFG.get("notify_delay", 20) if (now() - last_attend <= ATTEND_WINDOW) else 0
            threading.Timer(delay, lambda: notify_permission(req)).start()

    lock.release()
    try:
        if review:
            ping_scrum()
            req["event"].wait(SCRUM_TIMEOUT)
            if req["decision"] is None and not req["cancelled"]:
                reason = req["reason"] or ("scrum master escalated" if req["escalate"] else "scrum master did not answer in time")
                req.update(stage="human", why_human=reason)
                req["event"].clear()
                if (now() - last_attend <= ATTEND_WINDOW) or phone:
                    to_human()
                    req["event"].wait(max(5, PERM_TIMEOUT - SCRUM_TIMEOUT))
        else:
            to_human()
            req["event"].wait(PERM_TIMEOUT)
    finally:
        lock.acquire()
    pending.pop(rid, None)
    dec = req["decision"]
    if dec in ("allow", "deny"):
        record(req, dec, req["by"] or "human", req["reason"])
        set_state(a, "working" if dec == "allow" else "idle", "")
        return decision_body(dec)
    if not req["cancelled"]:
        record(req, "fallback", "timeout", "no decision; Claude's own prompt takes over")
    return {}   # timeout/cancel: fall back to Claude's own prompt


def hypr(*args):
    env = dict(os.environ)
    if "HYPRLAND_INSTANCE_SIGNATURE" not in env:
        socks = sorted(glob.glob(f"/run/user/{os.getuid()}/hypr/*/"), key=os.path.getmtime)
        if socks:
            env["HYPRLAND_INSTANCE_SIGNATURE"] = os.path.basename(socks[-1].rstrip("/"))
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return subprocess.run(["hyprctl", *args], env=env, capture_output=True, text=True, timeout=3).stdout


def ancestors(pid):
    out = []
    while pid and pid > 1 and len(out) < 40:
        out.append(pid)
        try:
            with open(f"/proc/{pid}/stat") as f:
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except Exception:
            break
    return out


def tmux_clients():
    r = subprocess.run(["tmux", "list-clients", "-F", "#{client_tty}\t#{client_pid}\t#{client_activity}\t#{session_name}"],
                       capture_output=True, text=True)
    rows = []
    for line in r.stdout.splitlines():
        try:
            tty, pid, act, sess = line.split("\t")
            rows.append({"tty": tty, "pid": int(pid), "activity": int(act), "session": sess})
        except ValueError:
            pass
    return rows


def pick_client(target, clients):
    """Prefer a client already on the target session, then one on any agent session, then the most recent."""
    pool = [c for c in clients if c["session"] == target] or \
           [c for c in clients if c["session"].startswith("ad-")] or clients
    return max(pool, key=lambda c: c["activity"]) if pool else None


def window_for_pid(pid, hypr_clients):
    by_pid = {c["pid"]: c for c in hypr_clients}
    return next((by_pid[p] for p in ancestors(pid) if p in by_pid), None)


def focus_window(win):
    hypr("eval", f'hl.dispatch(hl.dsp.focus({{ window = "address:{win["address"]}" }}))')


def open_terminal(name):
    """Show worker `name`'s tmux session in an existing tmux terminal if there is one, else open a new terminal."""
    title = f"ad-{name}"
    if subprocess.run(["tmux", "has-session", "-t", f"={title}"], capture_output=True).returncode:
        return f"session {title} is not running"
    c = pick_client(title, tmux_clients())
    if c:
        if c["session"] != title:
            subprocess.run(["tmux", "switch-client", "-c", c["tty"], "-t", f"={title}"], capture_output=True)
        win = window_for_pid(c["pid"], json.loads(hypr("clients", "-j") or "[]"))
        if win:
            focus_window(win)
            return f"showing {title} in existing terminal"
        return f"switched tmux client to {title} (terminal window not found)"
    cmd = f"alacritty --title {title} -e tmux attach -t ={title}"
    hypr("eval", f"hl.dispatch(hl.dsp.exec_cmd([==[{cmd}]==]))")
    return f"opened {title}"


def open_scrum():
    if subprocess.run(["tmux", "has-session", "-t", "=ad-scrum"], capture_output=True).returncode:
        subprocess.run([os.path.join(HERE, "agentdeck-scrum"), "--detach"], capture_output=True, timeout=15)
    return open_terminal("scrum")


def focus(sid):
    """Focus the Hyprland window hosting this agent's session."""
    if sid and sid.startswith("worker:"):
        return open_terminal(sid[7:])
    with lock:
        a = agents.get(sid)
        pid = a and a.get("pid")
        cwd = a and a.get("cwd")
        worker = a and a.get("worker")
    if not a:
        return "unknown agent"
    if worker:
        return open_terminal(worker)
    clients = json.loads(hypr("clients", "-j") or "[]")
    by_pid = {c["pid"]: c for c in clients}
    win = next((by_pid[p] for p in ancestors(pid) if p in by_pid), None) if pid else None
    if not win:   # tmux/daemonised: fall back to a window whose title mentions the project
        proj = os.path.basename((cwd or "").rstrip("/"))
        win = next((c for c in clients if proj and proj in c.get("title", "")), None)
    if not win:
        return "no window found"
    hypr("eval", f'hl.dispatch(hl.dsp.focus({{ window = "address:{win["address"]}" }}))')
    return f"focused {win['class']}"


def decision_body(behavior):
    dec = {"behavior": behavior}
    if behavior == "deny":
        dec["message"] = "Denied from agentdeck"
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": dec}}


_scrum_cache = (0.0, False)


def scrum_alive_cached():
    global _scrum_cache
    if now() - _scrum_cache[0] > 5:
        _scrum_cache = (now(), scrum_alive())
    return _scrum_cache[1]


def review(b):
    """Scrum master's verdict on a delegated request (loopback only)."""
    rid, action, reason = b.get("id"), b.get("action"), str(b.get("reason", ""))[:300]
    with lock:
        req = pending.get(rid)
        if not req:
            return {"error": "no such pending request (already answered?)"}
        if req["stage"] != "scrum":
            return {"error": "this request is with the human now"}
        if not req["delegable"]:
            return {"error": "must be decided by the human: " + req["why_human"]}
        if action == "escalate":
            req["escalate"], req["reason"] = True, reason
            req["event"].set()
            return {"ok": "escalated to human"}
        if action in ("approve", "deny"):
            req["decision"], req["by"], req["reason"] = ("allow" if action == "approve" else "deny"), "scrum", reason
            req["event"].set()
            return {"ok": action}
    return {"error": "action must be approve, deny or escalate"}


def snapshot():
    with lock:
        t = now()
        for sid in [s for s, a in agents.items() if t - a["updated"] > STALE_AFTER and a["state"] != "working"]:
            agents.pop(sid)
        out = []
        for a in agents.values():
            d = dict(a)
            d["age"] = int(t - a["since"])
            out.append(d)
        for w in W.workers.values():   # workers stuck before any session started (e.g. trust dialog)
            if w.get("blocked") and not any(x.get("worker") == w["name"] for x in out):
                out.append({"id": "worker:" + w["name"], "project": w["name"], "state": "waiting", "detail": w["blocked"],
                            "since": w["created"], "updated": now(), "age": int(t - w["created"]), "worker": w["name"]})
        out.sort(key=lambda x: (x["state"] != "waiting", x["since"]))
        pend = sorted(({k: v for k, v in r.items() if k not in ("event", "token")} for r in pending.values()),
                      key=lambda r: r["created"])
        return {"agents": out, "pending": pend, "attended": now() - last_attend <= ATTEND_WINDOW,
                "decisions": list(decisions)[:15], "scrum": scrum_alive_cached()}


def decide(rid, decision, by="human", reason=""):
    with lock:
        req = pending.get(rid)
        if rid == "oldest" and pending:
            req = min(pending.values(), key=lambda r: r["created"])
        if not req:
            return False
        req["decision"], req["by"], req["reason"] = decision, by, reason
        req["event"].set()
        return True


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def body(self):
        n = int(self.headers.get("Content-Length", 0))
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    restricted = False

    def phone(self, path):
        parts = path.strip("/").split("/")
        if len(parts) != 4 or parts[0] != "p" or parts[3] not in ("allow", "deny"):
            return self.send(404, {"error": "not found"})
        _, rid, token, act = parts
        with lock:
            req = pending.get(rid)
            ok = bool(req) and hmac.compare_digest(req["token"], token)
        if not ok:
            return self.send(410, {"error": "expired or already answered"})
        decide(rid, act)
        self.send(200, {"ok": act})

    def do_GET(self):
        global last_attend
        if self.restricted:
            return self.phone(urlparse(self.path).path)
        u = urlparse(self.path)
        if u.path == "/state":
            if parse_qs(u.query).get("attend"):
                last_attend = now()
            s = snapshot()
            s["workers"] = W.listing()
            return self.send(200, s)
        self.send(404, {"error": "not found"})

    def workers_api(self, path, b):
        parts = path.strip("/").split("/")   # workers[/<name>/<action>]
        try:
            if len(parts) == 1:
                return self.send(200, {"worker": W.spawn(b.get("name"), b.get("repo"), b.get("task", ""), b.get("model"), b.get("permission_mode", "default"), b.get("base"))})
            name, act = parts[1], parts[2] if len(parts) > 2 else ""
            if act == "message":
                return self.send(200, {"result": W.message(name, b.get("text", ""))})
            if act == "output":
                return self.send(200, {"output": W.output(name, b.get("lines", 60))})
            if act == "stop":
                res = W.stop(name)
                with lock:
                    for sid in [s for s, a in agents.items() if a.get("worker") == name]:
                        agents.pop(sid)
                return self.send(200, {"result": res})
            return self.send(404, {"error": "unknown action"})
        except Exception as e:
            return self.send(400, {"error": str(e)})

    def do_POST(self):
        u = urlparse(self.path)
        if self.restricted:
            return self.phone(u.path)
        if u.path.startswith("/p/"):
            return self.phone(u.path)
        if u.path.startswith("/hook/"):
            return self.send(200, handle_event(u.path[6:], self.body()))
        if u.path.startswith("/workers"):
            return self.workers_api(u.path, self.body())
        if u.path == "/review":
            return self.send(200, review(self.body()))
        if u.path == "/scrum/open":
            try:
                return self.send(200, {"result": open_scrum()})
            except Exception as e:
                return self.send(200, {"result": f"error: {e}"})
        if u.path == "/focus":
            try:
                return self.send(200, {"result": focus(self.body().get("id"))})
            except Exception as e:
                return self.send(200, {"result": f"error: {e}"})
        if u.path == "/decide":
            b = self.body()
            return self.send(200, {"ok": decide(b.get("id", "oldest"), b.get("decision"))})
        self.send(404, {"error": "not found"})


class PhoneH(H):
    restricted = True


def phone_listener():
    """Tailnet-facing listener: only the token-protected /p/ approval endpoint is served."""
    for ip in CFG.get("listen_extra", []):
        def run(ip=ip):
            while True:
                try:
                    s = ThreadingHTTPServer((ip, PORT), PhoneH)
                    s.daemon_threads = True
                    print(f"phone endpoint on {ip}:{PORT}", flush=True)
                    s.serve_forever()
                except OSError:
                    time.sleep(10)   # tailscale not up yet
        threading.Thread(target=run, daemon=True).start()


if __name__ == "__main__":
    srv = ThreadingHTTPServer((HOST, PORT), H)
    srv.daemon_threads = True
    phone_listener()
    print(f"agentdeckd listening on {HOST}:{PORT}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
