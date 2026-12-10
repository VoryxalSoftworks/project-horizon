---
name: handoff
description: Save the state of the current Horizon work item so any later session can resume from the issue alone.
argument-hint: "[issue number]"
disable-model-invocation: true
---

For issue `$ARGUMENTS` (or the issue in the current branch name `feat/N-…`):

1. Commit the work in progress (`wip: <what>`; tests may be failing) and `git push -u origin HEAD`.
2. Post one comment through stdin (`gh issue comment N --body-file -`):

```
/update
Changed: <what is done since the last update, one or two sentences>
Next: <the exact next step>
Blockers: <None, or the question for a human>
Links: <branch URL or PR URL>
State: branch <name>, last green commit <sha>, failing <test id or "none">
```

3. If a human must decide something, also run `gh issue edit N --add-label needs:human`.
4. Reply with only: "Handed off #N", and the comment URL.
