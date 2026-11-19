# menubar-pr-reviewer

Watches GitHub repos for pull requests to review, from the macOS menu bar (built with [rumps](https://github.com/jaredks/rumps)). New PRs show up with **Review** and **Ignore** buttons. **Review** has Copilot CLI review the PR in the background, and you see its comments before anything is posted. The PRs you reviewed stay in view until they're merged or closed.

| Nothing to do | PRs to review |
|---|---|
| <img src="screenshots/quiet.png" width="51" alt="Gray glasses"> | <img src="screenshots/attention.png" width="63" alt="Orange glasses with a count"> |

<img src="screenshots/menu.png" width="620" alt="Menu">

## Features

- **Tracked repos**: add a repo by pasting its URL into **Settings…**, remove it there too. **Settings…** lists each one with its open PRs. A repo that can't be read (e.g. not found, or no access) also shows in the menu, with the error; click it to open it on GitHub.
- **New PR alerts**: a notification when a new PR to review shows up in a tracked repo, once per PR. Checked every 15 minutes by default; change it in **Settings…**.
- **Author filters**: review only certain authors' PRs, or skip some (e.g. bots). In **Settings…**, pick the list in use under **Author filter**: **None** (everyone's PRs), **Allow list** (only PRs by the logins under **Only PRs by**) or **Block list** (skip the ones under **Skip PRs by**). Both lists keep their logins when you switch, so you can flip between them. Or run `pr_reviewer.py filter block`. PRs you've already reviewed stay in view whoever wrote them, and when the list in use leaves their author out, they have a **Remove** button, as PRs from **Review a PR…** do (next to **Approve** when they're back in To review). One whose Copilot review you haven't submitted on GitHub yet stays in To review.
- **Ignore**: hides a PR you won't review. Click **Ignore** on its row; undo it from the **Ignored** submenu.
- **Copilot review**: Copilot checks the PR in the background for acceptance criteria, alignment with the repo's docs, technical correctness, test coverage, needless complexity, and the conventions the repo already follows in that area. Click **Review** on its row; the button shows how it's going. When it's done, a banner shows in the top-right corner: click it to open the comments, or after a failure, to retry. It goes away after 8 seconds (not while the mouse is on it) and isn't kept in Notification Center.
- **Review any PR**: **Review a PR…** in the menu reviews a PR the menu doesn't offer, e.g. in a repo you don't track, a draft, your own, or one the author filters leave out. Paste its URL (it's filled in when the clipboard holds one). It's listed in To review with a **Remove** button, and stays until it's merged or closed, or you remove it. When its repo can't be read any more (deleted, or your access is gone), its row says so, and **Remove** still works.
- **Repo's own review rules**: when a repo has its own PR review guidelines (review instructions, skills or agents under `.github/`, or a review section in `AGENTS.md`), Copilot checks the PR against them too. It reads them from the base branch, so the PR can't change the rules it's checked against, and takes only their checks, not their steps for posting or fetching tickets.
- **Jira tickets**: Copilot opens the Jira tickets a PR names (a key like `ABC-123` or a ticket link, in its title, description or branch) and checks the change against their acceptance criteria: the description and the two custom fields that hold them (`customfield_12273` and `customfield_12498`; change them in [`prr-acceptance.agent.md`](copilot/.github/agents/prr-acceptance.agent.md) for another Jira site). It reads them with the Atlassian MCP server set up in Copilot CLI (`~/.copilot/mcp-config.json`), signed in as you. When it couldn't open one, the PR's row says so in red ("⚠︎ couldn't open ABC-123"), and so do the notification and the top of the review window, with the reason. When Atlassian wanted a sign-in, run `copilot` in a terminal, sign in to Atlassian under `/mcp`, then discard the review and review again. A ticket it couldn't open never becomes a comment to the author. A ticket the PR names only as background, e.g. "Parent context only: ABC-100", isn't opened, as its criteria aren't the PR's: the top of the review window lists it in grey under **Not opened**, with what the PR says about it, and nothing turns red.
- **Verified comments**: before a comment reaches you, a separate Verification subagent checks it against the code: is the problem real, does the suggested fix work and fit the repo, is the level right. It signs it off, corrects it, or turns it into a `QUESTION`; the rest are dropped. Each comment says how it was verified, and why; the review window lists the dropped ones at the bottom, with the reason. On by default; untick **Verification** under **Subagents** in **Settings…** to skip it.
- **Follow-up on your earlier comments**: when you review a PR again, Copilot checks whether the author addressed each comment you made before, in the code at the PR's head rather than by the replies or the Resolve button. The review window lists them at the top under **Your earlier comments**, the unfixed ones first: **Not addressed** in red, **Partly addressed** in orange, **Author pushed back** in amber with their reason, **Addressed** in green, each with why and an **Open ↗** link to it on GitHub. An unfixed one nobody answered gets a red **NO REPLY** badge, and the heading counts them: no reply in its thread from anyone but you, or, for a general comment, nothing from the PR's author in the conversation since. A comment whose thread was resolved without a fix is raised again in that same thread: the review's comment marked **Follow-up** is posted as a reply there, and the thread is reopened, so the discussion stays in one place and the author is notified. Resolving a thread without a reply doesn't count as declining a comment; only a reply that explains why does. When such a comment isn't among the ones to push (e.g. Verification dropped it), **Reopen…** next to it does the same by hand: it shows the reply, which starts as the follow-up's reason and asks the author to fix it or say why they'd keep it as it is, and can be edited, then reopens the thread and posts it. Mentions in Copilot's text are put in code there too; you can add one yourself. The app only ever replies in a thread you started. An unfixed comment in a thread that's still open has **Reply…** instead, which posts the reply without reopening anything; so does an unfixed general comment, whose reply goes in the PR's conversation with a link to it, as it has no thread. Once you've replied, a blue **REPLIED** or **REOPENED** badge takes the place of **NO REPLY**. The PR's row says how many weren't fixed: "3/3 resolved, 1 not fixed". A PR with unfixed, pushed-back or unchecked comments isn't approved automatically. Runs only on a PR where you started a review thread or posted a comment with a level (e.g. `**[SHOULD-FIX]**`), not for a summary or an "LGTM" alone; untick **Follow-up** under **Subagents** in **Settings…** to skip it.
- **Comment levels**: each comment is marked `MUST-FIX`, `SHOULD-FIX`, `QUESTION`, `CONSIDER` or `NITPICK`, in the sb-fe-mfe review format, followed on GitHub by the checks that found it, e.g. `**[QUESTION]** (Repo conventions) Title`. Copilot only suggests fixes it's confident about; when it's unsure, or the acceptance criteria, docs and code disagree, it asks the author a `QUESTION` instead.
- **Facts only**: every check, and the review prompt, may only claim what it read in the files, and says where. Nothing invented (no API, prop, file, test or doc it didn't open) and nothing overstated: "duplicates", "unused", "untested" or "breaks" need the comparison, search or trace behind them, and the scope and level are what the evidence shows. Verification checks each claim of a comment on its own, and narrows or drops an overstated one.
- **Consistent reviews**: reviewing the same PR twice should give much the same comments. Each check gets the same task every time, opens every file the PR changes and lists what it checked in each; a check that skipped files runs again on them. Small real findings aren't dropped for being minor: their level says how much they matter. When the findings are merged, a problem found in one place is looked for in the rest of the diff, and the other places go in the same comment. Two findings that contradict each other become one comment: the one the code supports, or a `QUESTION` to the author.
- **Repo admins**: tell Copilot who a repo's tech lead and architects are, so it doesn't ask an architect to get the architects' sign-off. When the author is one of them, it only checks the change is deliberate; when one of them already approved the PR or agreed in a comment, it doesn't ask. In **Settings…**: **Admins…** on the repo's row, or `pr_reviewer.py admins owner/repo alice bob`.
- **No tags**: Copilot never @-mentions anyone in its comments, so nobody gets notified by them, even if the PR or its comments ask for it. If one slips through anyway, the app puts it in code (`` `@alice` ``) when it posts, so it notifies nobody.
- **Readable prompts**: see exactly what Copilot is told for reviews and re-checks, and for **Explain**. In **Settings…**: **Prompts…**.
- **Check before posting**: you see every comment, and the AI credits spent, before anything goes to GitHub, and pick which to post: each comment, and the summary, has a checkbox. The summary starts unticked. Click **Ready to comment** to open the review window, then **Push** to post the ticked ones as one review. What you tick or untick, and an edit you haven't saved, is kept with the review, also when you close the window or the app restarts: the window opens with them as you left them.
- **Edit comments**: change a comment's level, title or text before pushing it, and the summary's text. Click **Edit** on it in the review window, change the Markdown, and **Save**. Edits are kept when you close the window, and the comment says "edited". **Push** waits until you save or cancel.
- **See the code**: each comment on a line shows the code it's about, as GitHub does: removed lines in red, added ones in green, with line numbers and the commented line in bold. Open a finished review with **Ready to comment**.
- **Explain**: Copilot explains a comment in plain words, to learn from it: what's wrong, why it matters, how the fix works, and why that component or pattern was suggested over the alternatives. Click a comment in the review window, anywhere in it, or its **→ Explain** link; the explanation shows in the pane at the right, which is always there. It's kept, so clicking the comment again doesn't ask again; **Explain again** does. It runs on the same Copilot license as the reviews, on AI credits within the monthly budget, with its own model, effort and context window: pick them in **Settings…** under **Explanations**, e.g. another model than the reviews' for a second opinion. In the app it's called the explainer.
- **Where each comment is**: under each comment, a line shows the latest step that settles it and who has it now, e.g. "Copilot kept it › your turn"; the pane shows the whole trail, e.g. "Copilot › Explainer: partly correct › Copilot kept it › your turn". It ends with who has the comment now: **Explaining…** or **Copilot re-checking…** in blue while you wait, **your turn** in orange with the next step as a link at the right (**→ Explain**, **→ Re-check with Copilot (round 2)**, **→ Explain again**), or **✓ both agree** in green. The pane says the same at the top, in a box: who's at work and for how long, or what to do next and why. While Copilot re-checks a comment, it has no **Explain again** and no **Edit**, so you wait for its verdict. The window's subtitle counts them: "2 waiting for you · 1 running · 3 agreed".
- **Explain all**: explains every comment that has no current explanation (never explained, failed, edited since, or without a verdict) at once. Click **Explain all** at the top right of the pane; its title says how many, e.g. **Explain all (3)**.
- **Explanation verdict**: the explainer also says whether the comment holds up in the code, shown in the trail: green "Explainer agrees", amber "partly correct" (e.g. overstated), red "incorrect". An amber or red one is unticked, so it isn't pushed unless you tick it again; once a later explanation finds it correct, e.g. after **Re-check with Copilot** corrected it, it's ticked again. Once you tick or untick a comment yourself, later verdicts leave it as you set it, until the window is made again after a restart. Its reason, the explainer's concern, shows right under the trail in the same colour. An explanation without a verdict, e.g. one from before verdicts, shows grey: **Explain again** gets one.
- **Re-check with Copilot**: when the explainer finds a comment partly correct or incorrect, **Re-check with Copilot**, on the comment's trail or in the pane, has Copilot's Verification agent check its concerns against the code, then keep, correct or drop the comment. It uses AI credits, within the monthly budget. If it keeps or corrects the comment, **Explain again** has the explainer answer the re-check's reason or explain the new text; the trail goes on until both agree.
- **Automatic explain and re-check**: the loop above runs by itself. **Explain comments automatically** explains every comment of a finished review that has no current explanation, and again after a re-check or your edit. **Re-check with Copilot automatically** has Copilot re-check each comment the explainer disagrees with, up to 5 rounds per comment, then it's your turn. With both on, they go on until they agree or Copilot drops the comment. Meanwhile the row's button reads **Explaining…** or **Re-checking…**, with the round from the second one on, e.g. **Explaining (2)…**, so a loop that runs long stands out. A failed step isn't retried, nor is one the app quit in the middle of. A comment you're editing waits until you save or cancel. Once the explainer agrees with every comment, a banner says the review is ready to push; click it to open the comments. When Copilot dropped them all, it says there's nothing left to push and the PR is ready to approve, or how many of your earlier comments aren't fixed, or how many findings Verification didn't check. Once per review, and not when **Push comments automatically** or **Approve when there are no comments** takes it from there: when they won't, e.g. as the PR got new commits meanwhile, the banner shows. Both off by default; in **Settings…** → **Automation**.
- **No duplicate comments**: comments already on the PR, by anyone, are left out, including ones posted while you were reading: the same text on the same file within 5 lines, or in a review's text. The same text further down the file is a comment of its own. A comment of yours whose thread was resolved without a fix doesn't count: the follow-up raises it again.
- **Explainer's version**: when the explainer finds a comment partly correct, it also writes the comment as it would post it, shown in the pane. **Re-check with Copilot** passes it to Copilot, which checks it against the code and uses what holds up if it corrects the comment.
- **Past reviews**: read a review after it ended, with its comments and their explanations, also once the PR is merged. **Past reviews…** in the menu lists them, newest first, with what became of each ("3 of 5 comments pushed, approved"); type in the filter to find a repo, PR number, title or author, and click one to open it. Or click a PR's row in the menu (one without a finished review), or its line in **Approved**, to open its latest past review. It opens in the review window, read-only: each comment says whether it was pushed. Kept for every finished review, however it ended, from this feature on.
- **Nothing cut off**: a PR's row shows its whole title and status, and gets taller when they're long. The review's status, e.g. "5 comments · 278.5 AIC" (what the review and its explanations and re-checks cost so far), has a line of its own under the repo and author, so it's in the same place on every row.
- **GitHub link**: the **↗** on a PR's row opens the PR in the browser. A click elsewhere on a row does too when the PR has no finished or past review.
- **Approve**: approves the PR from the review window, with or without comments. When Copilot found nothing, the row's button reads **Approve**: click it to approve the reviewed commit without opening the window. A PR you reviewed before that's back in To review, e.g. once your comments are resolved, has an **Approve** button on its row too.
- **Push and approve**: posts the ticked comments and approves the PR in one go, as one review, so the author gets one notification. Click the arrow at the right of **Push** in the review window, as in VS Code's Commit button. Return still pushes. A push or an approval runs once at a time: **Push** stays greyed out until it's done, and the automation waits for it.
- **Follow-ups**: PRs you reviewed wait in **Reviewed** and come back to **To review** when all your comments are resolved, the author asks for another review, or your review is dismissed (e.g. an approval dismissed by a new push). Approved ones wait in the **Approved** submenu. Answering in someone else's thread isn't reviewing: the PR stays in To review.
- **Automation**: reviews PRs by itself a while after they're ready (30 minutes by default), has Copilot explain and re-check the comments, pushes them once they agree, and approves PRs whose review found nothing or whose comments Copilot all dropped. It doesn't push while you've unticked a comment or are editing one, also after the window is closed or the app restarts (the "ready to push" banner says it's yours to push), and doesn't approve when Verification held back findings it didn't check, or when your earlier comments weren't checked (e.g. with **Follow-up** off). All off by default. In **Settings…** → **Automation**. The row says when, in blue: "auto-review in 12m". Nothing automatic happens in the first 5 minutes after the app starts, so you can see what's due first.
- **Review model, effort and context**: the Copilot model reviews run on, how hard it thinks, and its context window. Pick them in **Settings…** under **Copilot reviews**; they apply to reviews started from then on, the subagents included. By default: the model set in Copilot CLI, medium effort, long context.
- **Coloured checks**: each comment names the checks that found it, each in its own colour, e.g. **Technical correctness** in indigo and **Test coverage** in green when both did. Change a check's colour in **Settings…** under **Subagents**: click the colour next to it.
- **Pick the subagents**: skip some of the six checks, Follow-up or Verification, for a while, e.g. to save AI credits. Untick them in **Settings…** under **Subagents**; reviews started from then on leave them out. At least one check stays on.
- **Monthly budget**: a limit on the AI credits reviews and re-checks may use per calendar month. Once it's used up, **Review** turns into **Over budget** and no new review starts; one that already started runs to its end. Set it in **Settings…**. The share used shows in green, amber from 80% and red once it's used up.
- **Whole cost of a review**: the menu row and the review window show what a review cost with its explanations and re-checks, every round counted; the window's AI credits list breaks it down into the review, **Explanations (n)** and **Re-checks (n)**.
- **AI credit statistics**: a dashboard of the credits spent today, this week and this month (against the budget), per day, per agent, per model, and per PR and review round, with the model each round ran on. Re-checks count in the totals and in their PR's line, and the model filter counts each by the model it ran on. Click **Today**, **This week**, **This month** or **All time** to see the agents, models and reviewed PRs of that period. Pick a model at the bottom of the window to see only the reviews that used it. Open **Review statistics…** in the menu; its subtitle has the totals. Or run `pr_reviewer.py stats` (`--model` for one model).
- **Safe reviews**: Copilot only reports; it runs sandboxed, with no web or GitHub access, and can only write in its review folder and its own copy of the agents, so nothing one review does reaches the next. It reaches Jira only through the Atlassian MCP server, with two read tools: the ones that write (create, edit, comment, transition) are denied, and other MCP servers are off. Explanations run locked down the same way, without subagents and without writing anything. Only the app posts: when you click, or with **Automation** on.
- **Command line**: add and remove repos, set their admins, edit the author lists and set the budget from the terminal, also while the app runs.

## Groups

```mermaid
stateDiagram-v2
    direction LR
    state "To review" as ToReview
    state "To approve" as ToApprove
    state "Reviewed" as Reviewed
    state "Approved" as Approved
    state "Ignored" as Ignored

    [*] --> ToReview: opened or marked ready
    [*] --> ToReview: Review a PR…
    ToReview --> Ignored: Ignore
    Ignored --> ToReview: click it in Ignored
    ToReview --> ToApprove: Copilot review done
    ToApprove --> ToReview: Discard review
    ToApprove --> Reviewed: Push the comments
    ToApprove --> Approved: Approve
    ToReview --> Reviewed: you comment or request changes on GitHub
    ToReview --> Approved: you approve on GitHub
    Ignored --> Reviewed: you review it on GitHub
    Reviewed --> ToReview: all your threads resolved and new activity, or your review requested again or dismissed
    Reviewed --> Approved: you approve
    Approved --> ToReview: your review requested again, or your approval dismissed
```

With automation on, the moves out of To review and To approve can happen by themselves: a review starts once the wait is over, and its comments are pushed or the PR approved. A PR leaves every group when it's merged, closed or turned back into a draft. Your own PRs are in none.

- **To review**: open, non-draft PRs that you haven't reviewed or ignored, the newest first (by when they were opened or marked ready for review). A notification is shown when a new one appears, once per PR. PRs that were already open when a repo is added only show up in the menu.
  A PR you reviewed comes back here, at the top and with a notification, when the author requests your review again, when your review is dismissed (some repos dismiss approvals on a new push), or when all the review threads you started are resolved and something happened since your last review (new commits, or replies in them). It then has an **Approve** button instead of **Ignore**. Reviewing it again (e.g. pushing a new round of comments) sends it back to Reviewed.
- **To approve**: PRs in To review whose Copilot review is done, waiting for you: **Approve** (Copilot found nothing) or **Ready to comment** (push the comments, approve, or both). Running and failed reviews stay in To review. The menu bar number counts both groups.
- **Reviewed**: PRs you submitted a review for on GitHub (an approval, a change request or a comment review), waiting on the author. Answering in someone else's thread alone isn't a review: GitHub records it as one, but the PR stays in To review. Clicking **Review** alone doesn't move a PR here. Their dot shows your review state as GitHub does (a comment review doesn't undo an approval or a change request): red for changes requested, gray otherwise. The second line counts how many of the review threads you started are resolved, in green once all are, and once a review checked them, how many of your comments weren't fixed (red), the author pushed back on, or it couldn't check (amber): "3/3 resolved, 1 not fixed". New commits alone don't move a PR or notify you: it comes back to To review once your threads are resolved.
- **Approved**: PRs you approved, in a submenu; click one to open its latest past review, or the PR on GitHub if it has none. One moves to To review when the author requests your review again, or when your approval is dismissed.
- **Ignored**: PRs you ignored. They don't come back unless you review them. Click one in the submenu to put it back in To review.

