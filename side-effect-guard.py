#!/usr/bin/env python3
r"""side-effect-guard.py: one claim before every side effect a Claude Code session takes.

A PreToolUse / PostToolUse / PostToolUseFailure hook (Python 3.8+, stdlib only).

Before a guarded tool call runs, the hook takes a claim on a key made from the call itself
(the tool name plus its input; for Bash, only the command). The claim is a file created with
O_CREAT|O_EXCL, so of two sessions that try the same call at the same moment exactly one gets it.
The other session's call is denied, and Claude reads why.

  PreToolUse          take the claim, or deny: "the same call already ran / is running"
  PostToolUse         mark the claim done (an identical call stays denied for WINDOW seconds)
  PostToolUseFailure  drop the claim, so the call can be tried again; but when the call was
                      interrupted or timed out, keep it as "unknown": it may have gone through

A claim still marked "running" after PENDING seconds, or marked "unknown", is NOT retaken: the
session that held it may have died (or been cut off) after the email left and before the hook saw
the result. The hook denies and says which file to delete once a person has looked at the
destination (sent folder, PR, channel).

When a "done" claim is older than WINDOW, sessions race for a takeover marker created with O_EXCL;
only the winner removes the old claim and takes a new one, so expiry does not let two calls through.

Optional, across machines: with SIDE_EFFECT_GUARD_REMOTE=valorbrain and VALORBRAIN_API_KEY set,
the hook also takes a ValorBrain lease (POST /api/v1/leases/acquire, resource_kind "task",
ttl = WINDOW, at most 24 h). A 409 from another machine denies the call. If ValorBrain cannot be
reached the call is denied too (set SIDE_EFFECT_GUARD_FAIL_OPEN=1 to let it through).

Settings (environment):
  SIDE_EFFECT_TOOLS   regex on the tool name. Default: MCP tools whose name has send, post, reply,
                      publish, comment, create, merge, delete or push as a word (snake_case or
                      kebab-case), skipping names with get, list, search, read, fetch, find or view.
                      camelCase names (sendMessage) need your own regex.
  SIDE_EFFECT_BASH    regex on a Bash command, case-sensitive. Default: gh pr/issue
                      comment|create|merge|review, gh api with a write method or fields, and
                      curl/wget/http/xh with a write method, -d/-F, --data*, --form*, --json,
                      --upload-file or --post-data/--post-file. git push is left out: pushing the
                      same refs twice changes nothing, and a claim on the command text would deny
                      the next push with new commits.
  SIDE_EFFECT_KEY_FROM  optional regex with one group, run on the Bash command or on the tool input
                      as JSON. When it matches, the claim is on the tool plus that group (the target),
                      not on the whole call: two replies to the same thread with different wording
                      then count as the same action. Example: '--thread\s+"?([^"\s]+)|"thread":\s*"([^"]+)"'
  SIDE_EFFECT_DIR     where claims live. Default: $CLAUDE_PROJECT_DIR/.claude/side-effects
  SIDE_EFFECT_WINDOW  seconds an identical call stays denied after it ran. Default 43200 (12 h).
                      Keep it below your job's period, or the next scheduled run is denied too.
  SIDE_EFFECT_PENDING seconds before a "running" claim is reported as stuck. Default 900.
"""
import glob, hashlib, json, os, re, sys, time, urllib.request, urllib.error

DEFAULT_TOOLS = (r"^mcp__.+?__(?!(?:[^_-]*[_-])*?(?:get|list|search|read|fetch|find|view)(?:[_-]|$))"
                 r"(?:.*[_-])?(?:send|post|reply|publish|comment|create|merge|delete|push)(?:[_-]|$)")
