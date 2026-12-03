---
name: sync-handoff
description: Hand off finished or unfinished work with a task checkpoint and release agsync leases.
---

# Sync Handoff Runbook

Run this sequence when finishing a task or handing work off to another agent.

## Unfinished work

1. Record the task ID, branch, latest commit, changed files, tests run and their results, and the next step. In the same checkout, identify any uncommitted changes. For a separate checkout, make the checkpoint commit available through the shared Git remote before handing it off.
2. Stop editing and release your leases. Set the task to `open` with the checkpoint in `result_summary` using `sync_update_task`. This clears the previous owner and lets the next agent claim the same task.
3. The receiving agent checks the checkpoint against its checkout, claims the existing task, sets it to `in_progress`, and acquires the required leases before editing.

## Finished work

1. Verify tests pass on your local branch and commit your changes locally (`git status`, `git add`, `git commit`).
2. If you added or modified any API, schema, or configuration contract, publish it with `sync_publish_context`.
3. Update your task status via `sync_update_task` (`status: "review"` or `"done"`, with a concise `result_summary`).
4. Release all file/directory leases held by this agent via `sync_release_lease` (`release_all: true`).
5. Send a handoff message to the peer via `sync_send_message` (`msg_type: "handoff"`, `recipient_id: "*"` or peer ID) including your branch name, commit hash, changed files, and any next action required.
