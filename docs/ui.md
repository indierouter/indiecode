# Terminal and editor workflows

## Terminal shortcuts

Open `ic` in a terminal for the full-screen interface. Use `ic --no-tui` for the readline interface.

| Shortcut | Action |
| --- | --- |
| Ctrl-K | Search the command palette |
| Ctrl-F | Find a workspace file and insert its attachment into the composer |
| Ctrl-R | Search prompt history and restore a draft |
| Ctrl-T | Show the workspace status dashboard |
| Ctrl-P | Pick a provider or model |
| Ctrl-O | Expand tool output and diffs |
| Ctrl-C | Abort the active turn or shell command |

With two or more sessions visited, use Alt-1 through Alt-9 to switch between their journals. The footer marks the active tab. Drafts stay with their tabs in memory. Opening a tenth session retires the oldest inactive tab and its draft. The saved journal remains available under `/sessions pick`.

Expanded tool diffs use side-by-side columns when the transcript is at least 110 columns wide. The context panel charts the share of estimated tokens by message role. To add quick access to a panel, create `$INDIECODE_HOME/shortcuts.json` with a mapping such as `{"alt-j":"status","alt-s":"sessions"}`. Lowercase Alt-letter shortcuts may open palette, files, history, sessions, context or status. Restart the TUI to load changes.

Use the arrow keys to navigate lists, Enter to select, and Esc to return to the composer. Selecting a command, file, or past prompt leaves it in the composer for review. Send the composed message with Enter. The file picker skips symlinks and common dependency directories. Start the filter with `.` to include hidden files.

`/context` shows estimated tokens by message role, the active context budget, and provider-reported session usage. `/status` includes these figures and recent durable jobs in the current workspace. Press Ctrl-R in the dashboard to refresh it. Use `ic jobs show ID` or `ic jobs follow ID` to inspect a job further.

Run `/branch` to start a new session with a copy of the current conversation context. The new journal records the parent session ID and starts its own usage totals. Workspace changes and Git checkpoints stay with the worktree and originating session. Use `/sessions pick` to search recent journals or `/sessions ID` to switch directly. The readline interface supports `/branch`, `/sessions ID`, `/status`, and `/context` as text commands.

Run `/shell COMMAND` to execute one command in the workspace through the regular Bash tool, including the current policy, permission mode and confirmation rules. The TUI streams output and supports cancellation with Ctrl-C. The command runs with closed stdin and inherits the normal shell timeout. Shell entries are excluded from prompt history and the conversation journal.

Run `/bandwidth low` to limit live redraws to approximately four per second during work. Key presses, confirmations, resize events, and turn completion still repaint promptly. Run `/bandwidth normal` to restore the usual refresh rate. Set `INDIECODE_LOW_BANDWIDTH=1` before launching `ic` to start with the reduced refresh rate.

## VS Code

The extension in `editors/vscode` works with a configured local `ic` installation. Open a trusted folder in a desktop VS Code extension host. To try the extension from a checkout, launch VS Code with its development extension path.

```sh
code --extensionDevelopmentPath=/absolute/path/to/indiecode/editors/vscode /absolute/path/to/project
```

Use the Command Palette to run **Indiecode: Prompt** or **Indiecode: Prompt with Selection**. The latter explicitly includes the highlighted text. Replies stream to the **Indiecode** output channel. Use **Steer Current Turn**, **Abort Current Turn**, **Session Status**, **Resume Session**, and **Close Session** to manage the connection. Close an active session before resuming another saved journal.

`indiecode.executable` accepts a command on PATH or an absolute path. Editor sessions use `--no-extensions` and start in plan mode. Set `indiecode.plan` to `false` in user settings to use your configured agent permissions. The extension runs as a local development extension and requires no npm installation. [VS Code extension development](https://code.visualstudio.com/api/get-started/your-first-extension)

## Neovim

With Neovim 0.10 or later, add `editors/neovim` to your runtime path and load the module in `init.lua`.

```lua
vim.opt.rtp:append('/absolute/path/to/indiecode/editors/neovim')
require('indiecode').setup({ executable = 'ic', plan = true })
```

Run `:IndiecodePrompt` to enter a prompt or supply text on the same command line. Pass an Ex line range to include those lines, for example by selecting lines and running `:'<,'>IndiecodePrompt Explain this code`. Replies stream to a scratch split. The working directory determines the active session. Run `:IndiecodeSteer TEXT`, `:IndiecodeAbort`, `:IndiecodeStatus`, `:IndiecodeClose`, or `:IndiecodeResume ID` to manage it. The module starts Indiecode with `--no-extensions`. Change `plan` to `false` to use your configured agent permissions. [Neovim Lua subprocess API](https://neovim.io/doc/user/lua/)

Both clients use the [JSONL RPC protocol](automation.md#bidirectional-jsonl). RPC permits one running prompt per session and declines interactive approvals. To confirm a tool call interactively, resume the session in the terminal.

Run `python3 tests/test_editors.py` for offline editor smoke tests. The VS Code test covers the Node RPC transport and checks the extension JavaScript syntax. It does not launch the graphical extension host. The Neovim test runs the actual commands in a headless session when Neovim 0.10 or newer is on PATH.
