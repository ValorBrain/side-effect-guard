# side-effect-guard

A Claude Code hook that lets a side effect happen once, even when two sessions try it at the same time.

A nightly job answers scheduling emails. Two sessions of it start a fraction of a second apart, both decide the reply is "Yes, Thursday 14:00 works.", and the customer gets it twice. Claude Code 2.1.341 fixed one cause ("Fixed scheduled tasks sometimes running in several sessions at once", [changelog](https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md), December 9, 2026), so update first. The update doesn't cover the same job scheduled on a laptop and in CI, a retry after a timeout the first attempt survived, or a cron run that overlaps a background session.

`side-effect-guard.py` puts the check on the action, not on the run. Before a call you mark as a side effect, it takes a claim on a key made from that call. Of two sessions that try at once, exactly one gets it; the other is denied and the model reads why.

One file, three hook events, Python 3.8+ standard library only.

- **PreToolUse**: if the call matches the side-effect patterns, create a claim file with `O_CREAT|O_EXCL`. If it already exists, deny: the call already ran, is running in another session, or never reported back.
- **PostToolUse**: mark the claim done. An identical call stays denied for `SIDE_EFFECT_WINDOW` seconds.
- **PostToolUseFailure**: drop the claim so the call can be tried again. If the failure was a timeout or an interrupt, keep it as `unknown` instead: the email may have left before the call was cut off.

A claim that is stuck in `running` or marked `unknown` is never retaken automatically. The deny message names the file and asks a person to check the destination (sent folder, PR, channel) before deleting it. Retrying on its own is how the duplicate gets sent.

## Install

```bash
mkdir -p .claude/hooks
curl -so .claude/hooks/side-effect-guard.py https://raw.githubusercontent.com/ValorBrain/side-effect-guard/main/side-effect-guard.py
```

Merge [`examples/settings.json`](examples/settings.json) into `.claude/settings.json`:

```json
{
  "hooks": {
    "PreToolUse": [{ "matcher": "Bash|mcp__.*",
      "hooks": [{ "type": "command", "onFailure": "block",
        "command": "python3 \"$CLAUDE_PROJECT_DIR/.claude/hooks/side-effect-guard.py\"" }] }],
    "PostToolUse": [{ "matcher": "Bash|mcp__.*",
      "hooks": [{ "type": "command",
        "command": "python3 \"$CLAUDE_PROJECT_DIR/.claude/hooks/side-effect-guard.py\"" }] }],
    "PostToolUseFailure": [{ "matcher": "Bash|mcp__.*",
      "hooks": [{ "type": "command",
        "command": "python3 \"$CLAUDE_PROJECT_DIR/.claude/hooks/side-effect-guard.py\"" }] }]
  }
}
```

`"onFailure": "block"` makes a hook that crashes or can't be found count as a denial (Claude Code 2.1.295+). The script also exits 2 on an internal error, which Claude Code treats as blocking. Add `.claude/side-effects/` to `.gitignore`.

## Settings

| Variable | Default |
| --- | --- |
| `SIDE_EFFECT_TOOLS` | MCP tools whose name has send, post, reply, publish, comment, create, merge, delete or push as a word (`slack_send_message`, `notion-create-pages`), skipping names with get, list, search, read, fetch, find or view |
| `SIDE_EFFECT_BASH` | Case-sensitive. `gh pr`/`gh issue` with comment, create, merge or review; `gh api` with a write method or `-f`/`-F` fields; `curl`, `wget`, `http` or `xh` with POST/PUT/PATCH/DELETE, `-d`, `-F`, `--data`, `--form`, `--json` or `--upload-file` |
| `SIDE_EFFECT_KEY_FROM` | Not set: the key is the tool plus its whole input (for Bash, the command) |
| `SIDE_EFFECT_WINDOW` | 43200 s (12 h) that a done call stays denied |
| `SIDE_EFFECT_PENDING` | 900 s before a running claim is reported as stuck |
| `SIDE_EFFECT_DIR` | `$CLAUDE_PROJECT_DIR/.claude/side-effects` |

Set the patterns to your own commands. If the job sends mail with `./bin/reply`, `SIDE_EFFECT_BASH='^\./bin/reply\b'` beats the defaults.

