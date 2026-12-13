# Developer tools

`ic lsp`, `ic repo`, and `ic diff` work locally without a model or provider credentials. Put `--cwd DIR` before the action to select a workspace.

## Language server queries

Install a language server appropriate for the project, then pass its executable explicitly. Use `--server-arg=ARG` once for each additional argument and `--language ID` to override the language inferred from the file extension.

```sh
ic lsp --server clangd definition src/main.cpp 42 17
ic lsp --server clangd type-definition src/main.cpp 42 17
ic lsp --server clangd references src/main.cpp 42 17
ic lsp --server clangd hover src/main.cpp 42 17
ic lsp --server clangd diagnostics src/main.cpp
ic lsp --server clangd symbols src/main.cpp
ic lsp --server clangd rename src/main.cpp 42 17 new_name
ic lsp --server clangd --server-arg=--background-index=false symbols src/main.cpp
```

Use one-based line and column numbers. Columns count Unicode code points, including each tab as one character. The JSON response includes the document URI, the server's position encoding, and the protocol result. Positions inside the result use the server's zero-based LSP coordinates. Rename prints the proposed workspace edit for review.

Each query starts a fresh server and opens a UTF-8 file inside the workspace. `--timeout SECONDS` sets the request deadline, which defaults to 10 seconds. Diagnostics wait for a report about that file, subject to the deadline. Set up your language server's usual project configuration, such as `compile_commands.json` for clangd, if results depend on build flags. Use a trusted server in a workspace where it is appropriate to run its project tooling. [Language Server Protocol specification](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/)

## Repository index and related tests

```sh
ic repo status
ic repo --limit 10 symbols Parser
ic repo symbols Parser --path src/pkg/parser.py
ic repo dependencies src/pkg/parser.py
ic repo impact src/pkg/parser.py src/pkg/tokens.py
ic repo tests src/pkg/parser.py
```

The index reads sources from the current working tree, including local edits. It caches parsed records in Indiecode's private state directory and reuses them while file metadata matches. Use `status` to see cache reuse, parse errors, skipped files, and index limits. The scan skips hidden files and directories, symlinks, common generated and dependency directories, and files above 256 KiB.

The index finds Python declarations and common JavaScript and TypeScript declarations. It tracks Python imports, relative JavaScript and TypeScript imports, and quoted C, C++, and Objective-C includes. Dependency resolution uses the indexed paths and conventional `src/` layouts. Generated imports, build system include paths, and project-specific module aliases may require the project's language server.

`dependencies` lists local imports and direct dependents. `impact` reports transitive dependents with their shortest distance from a supplied path and the preceding file in that chain. `tests` ranks changed test files first, then tests found through that dependency graph, then tests whose filenames match a supplied source file. Use these results to choose checks for your test runner. The index reads source and never runs project scripts or tests.

## Git diff and approval

```sh
ic diff
ic diff --staged
ic diff -- src/main.cpp
ic diff stage src/main.cpp src/new_file.cpp
ic diff stage --hunk src/main.cpp
ic diff apply update.patch --check
ic diff apply update.patch
ic diff apply --index --yes update.patch
```

`ic diff` shows the unstaged diff and lists untracked files. Add `--staged` to see the index. Use `--` before paths that start with an option-like character.

`ic diff stage` shows each file's patch and prompts for approval. Type `y` to stage the reviewed patch, press Enter to skip the file, or type `q` to stop. `--hunk` opens Git's interactive patch menu for tracked changes. Both staging modes require a terminal. [Git interactive staging](https://git-scm.com/docs/git-add#_interactive_mode)

`ic diff apply` previews a patch and checks that it applies before asking for approval. Use `--check` to preview and validate a patch, `--index` to update both the working tree and Git index, or `--yes` to approve application in a script. The patch argument is resolved from the current directory. Use `-` with `--check` or `--yes` to read from stdin. The patch paths apply from the Git worktree root. [Git apply documentation](https://git-scm.com/docs/git-apply)