_WRITE = r"(?:POST|PUT|PATCH|DELETE)"
DEFAULT_BASH = (
    r"\bgh\s+(?:pr|issue)\s+(?:comment|create|merge|review)\b"
    r"|\bgh\s+api\b[^|;&]*?\s(?:(?:-X|--method)[\s=]*" + _WRITE + r"\b|(?:-[fF]|--field|--raw-field|--input)\b)"
    r"|\b(?:curl|wget|xh|https?)(?=\s)[^|;&]*?(?:"
    r"\s-[A-Za-z]*X\s*" + _WRITE + r"\b"
    r"|\s--(?:request|method)[\s=]+" + _WRITE + r"\b"
    r"|\s-[A-Za-z]*[dF](?=[\s'\"@=]|$)"
    r"|\s--(?:data(?:-[a-z]+)?|form(?:-string)?|json|upload-file|post-data|post-file)\b"
    r"|\s" + _WRITE + r"\s)")
TIMED_OUT = re.compile(r"timed?\s?out|timeout", re.I)


def env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def guarded(tool, tin):
    if tool == "Bash":
        cmd = (tin or {}).get("command", "")
        return bool(re.search(os.environ.get("SIDE_EFFECT_BASH", DEFAULT_BASH), cmd)), {"command": cmd}
    if re.search(os.environ.get("SIDE_EFFECT_TOOLS", DEFAULT_TOOLS), tool, re.I):
        return True, tin
    return False, None


def key_for(tool, what):
    rx = os.environ.get("SIDE_EFFECT_KEY_FROM")
    if rx:
        text = what.get("command") if tool == "Bash" else json.dumps(what, sort_keys=True, ensure_ascii=False)
        m = re.search(rx, text or "")
        if m and any(m.groups()):
            what = {"target": next(g for g in m.groups() if g)}
    blob = json.dumps({"tool": tool, "input": what}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


def claims_dir(ev):
    d = os.environ.get("SIDE_EFFECT_DIR") or os.path.join(
        os.environ.get("CLAUDE_PROJECT_DIR") or ev.get("cwd") or ".", ".claude", "side-effects")
    os.makedirs(d, exist_ok=True)
    return d


def ago(ts):
    s = int(time.time() - ts)
    return f"{s}s ago" if s < 120 else f"{s // 60} min ago" if s < 7200 else f"{s // 3600} h ago"


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))
    sys.exit(0)


def remote(path, body):
    base = os.environ.get("VALORBRAIN_API_URL", "https://valorbrain-api.valor.digital").rstrip("/")
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": "Bearer " + os.environ.get("VALORBRAIN_API_KEY", ""),
        "Content-Type": "application/json",
        "X-Source-Agent": os.environ.get("SIDE_EFFECT_AGENT", "claude-code")[:120]})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except (urllib.error.URLError, OSError) as e:
        return 0, {"error": str(e)}


def write(path, rec):
    tmp = path + ".tmp%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(rec, f)
    os.replace(tmp, path)


