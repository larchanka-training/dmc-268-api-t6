# .agents

## Layout decision

`.agents/` is the source of truth for agent rules, skills, and agent definitions
in both `dmc-268-ui-t6` and `dmc-268-api-t6`. Harness-specific paths are symlinks
onto it, not copies: `.claude/skills -> ../.agents/skills` and
`.claude/agents -> ../.agents/agents` (committed as symlink objects).

Rationale: the course board's Definition of Ready/Done, `docs/SYSTEM_DESIGN.md`
§15 (OQ-4), and the 2026-08-17 lecture all converge on `.agents/` over
`docs/agents/`. Codex reads `.agents/skills` natively; Claude Code reads
`.claude/skills` — the symlink lets one file tree serve both without
duplication. Decided in
[dmc-268-ui-t6#32](https://github.com/larchanka-training/dmc-268-ui-t6/issues/32)
(2026-09-24); this answers SYSTEM_DESIGN §15 OQ-4.

## Harness matrix

| Harness     | Reads                                                                            | Notes                                                                                                                                            |
| ----------- | -------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| Claude Code | `CLAUDE.md` (imports `AGENTS.md`), `.claude/skills`, `.claude/agents` (symlinks) | skills + agents via symlinks                                                                                                                     |
| Codex       | `AGENTS.md`, `.agents/skills`                                                    | `agents/` is not loaded (Codex agents are `.codex/agents/*.toml`)                                                                                |
| Cursor      | `AGENTS.md` (root and nested)                                                    | manual `@`-reference to `.agents/**`                                                                                                             |
| Gemini CLI  | `GEMINI.md` only, by default                                                     | add `AGENTS.md` to `context.fileName` in project `.gemini/settings.json` or user `~/.gemini/settings.json`; manual `@`-reference to `.agents/**` |
| Copilot     | `AGENTS.md`: cloud agent, code review, VS Code Chat, Copilot CLI                 | not read by Visual Studio or by JetBrains / Eclipse Copilot Chat                                                                                 |

Copilot's cloud agent and Copilot CLI also accept a root `CLAUDE.md`; which file wins when both
exist, and whether its `@AGENTS.md` line is resolved, is not documented. `CLAUDE.md` holds no
rules of its own either way.

## Sub-agents across harnesses

Skills and agents here name Claude Code's sub-agent tools. The equivalent per harness:

- **Claude Code** — the `Agent` tool (`subagent_type: general-purpose`, or `Explore` for
  read-only exploration).
- **Codex** — `spawn_agent` with a self-contained message and no inherited history. Default
  `multi_agent` (v1, on by default): `fork_context: false` or omit it; with `multi_agent_v2`:
  `fork_turns: "none"` (its default is `all`).
- **No sub-agent tool** — run each independent check as a separate fresh session
  (`codex exec --ephemeral "<prompt>"` or `claude -p "<prompt>"`) and bring back only its
  verdict. Never run the checks one after another in the same session — that defeats the
  clean context the skills rely on.

## Directory map

- `rules/` — stack and workflow rules (`backend.md`, `git-workflow.md`).
- `skills/` — agent skills, one `SKILL.md` per directory (12 here — no
  `manual-automation`).
- `agents/` — agent definitions (`name`, `description`, `model` frontmatter).
- `templates/backend/` — code/test templates with proof blocks. Fenced blocks
  preceded by `<!-- proof: <file> -->` were proved once, at authoring time,
  against the api base `b3a3505` (lint/typecheck/tests) with role 7's local gate
  (not in this repo); ui: file name under one root; api: `app/…` or `tests/…`
  prefix selects the root. Nothing re-checks them; re-prove after dependency bumps.

## Sync map (ui ↔ api)

These files are byte-identical between the two repos, marked with a
`<!-- SYNC: mirrored in dmc-268-{ui,api}-t6/.agents/<path> -->` line:

- `rules/git-workflow.md`
- `skills/accept-issue/**`, `skills/agent-loop/**`, `skills/code-review/**`,
  `skills/create-issue/**`, `skills/implement-issue/**`, `skills/issue-graph/**`, `skills/pull-request/**`,
  `skills/planning-and-task-breakdown/**`, `skills/pr-review/**`, `skills/qa/**`
- `agents/*.md`
- outside `.agents/`: `.github/pull_request_template.md` (SYNC marker on its first line),
  `.github/scripts/check_md_links.py`, `.github/scripts/check_pr_hygiene.py`

The marker takes the form the file type allows: `.md` — the `<!-- SYNC: … -->` line
(after the H1 in a skill file); `.py` / `.sh` — a `# SYNC: …` comment after the shebang or
the module docstring; golden files under `skills/{create-issue,issue-graph}/tests/golden/` and
the `.md` files under `skills/{create-issue,implement-issue,accept-issue,pr-review}/examples/` — the SYNC line, a blank
line, then the body. The golden tests of `create-issue` and `issue-graph` drop exactly those two
lines; the `implement-issue`, `accept-issue` and `pr-review` tests compare only the JSON output (and the write log)
and check that each example README starts with them. JSON files under `skills/issue-graph/tests/fixtures/`,
`skills/implement-issue/{tests/fixtures,examples}/`, `skills/accept-issue/{tests/golden,tests/fixtures,examples}/`,
`skills/pr-review/examples/` (also its `.jsonl` and `.diff`) and `skills/create-issue/examples/*/batch.json`
carry no marker (JSON has no comments); the `diff -r` below covers them.

Everything else (`rules/frontend.md` / `rules/backend.md`, stack-specific
skills, `templates/`) is per-repo.

Shared files: change and commit them in `dmc-268-ui-t6` and open its pull request first. When that
change is final, `cp` to `dmc-268-api-t6`, `diff -r` the two paths to confirm byte-identity, and
only then commit the copy. The order in full: `skills/implement-issue/references/loop.md` §4.

CI checks the copies in api: the `SYNC drift vs ui main` check (`.github/workflows/sync-drift.yml`,
`scripts/check_sync_drift.py`) compares this tree with ui `main` on every pull request that changes
`.agents/`, `.github/` or the script, and on every push to `main`. It takes the
SYNC files from the markers of both repos (a marker that names another path, like the quoted one
above, does not count) and the JSON paths from the "JSON files under … carry no marker" sentence
above, so keep that sentence's form: without it the check fails. It lists every file that differs
or exists on one side only. Between the merge of a ui change and its api copy the check is red on
purpose, the signal to finish the copy; it is not a required check, so it blocks no pull request.

## Link check

The `Markdown links` check (`.github/workflows/md-links.yml`, `.github/scripts/check_md_links.py`)
reads the tracked `*.md` files under `docs/` and `.agents/`, `AGENTS.md` and
`test-prs-dataset/README.md`. Each relative link outside code must name a tracked file or
directory, and its `#anchor` on a `.md` file must be a heading id as GitHub renders it, or an
`<a id>` / `<a name>`; otherwise the check fails with `path:line: target: reason`. External
URLs are not checked. It runs on every pull request, with no paths filter (moving or deleting
any file can break a link to it), and on every push to `main`; it is not a required check.

## How to add a skill

Each `skills/<dir>/SKILL.md` needs frontmatter: `name` (matches the directory),
`description` (third person, "This skill should be used when…"), and a
`metadata` block (`version: 1.0.0`, `source: instructor-pack | team`,
`adapted-for: frontend|backend|any`). Budget scales with the source: about
1.3× the instructor-pack original plus frontmatter; see existing `SKILL.md`
files for precedent (templates ≤150 lines). A `source: team` skill has no original
to scale from: `SKILL.md` ≤ ~250 lines, details in `references/` (as in
`create-issue`). Write it in English.

## Product review prompts

The review prompts and rule sets for the AI reviewer product live in
`review/` of THIS repo (role 7) — see `review/README.md`. `.agents/` covers
how _we_ build, not what the bot reviews.

## AGENTS.md

`AGENTS.md` is the root entry point (Gemini CLI loads it only with the
`context.fileName` setting above); role 1 (tech lead) owns it, changes go
through a PR. `CLAUDE.md` only imports it.
