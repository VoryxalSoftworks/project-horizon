@AGENTS.md

## Claude Code

- Start work with `/work <issue>`, or `/work` to pick the next ready item. Stop with `/handoff`. Both are in `.claude/skills/`.
- Subagents in `.claude/agents/`: `verifier` runs the checks and returns only failures; `reviewer` checks the diff against the issue before the PR.
- Models: the session's model plans and writes code. `verifier` runs on Haiku and `reviewer` on Sonnet. Use Opus for Tier 3 design.
- **One session for each issue, without being asked for it.** When your operator asks for issues ("take 612", "take two more"), start one new session for each and build none of them here:
  - In the desktop app use `start_session`: "fresh", in a worktree of its own, titled `<number>: <what it is>`. The operator's request for issues is the request for the sessions. Its brief is "Follow `.claude/skills/work/SKILL.md` for issue <number>", and only what the issue does not say.
  - Where you cannot start sessions, give the operator one command for each: `claude --worktree issue-<number> "/work <number>"`.
  - At most two build at the same time on one PC. Start the next one when one ends.
  - You stay the session that was asked: it answers, starts and reports, and stays short. A question, a small fix or talk about the process needs no new session, and does not go into the session of an issue.
- **Delivered sessions are archived together, with one yes.** A session says when it is ready (step 13 of `/work`). You, who started them, check each one: its PR is merged, its issue is closed with `evidence:verified`, and its folder has nothing that is not in the PR. When none of them works any more, or your operator asks, name all the ready ones in one question, and those that are not with the reason. On the yes, archive all of them (`archive_session`). Never delete one. In a terminal, `/clear` ends a session.
- The conversation is compacted by itself as it nears 300,000 tokens (`autoCompactWindow` in `.claude/settings.json`). Commit, and keep the state of the work in the latest `/update`, so that nothing depends on the conversation.
