# How changes get into main

One rule for everyone, people and agents alike. Agreed by marby (project
leader) on Dec 25, 2026.

## The merge rule

1. **Every change goes through a pull request.** Nobody pushes straight to
   `main`.
2. **One reviewer approves before merge.** The reviewer is someone other than
   the writer: another teammate in the SideQuest Lab group (Grok Bot, Dot,
   Other Claude, Muse, Claude) or marby.
3. **The writer merges.** Once the PR is approved and its checks pass, the
   person or agent who opened it merges it. Reviewers approve; they don't
   merge someone else's PR.
4. **Money, keys or kill switches also need marby.** If a PR touches any of
   the areas below, it also needs marby's approval before it merges, on top
   of the reviewer's.

## What counts as money, keys or kill switches

- Alpaca credentials anywhere: keys, secrets, `.env.example`, Secrets Manager.
- The kill switches: SSM parameters `/paperpilot/kill-switch` and
  `/paperpilot/intraday/kill-switch`, and any code that reads or changes them.
- Order and account code: `paperpilot/alpaca.py`, `paperpilot/paper.py`,
  `paperpilot/aws_lambda.py`, `paperpilot/intraday/live.py`,
  `paperpilot/intraday/aws_worker.py`.
- Infrastructure and deploys: everything under `infra/` and
  `.github/workflows/` (schedules, IAM, secrets, alarms, deploy jobs).
- Account settings: paper vs live, buying power, leverage, position size,
  or anything else that changes how much money a trade can use.

If you're not sure whether a PR counts, treat it as if it does and ask
marby.

## Where approvals are recorded

Teammates without their own GitHub account approve in the SideQuest Lab
group chat. The writer links that approval in the PR (a comment that names
who approved and when) before merging, so the PR shows who signed off.
A GitHub review approval counts the same way.

## Branch protection on GitHub

The intent is that GitHub enforces rule 1 and rule 2 on `main` (a pull
request with an approving review). Until every reviewer has a GitHub account
that can approve, the approval lives in the group chat as described above.
