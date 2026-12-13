# Rewinding files and conversation

Run `/rewind list` in the TUI or readline REPL. Checkpoints marked `[--full]` can restore both the working tree and the conversation. Use `/rewind --full N` with the number from that list, or `/rewind --full` for the latest available paired checkpoint. Confirm the prompt to proceed.

The active session returns to the conversation immediately before the selected turn’s user message. Later messages and compaction summaries from those turns are removed from the active journal. You can continue in the same session or reopen it with `ic --resume ID`.

Git restores files captured by the checkpoint. Files added later stay in place. The Git index, branch, and stash are left intact. Checkpoints cover regular files and symlinks in the Git snapshot. Ignored files and submodule contents are outside that snapshot. Usage totals and the CodeMode store carry forward in the active session.

Each confirmed rewind saves the previous conversation as a separate session and takes a Git safety checkpoint before restoring files. The command prints the backup session ID and Git ref. Use `ic --resume BACKUP_ID` to reopen the previous conversation. In the original session, find the printed safety ref with `/rewind list`, then use `/rewind N` to restore the backed-up files. Both backups follow the usual session and checkpoint retention rules.

Checkpoints created before conversation boundaries were recorded, and checkpoints from discarded turns or recovery snapshots, remain available for Git-only rewind while their refs are retained. A full rewind requires a paired checkpoint in the current working tree and enabled Git checkpoints. Plan mode skips checkpoint creation. Use `/rewind N hard` separately if you want to delete files added after a checkpoint.