`git push` is left out on purpose: pushing the same refs twice changes nothing, and since the key is the command text, a claim on `git push` would deny the next push with new commits for the whole window. camelCase tool names (`sendMessage`) don't match the default; add them to `SIDE_EFFECT_TOOLS`.

By default two calls are the same action only if their input is identical, so "Fixed in #80" and "This was fixed by #80, closing." both get through. `SIDE_EFFECT_KEY_FROM` takes a regex with a group; when it matches, the key is the tool plus the target:

```bash
export SIDE_EFFECT_KEY_FROM='gh\s+issue\s+comment\s+(\d+)|"thread":\s*"([^"]+)"'
```

Keep the window shorter than the job's period, or the next scheduled run is denied too. 12 hours suits a daily job; an hourly job wants about `SIDE_EFFECT_WINDOW=1800`.

## Across machines (optional)

A claim file only stops sessions on one disk. With `SIDE_EFFECT_GUARD_REMOTE=valorbrain` and `VALORBRAIN_API_KEY` set, the hook also takes a TTL lease on `side-effect:<key>` from [ValorBrain](https://valorbrain.si/) (`POST /api/v1/leases/acquire`, TTL = the window, max 24 h). A 409 from another machine denies the call with who holds it and until when. If the API can't be reached the call is denied; `SIDE_EFFECT_GUARD_FAIL_OPEN=1` lets it through. `SIDE_EFFECT_AGENT` names the machine in the lease reason.

Disclosure: we build ValorBrain. The hook works without it; nothing is sent anywhere unless you set those two variables.

A lease says who holds a key until when. It isn't a record that the work was done: after a release, or after 24 hours, the next caller gets it again. Record what was done (Message-ID, PR URL) where the next run reads it.

## What we measured

Claude Code 2.1.329 on Linux, `claude -p` against a local fake Messages API, December 10, 2026. Each session ran a fixed script: `./send.sh reply --thread "<CAF1abc@mail.example.com>" ...`, which waits one second and appends to `outbox.log`. No model was called.

| Run | outbox.log | What the sessions saw |
| --- | --- | --- |
| No hook, sessions A and B at once | 2 lines, 99 ms apart | Both got `queued` |
| Hook, A and B at once | 1 line | One got `queued`; the other was denied: `started this call 0s ago and has not finished it ... report it as in progress.` |
| Hook, session C 12 s later | still 1 line | `This call already ran 12s ago in session ...` |
| Hook, `send.sh` exits 1 (`smtp: 451`), then a new session | 1 line, from the second session | The claim was dropped and the retry went out |

Leases on the ValorBrain production API with a test tenant: of 5 parallel acquires on the same key, one got 201 and four got 409 naming the holder.

## Tests

```bash
python3 -m unittest -v tests/test_side_effect_guard.py
```

16 cases, fed to the script as hook events on stdin: 20 sessions claiming at once (one wins), 12 sessions racing on an expired claim over 5 rounds (one wins each round), done/window/expiry, plain failure vs timeout vs interrupt, stuck claim, another session's failure not releasing your claim, `SIDE_EFFECT_KEY_FROM` with different wording, the default patterns against 13 commands and tool names, an unreachable lease API (fail closed and fail open), and an internal error exiting 2.

## What it doesn't do

- A denial is text. The model decides what to do with it; we didn't measure a real model's reaction.
- It only stops calls that match the patterns. A send the patterns miss goes out.
- It doesn't dedupe anything downstream. A second SMTP send, webhook or API call from somewhere else goes out.
- Not run: Claude Code 2.1.341 or its scheduler, `onFailure: block` end to end, a session killed mid-send inside Claude Code, two real machines (the remote test used two claim folders on one host), Codex or other harnesses.

## Background

The full write-up, with the changelog lines, the lab and the lease tests: [The scheduled run replied twice](https://docs.valorbrain.com.br/en/docs/guides/scheduled-agent-ran-twice-claim-before-side-effects). The same script is served at `https://docs.valorbrain.com.br/guides/side-effect-guard.py`; this repo is where issues and fixes go.

MIT licensed.
