# Maintaining Fizzory's Orca plugins

Work from a checkout containing `orca-plugins/` and `scripts/build_orca_plugins.py`. Use `git worktree list` to locate the plugin checkout if needed. Its `docs/orca-plugins.md` is the source for supported Python versions, build commands, test modules, and user-facing syntax. Resolve the CLI through `orca-cli`, then read `orca skills get orca-cli --reference references/plugins.md` with that executable before using Orca plugin commands.

## Build and check the packages

- Build into a fresh `--output` directory. Run Orca's `plugin validate`, `plugin test`, and `plugin check` on the built folder. Changes to the shared Orca runtime or bundled `src/agents_router/` code need checks on both packages. Each Orca manifest has its own version. Apply the Agents Router release version rules when a change also ships in AGT.
- For panel edits, generate SDK types with `orca plugin types <package>` in a scratch copy. Run the TypeScript compiler with `--noEmit` against the panel. The generated config enables strict checks. When the package lacks a project config, put this `tsconfig.json` at the scratch package root.

  ```json
  {
    "extends": "./.orca/types/tsconfig.json",
    "include": ["panel.tsx"]
  }
  ```

## Rehearse with an isolated Orca runtime

Use a separate Orca profile and scratch provider state. Before the first dispatch, configure an absolute fake provider executable and enforce isolation from real provider binaries, user config, and external network. Orca can launch through a login shell that restores the normal PATH. Check that the fake received the intended input.

For package lifecycle changes, install and exercise each package on its own with the sibling and AGT absent. Rehearse update and rollback and verify that the roles catalog or sync ownership survives. Use a dedicated local package source during the rehearsal. Orca's local update reads the recorded source folder.

### Agent Roles

Use Orca's native caller binding and **Settings → Agents** for access and approvals. Use the bound shell entry point when contributed MCP is unavailable or the probe cannot establish its caller binding.

Test dispatch from a fresh Orca coordinator when verifying the caller experience. Match the native Task and Dispatch receipt to the observed worker turn, completion, and requested effect. A fixture that shows prompt delivery or cancellation proves that behavior. Verify any account or permission restriction through native evidence before claiming it for an imported role. Inspect an uncertain start with its original coordinator and request ID before trying another launch.

### Agent Config Sync

Seed saved sharing targets with AGT paused and a known difference in scratch files, such as a missing skill link with a nested resource or an agent that needs a native-format copy. Check that a visible older AGT writer blocks takeover even in this paused state.

Preview the selected scope, take ownership, and preview again before Apply. Use the current fingerprint for each operation. Inspect the expected files, repeat Apply from a fresh preview for a zero-change result, then return ownership and verify that newer edits survived. Check that the legacy sharing setting is still paused after return. A zero-change live Apply confirms the current scope and convergence. The divergent fixture demonstrates the actual write.

## Verify an authorized live install or update

Inspect the final folder and check the plugin ID, version, content hash, and requested grants against the intended package and Orca environment. When Orca requests approval, use its fingerprint for that exact authorized package and grant. Afterward check the installed identity, hash, and worker status. Keep the recorded package source available for local updates.

For a sync handoff, use the selected scope and a fresh preview. Honor the separate authorization for writer transfer and optional destination writes, including vendor plugins. Check the resulting writer and applied changes in that scope. Returning ownership is an explicit operation even when the package version is rolled back.
