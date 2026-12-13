# Workspace policy

IndieCode reads operator policy from `$INDIECODE_HOME/policy.json` or `~/.indiecode/policy.json`. The file is optional. Keep it owned by the invoking user with mode `0600`. Set `INDIECODE_ENVIRONMENT` in the operator's environment. It defaults to `development`.

```json
{
  "version": 1,
  "audit": true,
  "profiles": {
    "staging-app": {
      "workspace": "/srv/work/app",
      "environment": "staging",
      "require_grants": true,
      "deny": ["Write(*.env)", "Bash(git push*)"],
      "redact_env": ["DEPLOY_TOKEN"]
    },
    "production-app": {
      "workspace": "/srv/work/production",
      "read_only": true
    }
  }
}
```

A profile applies within its workspace path. An omitted environment matches every environment. Within matching profiles, the deepest workspace wins, with explicit environment matches taking precedence at the same depth. Read-only and extension restrictions from matching ancestor profiles also apply. Selecting `production` or `prod` enforces read-only tools and blocks extensions even without a policy file. Team workers retain the source workspace restrictions when running from isolated checkouts.

```sh
ic policy show --cwd /srv/work/app --json
ic policy grant --cwd /srv/work/app --tool write --target deploy.toml --minutes 15
ic policy grant --cwd /srv/work/app --tool bash --target 'git status --short' --minutes 15
```

Set `require_grants` to require an active grant for an exact shell command, write or edit. File grants resolve within the profile workspace. Unrelated checkouts and isolated workers cannot inherit a source workspace grant. Expiry uses UTC-aware timestamps and is checked when the operation is attempted. Deny rules and read-only modes take priority. The profile's `deny` array uses the same rule syntax as `permissions.json`.

Tool text is filtered before entering the model conversation. The filter masks configured IndieCode credentials, selected provider and infrastructure environment tokens, recognizable credential assignments, authorization headers and private key blocks. Use `redact_env` to name additional environment variables whose values should be masked.

## Extension digests

Add `extension_digests` to a profile to require a matching SHA-256 digest before loading an extension or project verification configuration. Paths can be absolute or relative to the profile workspace.

```sh
ic policy digest --cwd /srv/work/app .indiecode/hooks.json --json
```

Put the returned digest into the profile map.

```json
{
  "extension_digests": {
    ".indiecode/hooks.json": "<sha256>"
  }
}
```

For authenticated pins, initialize the local signing key with `ic policy init-signing-key` and add `--sign` to the digest command. Set `require_signed_extensions` and use the returned `sha256` and `hmac_sha256` values in the map.

```json
{
  "require_signed_extensions": true,
  "extension_digests": {
    ".indiecode/hooks.json": {
      "sha256": "<sha256>",
      "hmac_sha256": "<hmac_sha256>"
    }
  }
}
```

The HMAC authenticates the extension path and digest within the named workspace profile. It uses the local private key at `$INDIECODE_HOME/extension-signing.key`. Project trust is still required for project extensions. Review the bytes before approving a digest.

## Local audit

Enable `audit` globally or in a profile to log structured permission decisions and grant creation to `$INDIECODE_HOME/audit.jsonl`. Records contain event names, time, profile, workspace and decision metadata. Each record authenticates its predecessor using a local HMAC key. Sensitive tool arguments and output are excluded.

```sh
ic policy audit --json
ic policy audit --expect-head PREVIOUSLY_RECORDED_HEAD
```

The verifier reports the record count and current head digest. Compare to a head saved from the same point in the log to detect tail removal. The log and its private key share the local operator's trust boundary.