Your own PRs are left out. PRs added with **Review a PR…** are in To review whoever wrote them, even in a repo you don't track or as a draft, until you review them on GitHub; then they move on like the others. While their Copilot review lasts, they stay in To review (or To approve). Merged and closed PRs drop out on the next refresh, and so do PRs turned back into drafts. When a draft is marked ready, it counts as new. Each group lists 10 PRs; the rest are in a submenu below them.

The menu bar count is the number of PRs in To review and To approve.

## Settings

<img src="screenshots/settings.png" width="600" alt="Settings window">

**Settings…** opens a window, as tall as the screen allows: when the settings are taller, they scroll, and you can make the window taller up to their height. A text field is saved when you press Return or leave it, a checkbox when you click it. When a value isn't valid, the field goes back to the saved one and the line under it says why.

- **Repositories**: the tracked repos, with their open PRs, or the error when one can't be read. Paste a repo URL (any github.com page in the repo works) or `owner/repo` and press **Track**; when the clipboard holds a repo you don't track yet, the window opens with it filled in. **Admins…** sets the repo's tech lead and architects (see [Copilot reviews](#copilot-reviews)); the row counts them. **Remove** stops tracking a repo (it asks first: its Copilot reviews are deleted).
- **Check for PRs every**: how often the tracked repos are checked, in minutes; 15 by default.
- **Author filter**: which of the two lists below applies: **None** (everyone's PRs), **Allow list** or **Block list**. The one not in use is greyed out but stays editable, and keeps its logins. Editing a list doesn't put it in use. A config from before this choice starts with the list that had logins.
- **Only PRs by**: with **Allow list**, only PRs by these authors show up in To review; when it's empty, everyone's do.
- **Skip PRs by**: with **Block list**, PRs by these authors never show up in To review.
- **Monthly AI credit budget**: AI credits Copilot reviews may use per calendar month; empty for no limit. The line under it shows how much this month used: finished reviews, plus what running ones have spent so far. Once the budget is used up, the **Review** button reads **Over budget** (click it to see why, or to change the budget), and **Retry** on a failed review is blocked too. Reviews that already ran can still be pushed and approved. The budget only keeps reviews from starting: a review that started runs to its end, as one cut off midway would leave nothing to show for the credits it used. So the month can go over the budget by up to one review.
- **Review model**: the model new reviews run on: **Copilot default** (the model set in Copilot CLI, shown in brackets), **Auto** (Copilot picks), or one of the models Copilot CLI offers you: only the ones your license and your organization's policies allow, as its `/model` picker lists them (the app asks `copilot --acp` for them when **Settings…** opens, which sends nothing to a model). If that fails, every model Copilot knows is listed. A saved model that isn't offered any more says **(not available)**. Running reviews keep theirs.
- **Thinking effort**: the reasoning effort reviews run with (`--reasoning-effort`), from None to Max; Medium by default.
- **Context window**: Standard or Long context (`--context`); Long context by default. It's priced higher on the models that have context tiers.
- **Subagents**: the checks reviews run, Follow-up, which checks your earlier comments, and Verification, which signs off their findings (see [Copilot reviews](#copilot-reviews)), all on by default. An unticked one is left out of the prompt of reviews that start from then on, and **Prompts…** marks it off. Unticking the last check doesn't work, as Verification alone would have nothing to verify: the box ticks itself again and the line under it says why. The colour next to each check is how the comments it found are marked in the review window: click it to pick another. Open review windows follow right away.
- **Prompts…**: shows the prompts Copilot gets for reviews and re-checks and the subagents' instructions, from the files in [`copilot/`](copilot/), including the one **Explain** gives, [`copilot/explain-prompt.md`](copilot/explain-prompt.md), read-only.

**Automation** (all off by default):

- **Wait before reviewing**: minutes after a PR's last activity (marked ready for review, a push, or a reply in your threads) before it's reviewed automatically; 30 by default. So the author can finish, and other automatic reviews can run first. A push restarts the wait.
- **Review automatically**: reviews the PRs in To review that would show a **Review** button, once the wait is over. The row says when, in blue: "auto-review in 12m". Only PRs whose wait wasn't over yet when you switched it on, or that are active after that, so it doesn't review your backlog; and only PRs with new activity since their last review, so a review you pushed, approved or discarded isn't redone until the author does something. One automatic review runs at a time, within the monthly budget.
- **Explain comments automatically**: Copilot explains each comment of a finished review that has no current explanation: never explained, edited since, or corrected by a re-check. Also the reviews already waiting for you when you switch it on. Not one whose explanation failed or ended without a verdict: **Explain again** those yourself.
- **Re-check with Copilot automatically**: when the explainer finds a comment partly correct or incorrect, Copilot re-checks it, within the monthly budget. After 5 re-checks of a comment, the next one is yours to start. Not one whose re-check failed.
- **Push comments automatically**: posts the comments of an automatic review once the explainer agrees with every one. It can only be ticked with the two above on, and goes off when either does. If a comment is left to you (a failed step, no verdict, or the 5 rounds used up), the review waits for you. Reviews you start yourself always do.
- **Approve when there are no comments**: approves PRs in To review whose review (yours or automatic) found nothing, or whose comments Copilot all dropped. It asks before turning on.

They're listed in the order a review goes through them. With both Explain and Re-check on, a comment goes round until the explainer and the re-check agree, Copilot drops it, or the 5 rounds are used up. In the first 5 minutes after the app starts, a step that ends, e.g. after **Explain all**, still leads to the next one; only the comments that were already waiting wait out those minutes.

Nothing is pushed or approved automatically when the PR got new commits after its review started, or when an automatic attempt failed; those stay for you. And nothing automatic happens in the first 5 minutes after the app starts: reviews that came due while it was off start after that, and the rows count down to it.

**Explanations** (see [Explain](#explain)):

- **Explain model**: as **Review model**, from what Copilot offers: **Copilot default** (the model set in Copilot CLI), **Auto**, or one model. Picking another one than the reviews' gives a second opinion rather than the reviewer checking itself.
- **Thinking effort**: None to Max (`--reasoning-effort`); Medium by default.
- **Context window**: **Standard** by default; an explanation rarely needs **Long context**, which is priced higher.

The author lists take GitHub logins (case doesn't matter, `@` and `[bot]` are optional). They don't apply to Reviewed: a PR you reviewed stays there whoever wrote it.

## Buttons

- **Review**: starts a Copilot review (see below). The button follows it:
  - **Reviewing…** (orange): Copilot is at work. The row shows for how long and the AI credits (AIC) used so far. Click to stop it.
  - **Ready to comment** (green): click to see the comments, then push them.
  - **Explaining…** or **Re-checking…** (orange): Copilot explains a comment, or re-checks one, e.g. with the automation on. From the second round of a comment on, it says which: **Re-checking (2)…**. Click to open the comments.
  - The row says **new commits** (amber) when the PR got commits after the review started: pushing puts the comments on the reviewed commit, where GitHub marks the ones on changed lines as outdated, and approving asks about the latest commit. Discard the review and review again to cover them.
  - **Approve** (blue): Copilot found nothing worth a comment; the row says **0 comments**. Click to approve the commit it reviewed, after asking; it reads **Approving…** (orange) meanwhile. Click the row to see the summary and the AI credits used first. On a PR back from Reviewed, which has an **Approve** of its own, it reads **No comments** and opens the review window.
  - **Review failed** (red): click to see why, and retry.
- **Ignore**: moves the PR to Ignored.
- **Remove**: on a PR added with **Review a PR…**, or one whose author the list in use leaves out, in place of **Ignore** (after **Approve** on one back from Reviewed). Stops listing it (the second kind shows up in **Ignored** once its author is back on the list); when it has a Copilot review, it asks first; a running one is stopped and a finished one moves to **Past reviews…**, without pushing anything.
- **Approve**: on a PR back from Reviewed, in place of **Ignore**. Approves its latest commit, after asking; it reads **Approving…** (orange) meanwhile. A Copilot review of the PR that has comments, or is still running, stays.
- **↗**: opens the PR in the browser.
- Click anywhere else on a PR row to open its finished review's window, else its latest past review, or the PR in the browser if it has neither.

Starting a review and **Ignore** keep the menu open, so you can work through the list. Buttons that show a dialog or a window close it.

A PR moves to Reviewed once a review of yours is on GitHub, e.g. after pushing the comments.

## Copilot reviews

<img src="screenshots/review.png" width="1240" alt="Review window">

**Review** gathers the PR's description, linked issues, diff, existing comments and your own earlier comments into a review folder, checks out the PR's head commit there, and runs [Copilot CLI](https://docs.github.com/copilot/how-tos/copilot-cli) headless (`copilot -p`) in that folder. The prompt is in [`copilot/review-prompt.md`](copilot/review-prompt.md). It has six subagents, in [`copilot/.github/agents/`](copilot/.github/agents/), check the PR in parallel:

- `prr-acceptance`: are the acceptance criteria (in the description or a linked issue) met?
- `prr-docs`: does the change follow the repo's markdown docs (READMEs, `AGENTS.md`, `docs/`, Copilot instructions…) and its own review guidelines, read from the base branch, and update the docs where it should? A doc rewrite that drops a requirement is a `MUST-FIX`. It measures a limit a doc sets (lines, characters, file size) and flags only a measured breach, never an estimate.
- `prr-code`: is it technically correct, secure and backwards compatible? Does a bug fix address the cause, not a symptom?
- `prr-tests`: is the behaviour it changes covered by meaningful tests? It flags a gap only when it could hide a real problem (a user-visible regression, a bug coming back, corrupted state, security, error handling), and wants a regression test for a bug fix.
- `prr-simplicity`: does it add complexity that could go without changing behaviour: dead code, pass-through wrappers, options nobody uses, defensive checks the nearby code doesn't need? Its findings are `CONSIDER`s.
- `prr-conventions`: does it follow the conventions the repo already uses in that area (how the other endpoints handle errors, how similar components or services are built, naming, patterns, tests)? These are inferred from examples, so its findings are always `QUESTION`s that name the examples and ask whether the difference is intended.

Each one gets the same one-line task, word for word, so how much it checks doesn't depend on how Copilot phrased it that time. Each opens every file the PR changes in the checkout and replies with a `checked` list: what it looked at in each file, or why the file is outside its check. Copilot compares that list with the changed files, and runs a check that skipped some once more on just those. The checks report every real finding, however small; only the merge decides what's worth a comment.

Copilot merges their findings, keeping the wording of the subagent the finding belongs to and noting every subagent that found it (the review window lists them all, each in its colour), and drops the ones an existing comment already makes, whoever wrote it. It keeps the small ones too: none is dropped for being minor, or because there are other comments already. It also looks across them: when a finding is about a pattern, it checks the rest of the diff for the same problem and names the other places in that comment, so a slip isn't flagged in one file and passed in another. When two findings contradict each other (one asks to remove a helper, another to test it), it keeps the one the code supports, or asks the author in one `QUESTION` when it can't tell. When a subagent couldn't check something the author has to act on, e.g. a linked issue it couldn't read, it adds a `QUESTION` saying so. Subagents unticked under **Subagents** in **Settings…** don't run.

On a PR where you started a review thread or posted a comment with a level, `prr-followup` (**Follow-up**) runs with them. It gets your earlier comments: each review thread you started, with its replies and whether it's resolved, and each comment in your reviews' texts. For each one, it finds the code it was about at the PR's head (its line has usually moved) and checks whether the code now does what you asked, as carefully as a new finding: a reply saying "done" or a resolved thread isn't evidence. Its verdict is `addressed`, `partly`, `not-addressed`, `pushed-back` (the code is unchanged and the author explained why; whether they're right is yours to judge), `gone` (the code was removed) or `no-request` (e.g. a review's summary). When a resolved thread's comment isn't fixed, it also reports a finding that raises it again, as nobody looks at a resolved thread: the app posts it as a reply in that thread, "Still not fixed: …", and unresolves the thread, rather than as a new comment. A thread resolved without a reply isn't the author declining the comment, at any level: the follow-up, Verification, the re-check and the explanation are all told so, and judge only whether the problem is still in the code. An open thread is still in front of the author, so it's only listed. The merge treats your comments in resolved threads differently from other existing comments: they don't count as already made, and another check's finding of the same problem merges into the follow-up. Its instructions are in [`copilot/.github/agents/prr-followup.agent.md`](copilot/.github/agents/prr-followup.agent.md).

Then `prr-verify` (**Verification**), checks the merged findings against the code at the PR's head, not against their own reasoning. Is the problem real (it traces whether the case can happen)? Is it in what the PR changes? Does the suggested fix solve it, compile, use real props and APIs in the versions the repo has, and break no other caller? Is the level justified? It judges only whether a finding holds, never whether it's worth posting: a small real problem is kept, at a lower level if need be. Each finding gets a verdict:

- `confirmed`: kept as it is.
- `corrected`: the problem is real but the fix, the level or the wording wasn't; its corrected version replaces it.
- `question`: it can't be told from the code; it becomes a `QUESTION` to the author.
- `rejected`: wrong, not in the PR, or already on it (a follow-up of a resolved comment of yours doesn't count as already on it); left out, and listed under **Dropped in verification** in the review window, with the reason.

The review window marks each comment "verified", "corrected in verification" or "made a question in verification", and shows the verifier's reason under it. The app enforces the sign-off too: when a review ran with Verification on, a comment Copilot wrote without a verdict is held back with the dropped ones, so nothing reaches you unchecked. Its instructions are in [`copilot/.github/agents/prr-verify.agent.md`](copilot/.github/agents/prr-verify.agent.md); with it unticked, its step is left out of the prompt and the comments come as the checks wrote them.

Each comment has a level, and they're listed in this order: `MUST-FIX` (blocks the merge), `SHOULD-FIX` (breaks the repo's guidelines), `QUESTION` (needs the author's answer), `CONSIDER` (an improvement), `NITPICK` (style, only when a repo doc backs it). Comments are posted in the format of the sb-fe-mfe review guidelines, with the domain after the level: the checks that found the comment, in their Settings names. A comment without a known check, e.g. one written by the orchestrator itself, has no domain.

```markdown
**[SHOULD-FIX]** (Technical correctness) Brief description

Details and reasoning.

**Suggestion:** …

**Reference:** …
```

Copilot only states a problem or suggests a fix when it's confident: it checked it in the code or the docs. When it's unsure, and always when the acceptance criteria, the repo's markdown docs and the code don't agree, it asks a `QUESTION` so the author investigates; a possible fix goes in the question, not in a **Suggestion:**.

When a repo's docs ask for the architects' or the tech lead's agreement on something, Copilot asks the author whether they have it. With the repo's admins set (**Admins…** in **Settings…**), it knows who they are: when the author is one, it asks in one sentence whether the change is deliberate instead; when one of them approved the PR or agreed in a comment, it doesn't ask. Reviews of PRs in repos you don't track have no admins.

A row with a finished review says how many comments are must-fix.

The review window (**Ready to comment**, or a click on the row) lists the summary, what became of your earlier comments, the comments to push, and the AI credits used by each agent of the review. Once comments were explained or re-checked, it adds what those cost, e.g. "Explanations (6)" and "Re-checks (2)", each run counted, also the earlier rounds and the explanations replaced by **Explain again**, then the total. The subtitle and the menu row show that total, with what running ones have spent so far. The numbers come from each Copilot session's log, `~/.copilot/session-state/<session>/events.jsonl`; reviews from before this count only each comment's latest explanation and re-check. Under a comment on a line is the code around it: the PR's diff from `context/diff.patch`, or, for a line outside the diff, the file at the reviewed commit from the repo's clone. Each comment, and the summary, has a checkbox. The comments start ticked and the summary unticked; **Push** posts the ticked ones as one review, and its title says what that is ("Push 3 + summary"). A ticked summary becomes the review's text; comments on lines outside the diff go there too, and the rest sit on their lines. Right before posting, the app checks the PR again and leaves out comments that someone has meanwhile posted. When there's nothing to push, there's no Push button. Return pushes too, unless you're typing in a comment being edited. The arrow at the right of **Push** has **Push 3 comments and approve**: the ticked comments and the approval go as one review on the reviewed commit, so the author gets one notification, and the PR moves to Approved. If the PR got new commits since the review, it asks first; then the comments go on the reviewed commit, where their lines are, and the approval on the latest commit. **Approve** approves the PR at the commit Copilot reviewed, with or without comments to push: when there are some, it asks first, and they stay in the window to push or discard. If the PR got new commits since the review (the window and the row say so), GitHub won't take an approval of the reviewed commit; **Approve** then asks whether to approve the latest commit anyway, or you can discard the review and review it again. **Edit**, at the right of a comment, turns it into fields: its level, its title, and its text as the Markdown that gets posted. The summary's **Edit** shows only when it can be pushed. **Save** keeps the change in the review's `result.json`, so it lasts until you push or discard the review; **Cancel** drops it. File and line stay as Copilot set them. While a comment is open for editing, **Push** is greyed out. **Discard review** drops the comments without pushing them (they stay readable in **Past reviews…**), and **Copilot session** opens the transcript. **Open on GitHub ↗**, next to the PR's title, opens the PR in the browser.

Copilot only reads and reports; the app posts the comments, after you've seen them. Because the PR's description and comments are written by others, Copilot runs with an allowlist instead of `--allow-all-tools`:

- shell commands: `git diff`, `git log`, `git show`, `git blame`, `git status`, `cd`, `pwd`, `ls`, `cat`, `head`, `tail`, `wc`, `grep`, `diff`. Not `git grep` or `rg`, which can run a program of the caller's choice (`-O`, `--pre`), nor `sort` or `uniq`, which can write files: Copilot searches with its own grep and glob tools
- writing only its result file
- `--sandbox` (shell commands run in macOS's `sandbox-exec`, and can write only in the review folder, the copy of the agents and the user's temp folder), no network (`--deny-tool=url`), no GitHub MCP server, and `gh`, `curl`, `wget`, `git push` and `git fetch` denied
- the agents and prompts are copied into the run's folder for each run, and `--add-dir` gets the copy: a run that rewrites them changes only its own. Instruction files a run could leave in the review folder for the next one there (`AGENTS.md`, `.github/`, `.claude/`, …) are deleted before each run
- Jira only through the Atlassian MCP server from `~/.copilot/mcp-config.json`, if there is one: `getJiraIssue` and `getAccessibleAtlassianResources` allowed, its tools that write denied by name. The other servers in that file are turned off with `--disable-mcp-server`
- the working directory is the review folder, not the PR's checkout, so Copilot doesn't load instructions, agents or hooks that the PR adds
- git runs with `safe.bareRepository=explicit` and `core.fsmonitor=false` from the environment, and a folder in the PR that git would take for a repository of its own loses its `HEAD` in the checkout: such a folder's config could otherwise run a program on `git status` or `git diff`
- the app removes symlinks a run could leave where it writes next (a re-check's or an explanation's folder, its log, the copy of the agents), rather than following them out of the review folder, and posts a follow-up only in a thread you started
- the app, not Copilot, decides which earlier thread a comment replies in, and puts any @-mention it posts in code
- no symlinks in the checkout: one the PR adds becomes a file holding its target, so it can't point outside the review folder

Setup: install Copilot CLI (`brew install copilot-cli`) and sign in once with `copilot login`. Optional key in `config.json`:

- `"copilot_max_ai_credits"`: a cap per review (at least 30), passed as `--max-ai-credits`. A review that reaches it stops without a result: the failed review says so. One below 30 caps at 30; one that isn't a number makes the config invalid, which the status line says.

Reviews keep running when the app quits, and the app picks them up when it starts again. Only one instance runs at a time: a second one quits with a notification, since both would start the same automatic reviews and delete each other's results. A finished review whose files are gone shows as **Review failed**.

### Explain

<img src="screenshots/explain.png" width="1240" alt="Review window with an explanation">

**Explain**, on a comment in the review window, has Copilot explain it for someone still learning: what's wrong, why it matters, how the suggested fix works, and why a component, library or pattern was suggested, with where the repo already uses it. When it thinks the comment is wrong or overstated, it says so first.

The review window always has the explanation pane at the right, and opens in the middle of the screen. Click a comment, anywhere in its row (dragging over text to copy it doesn't count), or its **→ Explain** link: the pane shows its explanation, with the model, effort, time it took and AI credits it used, and the comment is tinted. The first click starts one. Its trail says **Explaining…** while Copilot works (a minute or so; **Stop** in the pane stops it); meanwhile you can look at other comments. The explanation is kept with the review, also across restarts, and afterwards in **Past reviews…**. When you edit the comment afterwards, the pane says so; **Explain again** explains the new text. Several comments can be explained at once: **Explain all**, at the top right of the pane, starts one for every comment that was never explained, failed, was edited since, or has no verdict, and skips the ones being explained and the current ones. Its title counts them, e.g. **Explain all (3)**, and it's greyed out when there are none. Each runs as its own Copilot session, all at once, each on its own AI credits.

The explainer ends with a verdict on the comment, from what it found in the code, shown in the comment's trail, in the row and in the pane:

- green **Explainer agrees**: the problem is real and the fix works
- amber **Explainer: partly correct**: the problem is real, but the comment is overstated (it claims more than the code shows, or its level is too high), or the fix or part of the reasoning isn't right
- red **Explainer: incorrect**: the problem isn't real, or the fix would make things worse
- grey **Explainer: no verdict**: it didn't end with one, e.g. an explanation from before verdicts; **Explain again** gets one

For an amber or red verdict, the explainer starts with its **Concern**: in a sentence or two, what's wrong with the comment and what would be right instead (a narrower comment, another fix, or skipping it). It shows in the verdict's colour under the comment's trail, so you see the reason without opening the explanation, and at the top of the pane, highlighted. An amber or red verdict unticks the comment, once: tick it again to push it anyway. A green verdict on a comment unticked that way, e.g. once a re-check corrected it and you explained it again, ticks it again, unless you changed its tick yourself meanwhile.

The trail is the loop that settles a comment: Copilot wrote it, the explainer explains it, and while it disagrees, Copilot re-checks it and the explainer explains it again. Each step that finished is in it, in order, with your edits ("you edited it"); a long one keeps the first and the latest steps. The pane shows it whole; under a comment in the list, only its latest step and its end, and only **✓ both agree** once that's where it ends. Its end says who has the comment now:

- **⟳ Explaining…** or **⟳ Copilot re-checking…**, in blue: wait
- **your turn**, in orange: the next step is a link at the right of the trail, and the button at the bottom right of the pane: **Explain** a comment never explained; **Re-check with Copilot** when the explainer disagrees, with the round from the second one on; **Explain again** once Copilot kept the comment (the explainer answers its reason), corrected it, or you edited it, and after a failure
- **✓ both agree**, in green: the explainer agrees with the comment as Copilot left it; **✓ Explainer agrees with your edit** when you wrote the text it agreed with
- a comment Copilot dropped ends with **Copilot dropped it**

At the top of the pane, a box in the same colour says it in a sentence: who's at work and for how long, with the AI credits so far, or what to do and why, e.g. "Your turn: Copilot kept the comment: have the explainer answer its reason. Click Explain again." The buttons under the pane follow it: the next step at the right; while the explainer or the re-check is at work, which, greyed out, with **Stop** at the left for the explainer. **Explain again** at the left starts over at any time, except while Copilot re-checks the comment, since its verdict may change it. For the same reason the comment has no **Edit** then, and a re-check doesn't start while you're editing the comment: save or cancel first.

The window's subtitle counts the comments: "2 waiting for you · 1 running · 3 agreed". Past reviews show the trails too, without the next step.

**Re-check with Copilot**, on the trail or in the pane of an amber or red comment, sends the comment and its explanation back to Copilot's `prr-verify` subagent, with the prompt in [`copilot/recheck-prompt.md`](copilot/recheck-prompt.md). It checks each of the explainer's concerns against the code and gives its verdict, which is applied to the comment:

- confirmed: the comment stays; its trail adds "Copilot kept it"
- corrected or made a question: the comment is replaced by Copilot's version, which you can explain again
- rejected: the comment is dropped, and listed under **Dropped in verification** with the reason

Copilot gets the explainer's Concern and version of the comment along with the explanation. The pane says what it did and why, and the AI credits it used: on top, above the explanation it answered, until the comment is explained again. Once Copilot has kept a comment, **Explain again** gives the explainer the Concern and the re-check's reason, so it checks both against the code and either concedes or says which claim fails, instead of starting over. Not once you've edited the comment: Copilot didn't keep that text. A re-check runs locked down as reviews are, on the review's model, effort and context, and counts in the monthly budget and the statistics (as its own `recheck` event, not as a review round). It isn't possible while the budget is used up.

With an amber verdict, the explainer also writes the comment as it would post it, if it wouldn't skip it: **Explainer's version**, in blue under the Concern. It doesn't replace the comment. A re-check gives it to Copilot as a proposal, to check against the code and use what holds up if it corrects the comment; it may still keep or drop the comment. If you and Copilot still disagree, **Edit** the comment yourself and explain it again, or leave it unticked to skip it. An explanation from before this feature has no version: **Explain again** gets one.

It runs Copilot CLI with the prompt in [`copilot/explain-prompt.md`](copilot/explain-prompt.md), in the review folder, on the Explanations model, effort and context: it reads the PR's description and diff, a checkout of the reviewed commit (made again from the repo's clone, and removed when the explanations are done), and the review's transcript, to see why it suggested something. Its answer is its last message, in `explain/<comment id>/copilot.log` in the review folder. It runs locked down as reviews and re-checks do (see [Copilot reviews](#copilot-reviews)), with less: no subagents, and no file it may write.

Each explanation counts in the monthly budget and the statistics, as its own `explain` event (under **Explanations** in the credits per agent), not as a review round; a stopped one counts with what it had used by then. None starts while the budget is used up: the pane says so.

## Past reviews

When a finished review ends, whether its comments were pushed, the PR was approved, the review was discarded or the PR was merged or closed, the app writes what it said to one JSON file in `past-reviews/` next to the config, then deletes its folder as before: the summary, the comments as they were last edited, what verification dropped, the explanations that were done, the re-checks' outcomes, the code each comment is about, the AI credits, and what was pushed. A file is usually tens of kilobytes, and nothing removes them; delete one to forget that review. A review that was stopped or failed has nothing to keep, and neither does an explanation still running when the review ends.

**Past reviews…** opens the list; a PR reviewed twice has a row per review. A click on the PR's row in the menu opens the latest one; the earlier ones are in the list. The window that opens from it has no buttons that act on the PR, and can't start an explanation: it shows only what was kept. The Copilot transcript isn't kept: it stays in `~/.copilot/session-state/<session>/`.

## Statistics

<img src="screenshots/stats.png" width="720" alt="Review statistics window">

**Review statistics…** opens a dashboard: the AI credits spent today, this week (from Monday), this month and in all, with a bar that shows how much of the monthly budget is used (amber from 80%, red when it's used up); the credits per day for the last 30 days (hover a day for its numbers); the credits per agent, to see which check costs most, and per model, this month or in the period whose tile you click (it gets a blue outline, and the per-day chart dims the days before it); and every PR reviewed in that period with its review rounds: when, the model with its effort and context, the AI credits and tokens, the comments, the explanations and re-checks that followed with what they cost (e.g. "6 explanations (4.2 AIC), 2 re-checks (5.0 AIC)"), and whether they were pushed, the PR approved, or the review discarded or stopped. A PR's credits include its explanations and re-checks. Running reviews count with what they've spent so far.

**Model** at the bottom shows only the reviews that used one model, whole (a review on Auto can use several), with the pushes and approvals that followed them. The budget bar and running reviews show only with **All models**. Reviews stopped before they finished are listed under the model they were started with.

The menu item's subtitle sums it up, e.g. "Today 47.0 · this week 92.1 · this month 144.9 of 250 AIC (58%)". The percentage is green, amber from 80% of the budget (with a ⚠︎ in front), and the line says "Over budget" in red once it's used up.

Every review is logged to `history.jsonl` next to the config when it ends, and so is what you do with it. A stopped review counts with the AI credits it had used by then.

## How it works

- Polls every 15 minutes by default (**Check for PRs every** in **Settings…**), every 2 minutes after an error. Each repo is one GraphQL request per 50 open PRs. A repo that can't be read shows its error and keeps the PRs it had; the others are still checked.
- When `config.json` can't be read (e.g. a typo in a hand edit), the menu's status line says why, and **Settings…** changes nothing until it's fixed, so nothing takes effect that wouldn't be saved. When there's no `config.json` at start, nothing is tidied away: reviews, ignored PRs and clones stay.
- The token comes from the GitHub CLI (`gh auth token`), so run `gh auth login` once. The token is never stored.
- `~/Library/Application Support/menubar-pr-reviewer/` holds `config.json` (repos and their admins, check interval, author lists, budget, automation, review and explanation options), `state.json` (the PRs already seen or ignored, and the Copilot reviews) and `history.jsonl` (the reviews' log). The app reloads the config within a second when it changes on disk.
- Reviews work in `reviews/` next to them. Each repo is cloned once into `clones/` (the first review of a repo takes longer), and each review gets a quick, hardlinked clone of it in its folder. The clone of a repo that's no longer tracked or reviewed is deleted when the app starts. A review's checkout is removed when Copilot is done, and the rest when it's pushed or discarded, or the PR is closed. Explanations go in its `explain/` folder. What a finished review said stays in `past-reviews/`.

## Usage

- **Review a PR…**: review a PR that isn't listed with a **Review** button. Paste its URL or `owner/repo#123`.
- **Settings…**: tracked repos and everything else above.
- Click a repo that can't be read to open it on GitHub.
- **Refresh now**.

### From the command line

Edits the config, also while the app is running. Each command below is an example: change the repo, logins or numbers before you run it.

Track a repo, by its URL or as `owner/repo`:

```sh
.venv/bin/python pr_reviewer.py add https://github.com/owner/repo
```

Stop tracking repos. This deletes their Copilot reviews, without asking as **Settings…** does; when the app isn't running, it deletes them on its next start:

```sh
.venv/bin/python pr_reviewer.py remove owner/repo other/repo
```

Add logins to the allow list (without logins, it shows the list), or remove one from the block list:

```sh
.venv/bin/python pr_reviewer.py allow alice bob
```

```sh
.venv/bin/python pr_reviewer.py block --remove renovate
```

Pick the author list in use (`none`, `allow` or `block`):

```sh
.venv/bin/python pr_reviewer.py filter block
```

Set a repo's admins:

```sh
.venv/bin/python pr_reviewer.py admins owner/repo alice bob
```

Set the monthly budget. Without a number, it shows the budget; `--off` removes it:

```sh
.venv/bin/python pr_reviewer.py budget 500
```

Show the tracked repos and the author lists:

```sh
.venv/bin/python pr_reviewer.py list
```

Show the AI credits spent and the reviewed PRs; add `--model` and a model id for only the reviews that used it:

```sh
.venv/bin/python pr_reviewer.py stats
```

Show every command and its parameters:

```sh
.venv/bin/python pr_reviewer.py help
```

## Setup

Needs macOS 14 or later (for the second line in menu items).

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Tests

The logic is covered by tests: which group a PR is in and when it moves, automation, reading Copilot's results and credits, starting and reading explanations, what gets posted, the history and statistics, the settings, the config and the command line. They run on scratch folders, with GitHub and Copilot stubbed, in under a second. The menus and windows aren't; check those by hand.

```sh
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests
```

## Run

```sh
.venv/bin/python pr_reviewer.py
```

To keep it running after the terminal is closed, start it with `nohup` as described in [menubar-pr-watchlist](../menubar-pr-watchlist/README.md#run-without-keeping-a-terminal-open):

```sh
nohup .venv/bin/python pr_reviewer.py >/dev/null 2>&1 & disown
```

Stop it with **Quit** in its menu.
