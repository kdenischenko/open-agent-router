# Native one-shot session resume

- Status: accepted
- Date: 2026-12-17

## Context

A follow-up can continue a harness session only when the harness supports native resume in its
non-interactive output mode. Session support must reflect observed CLI behavior rather than the
presence of an interactive resume option.

## Live verification

Each passing check ran an initial prompt, submitted a follow-up with the recorded session id, and
confirmed that the follow-up reported the same session id and returned the context-dependent
marker `PELICAN-741`.

| Harness | Tested CLI | Live-check outcome | Gateway behavior |
|---|---|---|---|
| Codex | 0.172.0 | Pass | Resume enabled with `codex exec ... resume <session-id> -` |
| Kimi Code | 2.10.0 | Pass | Resume enabled with `--session <session-id>` |
| Claude Code | Not checked | Not checked: no CLI is available on the gateway host | Resume disabled until native `--resume <session-id>` support is verified live |
| Cline | 3.0.75 | Fail: the CLI rejects `--id` in `--json` mode | Resume disabled; a follow-up ends `failed` with `resume_unavailable` before launch |

## Retention and missing sessions

The Codex and Kimi Code checks establish that their sessions survived between two immediate
one-shot invocations. They do not establish a retention window, and session expiration or deletion
was not observed. Vendor sessions can nevertheless disappear before a later follow-up.

A missing-session error, another harness error, or a response without the requested session id ends
the follow-up with `resume_unavailable`. The gateway does not try another route or start a fresh
session. Tests cover that terminal mapping with a fake harness; they do not establish vendor-specific
expiration or deletion behavior.

## Decision

Store parsed session ids on attempts and pin `resume_of` to the final successful attempt's route.
An adapter without one-shot resume support produces the terminal outcome before launch. Codex and
Kimi Code have recorded live evidence. Claude Code remains unsupported pending a live check of its
native `--resume` path. Cline remains unsupported until a resume path in `--json` mode is
implemented and verified live.

The resume tests embed the Codex and Kimi Code JSONL captured by the passing checks. Real session
ids are replaced with `session-1`; no user paths or account details are retained in the fixtures.
The Claude Code result is synthetic and covers command construction and result parsing only.
