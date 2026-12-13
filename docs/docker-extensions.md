# Trusted extensions in Docker workers

To enable extensions, set `INDIECODE_SERVER_SANDBOX_EXTENSIONS_DIR` to the absolute path of a dedicated directory on the server. Keep the directory outside the workspace and keep the workspace outside that directory. Provision the directory and its files as the server user or root, with write access limited to their owner. You can use a dedicated subdirectory of the server's Indiecode home.

```text
/srv/indiecode/worker-extensions/
├── hooks.json
├── mcp.json
└── plugins/
    └── example.py
```

```sh
INDIECODE_WORKSPACE_ROOT=/srv/indiecode/work \
INDIECODE_SERVER_SANDBOX_EXTENSIONS_DIR=/srv/indiecode/worker-extensions \
ic --serve --sandbox docker
```

Each file is optional. The server reads `hooks.json`, `mcp.json`, and top-level `plugins/*.py` whose names do not start with `_`. Files must be regular UTF-8 files with a single filesystem link. The server rejects symlinks along the source path and in the selected entries. It accepts up to 64 files, 256 KiB per file, and 1 MiB total. A directory or snapshot that fails these checks prevents server startup. Use `ic --serve --no-extensions` to disable the extension source for all workers.

Restart the server after reviewing and updating these files. Each worker receives the startup snapshot over stdin and installs it in its temporary Indiecode home under `/state` before initializing extensions. Plugins run and hooks execute commands inside the worker. MCP commands and dependencies must be available inside the worker, and HTTP MCP servers require a reachable endpoint on the configured Docker bridge. An extension that errors during initialization fails the run.

Extensions can read the workspace and worker environment and can start processes within the container's configured limits. Review them with the authority you grant to worker code in mind. Use container paths in hooks and MCP configuration. Store credentials separately and supply only the credentials that a run needs through the run's `secrets` input.

See [Headless server](server.md) for Docker mounts, networking, and resource limits.