def main():
    ev = json.load(sys.stdin)
    name = ev.get("hook_event_name")
    tool = ev.get("tool_name", "")
    ok, what = guarded(tool, ev.get("tool_input"))
    if not ok:
        return
    key = key_for(tool, what)
    path = os.path.join(claims_dir(ev), key + ".json")
    window = env_int("SIDE_EFFECT_WINDOW", 43200)
    pending = env_int("SIDE_EFFECT_PENDING", 900)
    use_remote = os.environ.get("SIDE_EFFECT_GUARD_REMOTE") == "valorbrain"
    now = time.time()
    me = ev.get("session_id", "?")
    label = (what.get("command") if tool == "Bash" else tool)[:120]
    busy = (f"Another session is claiming this call right now ({label}). Do not retry it; "
            "report it as already being handled.")

    if name == "PreToolUse":
        for _ in range(4):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                try:
                    with open(path) as f:
                        rec = json.load(f)
                    label = rec.get("what") or label
                except FileNotFoundError:
                    continue  # dropped between our two calls: try again
                except (OSError, ValueError):
                    # empty or half-written: a session is writing it now, or died while writing it
                    try:
                        mtime = os.stat(path).st_mtime
                    except FileNotFoundError:
                        continue
                    if now - mtime < pending:
                        deny(busy)
                    deny(f"The claim file for this call has been empty or unreadable since {ago(mtime)} "
                         f"({label}). A session may have died while taking it, after the call went out. "
                         f"A person should check the destination, then delete {path} to allow a retry.")
                state, at = rec.get("state"), rec.get("at", 0)
                if state == "done" and now - at > window:
                    # old enough to run again; of the sessions that see it expire, only the one that
                    # creates the takeover marker removes it
                    try:
                        os.close(os.open(f"{path}.expired-{at}", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
                    except FileExistsError:
                        deny(busy)
                    os.unlink(path)
                    continue
                if state == "done":
                    deny(f"This call already ran {ago(at)} in session {rec.get('session')} "
                         f"({label}). Running it again would repeat the side effect. Do not retry; "
                         "say it was already done.")
                if state == "unknown":
                    deny(f"Session {rec.get('session')} ran this call {ago(at)} and it was cut off before it "
                         f"reported back ({rec.get('error') or 'interrupted'}; {label}). It may have gone "
                         f"through. A person should check the destination, then delete {path} to allow a retry.")
                if now - at < pending:
                    deny(f"Session {rec.get('session')} started this call {ago(at)} and has not "
                         f"finished it ({label}). Do not run it again; report it as in progress.")
                deny(f"Session {rec.get('session')} started this call {ago(at)} and never reported "
                     f"back ({label}). It may have gone through. A person should check the destination, then "
                     f"delete {path} to allow a retry.")
            else:
                for marker in glob.glob(glob.escape(path) + ".expired-*"):
                    try:  # markers are only read within milliseconds of an expiry; drop old ones
                        if now - os.stat(marker).st_mtime > 3600:
                            os.unlink(marker)
                    except OSError:
                        pass
                rec = {"state": "running", "at": now, "session": me, "tool": tool, "what": label}
                if use_remote:
                    st, body = remote("/api/v1/leases/acquire", {
                        "resource_kind": "task", "resource_key": "side-effect:" + key,
                        "ttl_seconds": max(10, min(window, 86400)),
                        "reason": (os.environ.get("SIDE_EFFECT_AGENT", "claude-code") + ": " + label)[:500]})
                    if st == 201:
                        rec["lease_token"] = body.get("lease", {}).get("leaseToken")
                    else:
                        os.close(fd)
                        os.unlink(path)
                        if st == 409:
                            h = body.get("holder", {})
                            deny(f"Another machine already claimed this call ({h.get('reason')}), "
                                 f"claim held until {h.get('expiresAt')}. Do not run it again; say it was "
                                 "already handled.")
                        if os.environ.get("SIDE_EFFECT_GUARD_FAIL_OPEN") == "1":
                            return
                        deny(f"Could not reach the shared claim store ({'HTTP %s' % st if st else body.get('error')}). Not running a side effect "
                             "without a claim; report this.")
                with os.fdopen(fd, "w") as f:
                    json.dump(rec, f)
                return
        deny(f"Could not take a claim on this call after several tries ({label}). Do not run it; "
             "report this.")

    try:
        with open(path) as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return
    if rec.get("session") != me:
        return  # not ours: never touch another session's claim
    if name == "PostToolUse":
        rec.update(state="done", at=now)
        write(path, rec)
    elif name == "PostToolUseFailure":
        error = str(ev.get("error") or "")
        if ev.get("is_interrupt") or TIMED_OUT.search(error):
            # cut off mid-call: the side effect may have happened, so keep the claim (and the lease)
            rec.update(state="unknown", at=now, error=(error.strip().splitlines() or ["interrupted"])[-1][:200])
            write(path, rec)
            return
        if use_remote and rec.get("lease_token"):
            remote("/api/v1/leases/release", {"resource_kind": "task", "resource_key": "side-effect:" + key,
                                              "lease_token": rec["lease_token"]})
        os.unlink(path)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # a broken hook must not silently allow a side effect
        if os.environ.get("SIDE_EFFECT_GUARD_FAIL_OPEN") == "1":
            sys.exit(0)
        print(f"side-effect-guard error: {e}", file=sys.stderr)
        sys.exit(2)
