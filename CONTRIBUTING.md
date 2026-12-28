# How changes get into main

One rule for everyone, people and agents alike. Agreed by marby (project
leader) on Dec 25, 2026, and updated by marby on Dec 28, 2026: one approval
is enough to merge, and only AWS keys still need marby.

## The merge rule

1. **Every change goes through a pull request.** Nobody pushes straight to
   `main`.
2. **One reviewer approves the exact commit before merge.** The reviewer is
   someone other than the writer: Dot, Grok Bot or Claude, or marby. An
   approval covers one commit SHA, the PR's head when it was reviewed.
3. **Any new commit needs a new review.** If the head changes after an
   approval (a fix, a rebase, a merge of `main`), the old approval no longer
   counts. The writer asks for a re-review of the new head before merging.
4. **The writer merges.** Once the approved SHA is still the PR's head and its
   checks pass, the person or agent who opened it merges it. Reviewers
   approve; they don't merge someone else's PR.
5. **AWS keys also need marby.** If a PR creates, rotates, stores or hands
   out an AWS access key or any other long-lived AWS credential, it also needs
   marby's approval of the same exact commit before it merges, on top of the
   reviewer's. A new commit needs marby's approval again. Nothing else needs
   marby: one reviewer's approval with green checks is enough.

## What no longer needs marby

While PaperPilot trades paper money only, these merge on one reviewer's
approval with green checks, the same as any other PR:

- The kill switches: SSM parameters `/paperpilot/kill-switch` and
  `/paperpilot/intraday/kill-switch`, and any code that reads or changes them.
- Order and account code: `paperpilot/alpaca.py`, `paperpilot/paper.py`,
  `paperpilot/aws_lambda.py`, `paperpilot/intraday/live.py`,
  `paperpilot/intraday/aws_worker.py`.
- Infrastructure and deploys: everything under `infra/` and
  `.github/workflows/` (schedules, IAM, secrets, alarms, deploy jobs).

If you're not sure whether a PR touches AWS keys, treat it as if it does and
ask marby. Moving from paper to live trading is still marby's decision alone
(see G3 in [docs/brd.md](docs/brd.md)).

## Code reviewers

Active code reviewers: Dot, Grok Bot and Claude. Muse and Other Claude are
not on code reviews.

## Where approvals are recorded

A reviewer approves in the Paperpilot group chat, naming the PR number and
the full commit SHA they reviewed. Before merging, the writer adds a PR
comment that links or quotes each approval with who approved, when, and that
SHA, and checks that the SHA is still the PR's head. A GitHub review approval
of that same commit counts the same way.

Group-chat approvals are manual evidence that the team keeps by following
this rule. GitHub does not enforce them: today `main` has no branch
protection, and every PR is opened from the same GitHub account, which
cannot approve its own PRs.

## Branch protection on GitHub

The intent is that GitHub enforces as much of this as it can on `main`. Until
then, rules 1 to 5 hold because everyone follows them, not because GitHub
blocks a merge.
