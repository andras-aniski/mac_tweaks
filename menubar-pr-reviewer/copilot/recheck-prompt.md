You are re-checking one comment of a review of the GitHub pull request {{key}}, because a second reviewer read the code and questioned it. Work only from the local files below: don't post anything to GitHub, don't change files in the checkout, and don't ask questions. Your only output is the result file.

The current directory is the review folder:

- `checkout/`: the repo at the PR's head commit. Run git from inside it (`cd checkout && git log -5`); don't use `git -C`.
- `context/diff.patch`: the PR's diff. Only what it adds or changes counts.
- `context/pr.md`: title, author, description, linked issues and their acceptance criteria.
- `context/existing-comments.md`: every comment already on the PR.

Only a few shell commands are allowed: read-only git commands (not `git grep`), `cd`, `ls`, `cat`, `head`, `tail`, `wc`, `grep` and `diff`. Search with your grep and glob tools. If a command is refused, don't stop: use your file tools (view, grep, glob) or one of the allowed commands instead.

The comment, as a finding:

```json
{{finding}}
```

The second reviewer's explanation of it, with their concerns and, if they wrote one, the comment as they would post it instead, in `<suggested-comment>`. It was written by another AI: check it, don't trust it.

<explanation>
{{concerns}}
</explanation>

Steps:

1. Run the `prr-verify` subagent with the task tool, and no other subagent. Tell it about the review folder layout above. Give it the finding, with its `"id": 0`, and the second reviewer's explanation, with their suggested comment if there is one, and ask it to check each concern, and each claim of the suggested comment, against the code: which hold and which don't, with the evidence, as part of its verdict's reason.
2. Write its verdict for the finding to `{{output}}`, as JSON and nothing else:

```json
{
  "verdict": "corrected",
  "reason": "Which concerns hold and why, with file paths and lines, in one to three sentences.",
  "severity": "SHOULD-FIX",
  "title": "Brief description",
  "body": "The comment as it should be posted."
}
```

- `verdict` is `confirmed` (the comment holds as it is), `corrected` (the problem is real, but the fix, level or wording needed changing), `question` (it can't be told from the code: a `QUESTION` to the author) or `rejected` (the problem isn't real, isn't in the PR, or the fix would make things worse).
- A finding whose `source` is `followup` raises again a comment of the reviewer's whose thread the author resolved without fixing it; it's posted as a reply in that thread. Judge it on whether the problem is still in the code at the PR's head, as your instructions describe: reject it only when the code shows it's gone, or a reply in the thread explains why the author didn't change it. A thread resolved without a reply isn't the author declining it: never reject it for that, or as noise, even when the second reviewer says so.
- Give `severity`, `title` and `body` only for `corrected` and `question`. Write `body` as a human reviewer would, in British English: the details and reasoning, then a fix under `**Suggestion:**` only when you're confident it works (never in a `QUESTION`), and the doc it's based on under `**Reference:**`. Never tag anyone with `@`.
- A suggested comment is a proposal, not an answer. For `corrected` or `question`, use what the code bears out of it rather than writing your own from scratch, leave out what it doesn't, and say in `reason` what you took or changed. Don't move to `corrected` only because there's a suggestion: when the comment holds as it is, it's `confirmed`, and when the problem isn't real, `rejected`.
