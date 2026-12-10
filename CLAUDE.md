@AGENTS.md

## Claude Code

- Start work with `/work <issue>`, or `/work` to pick the next ready item. Stop with `/handoff`. Both are in `.claude/skills/`.
- Subagents in `.claude/agents/`: `verifier` runs the checks and returns only failures; `reviewer` checks the diff against the issue before the PR.
- Models: the session's model plans and writes code. `verifier` runs on Haiku and `reviewer` on Sonnet. Use Opus for Tier 3 design.
- Start a fresh session (`/clear`) for each issue. Run `/compact` when a long implementation passes about 60 % of context.
