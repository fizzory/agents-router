# Maintaining Fizzory's Orca plugins

Work from a checkout containing `orca-plugins/` and `scripts/build_orca_plugins.py`. Use `git worktree list` to locate the plugin checkout if needed. Its `docs/orca-plugins.md` is the source for supported Orca, Python and agt versions, build commands, test modules, and user-facing syntax. Resolve the CLI through `orca-cli`, then read `orca skills get orca-cli --reference references/plugins.md` with that executable before using Orca plugin commands. For manifest, panel or worker changes, also read `orca skills get orca-plugin-authoring` and its `references/manifest.md`, `cli.md` and `workflow.md`. Compare `orca --version` with each manifest's `engines.orca`. When they disagree with the bundled skill text, trust the generated references and `orca plugin validate`. Pass `--json` to every `orca plugin` command and branch on `error.code`.

The path runs: change and build, check, rehearse, hand off with release evidence, install or update, roll back when needed, triage, recover, remove. Rolling back a package and returning a sync scope to agt are separate operations.

## Change map

| Changed path | Rebuild and check | Raise |
|---|---|---|
| `orca-plugins/<id>/**` | that package | its `orca-plugin.json` version |
| `orca-plugins/runtime.mjs`, `orca-plugins/fizzory_orca/`, `LICENSE`, `NOTICE`, `scripts/build_orca_plugins.py` | both packages | both manifest versions when the package changes |
| `src/agents_router/**` | both packages; each payload bundles it | both manifest versions, and the AGT version set (SKILL.md §4) when the change also ships in AGT |

`versions()` never reads the Orca manifests. When a Sync change alters what the legacy writer must honor, the AGT release that honors it ships first, and `docs/orca-plugins.md` names that minimum.

## Build and check the packages

- Build into a fresh folder outside `dist/`: `python3 scripts/build_orca_plugins.py --output "$(mktemp -d)/orca-plugins"`, with Python 3.11 or newer. The builder refuses an existing folder, and `dist/orca-plugins/<id>` can be a live install's recorded source.
- The source folders are not loadable: `main.mjs` imports `./runtime.mjs` and the payload, and only the build adds them. Run every Orca command on a built folder.
- On each changed package, run `orca plugin validate`, `test`, `check` and `inspect`, each with `--json`. Read each `check` scenario's `summary`. The scenarios stub the panels' first requests, so `check` never runs the Python payload.
- Run the test modules that `docs/orca-plugins.md` lists, with `PYTHONPATH=src:tests`, on 3.11 and on the newest Python. They need no Orca; the Sync module builds the Sync package and runs it with agt absent.
- CI runs only the Python modules. No workflow installs Orca, so `validate`, `test`, `check` and the type check are local gates: keep their output for the handoff.
- `plugin test` runs on the host's own Node (its JSON says `"node": "system"`), not the repo's pinned Node.

## Type-check panels

Run it after an edit to a panel or anything it imports, and after an Orca update (the types come from the host). Panel fixtures can pass while this check fails. Work on a copy: `plugin types` writes `.orca/` into the folder and changes its content hash, and so does a `tsconfig.json`. From the repository root:

```bash
t=$(mktemp -d); cp -R <built-package> "$t/pkg"
orca plugin types "$t/pkg" --json
printf '%s\n' '{"extends":"./.orca/types/tsconfig.json","include":["panel.tsx","panel.check.ts"]}' > "$t/pkg/tsconfig.json"
build/node/bin/node build/ui-npm/node_modules/typescript/bin/tsc -p "$t/pkg/tsconfig.json"
```

- The generated config is strict and sets `noEmit`.
- The compiler is the repo's pinned TypeScript under `build/`. It exists after `scripts/prepare_app_tools.sh --yes`, which needs the person's yes. A worktree without `build/` runs the main checkout's `build/node` and `build/ui-npm`, as SKILL.md §3 links them for mutation copies.
- `panel.test.ts` stays out of `include` while it imports `node:assert/strict`: the pinned packages have no Node types. Once tests import `assert` from `orca/testing`, drop `include` and check the whole folder.
- Worker `.mjs` files have no types. `plugin validate` checks each literal `orca.host.call` name; worker tests with `mountWorker` cover routing.

## Develop and debug

- Saving a source file reloads nothing. Edit, run the Python modules and the type check, rebuild into a fresh `--output`, then run `plugin test` and `check` on it.
- Use `plugin dev load`, `watch`, `request` and `emit` in the isolated runtime below. A dev folder overrides the installed plugin with the same key, and dev load writes Settings → Plugins → Development folders. When Orca requests approval for a rebuilt package, check its identity and grants and use the fingerprint for that package on the scratch host.
- `plugin shot <dir> --scenario <name>` draws in the person's Orca window and needs it hidden or minimized. While they work in Orca, it is their step, not an agent check.
- A worker failure reaches the panel as "The operation ended without a receipt…" with the payload's stderr dropped, so `plugin logs` shows no traceback. Reproduce it with `python3 -I <built-package>/fizzory-<id> <the arguments main.mjs builds>`, in the isolated runtime or a scratch `HOME` for anything that writes.

## Add a package

- Pick the lowest `execution` that covers it and the fewest capabilities (authoring skill, "Pick the shape"). Use a kebab-case `id` without the reserved `orca-` prefix, leave out `publisher`, and raise `engines.orca` to the newest `Since` of any field used (`mcpServers`: 1.4.276).
- `orca plugin create --template worker-panel` into scratch is a reference only. Adapt it into `orca-plugins/<id>/`: `orca-plugin.json`, `main.mjs` calling `runtime('<id>', import.meta.url)`, `panel.tsx`, `panel.test.ts`, `panel.check.ts`, and `python/<module>/cli.py` exposing `main()`.
- Add `<id>: <module>` to `PLUGINS` in `scripts/build_orca_plugins.py`. The generated `__main__.py` calls `<module>.cli.main`, `runtime.mjs` runs `fizzory-<id>` and assumes the key `local.<id>`, and the builder drops every entry named `python`, `.orca` or `__pycache__` from the package folder.
- Add `tests/test_orca_<name>.py` importing `tests/helpers.py`, with its own fake at the Orca boundary like `FakeOrca` in `test_orca_role_dispatch.py`. Add it to the module list in `docs/orca-plugins.md` and give the package its own user section there.
- Provider permissions stay in Orca → Settings → Agents. A package never writes them.

## Rehearse with an isolated Orca runtime

Three levels, cheapest first:
1. Every change: the Python modules. `FakeOrca` stands in for Orca at the Python boundary.
2. Every change: `plugin test` and `check` on the built folder, worker tests included.
3. Before handing off a change to dispatch, `main.mjs`, `runtime.mjs`, state handling, grants or the bundled agt code, rehearse in a scratch Orca runtime with a fake provider. Use the isolation and host identity checks below. Get authorization for checks that use a real provider or change a live installation.

The scratch runtime needs:
- an environment built from empty, never copied from the session: an Orca agent session carries `ORCA_*` variables for the person's live host, and the `orca` launcher hands off to whatever `ORCA_CLI_COMMAND` names. Set `ORCA_CLI_COMMAND` to the scratch `orca` link;
- its own `HOME`, `TMPDIR`, `ORCA_USER_DATA_PATH` and `ORCA_INSTANCE_ID`, `ORCA_SERVE_RUNTIME=electron`, `GIT_CONFIG_GLOBAL=/dev/null` and `DISABLE_AUTO_UPDATE=1`;
- a `PATH` of one scratch folder, holding links to `orca`, the chosen `python3` and the payloads, followed by the system folders only, with agt absent;
- provider settings written to `<profile>/orca-data.json` before the runtime starts, with `agentCmdOverrides.<provider>` set to an absolute fake executable;
- `orca serve --port <free port> --bind 127.0.0.1 --no-pairing --json`, with serve and every CLI call that acts run under `sandbox-exec`. The profile denies running provider basenames, the real home and non-loopback network, and allows the fake's literal path. Prove the deny with a bait script first: Orca's login shell can restore the normal `PATH`.

Before the first install, prove the CLI reaches the scratch host and not the person's Orca: with `--environment local` from the same environment, `orca status --json` must report the `runtimeId` from serve's `orca_server_ready` line, and `orca plugin list --json` must show no `local.*` keys.

For dispatch, check that the fake received the exact prompt, and that another coordinator's status request is refused. Then stop the dispatches, close the terminals and stop the runtime. With a fixture that never reports a turn, dispatch ends `outcome_unknown`: that proves delivery and stop, not completion.

For package lifecycle, install and exercise each package on its own with the sibling and AGT absent. Install the previous build, update to the new one, roll back to the previous one, return ownership, then uninstall. Use a dedicated local package source as the recorded folder. A manifest-only version bump proves Orca's update path, not the code change. It passes when:
- each package lists the previous, new and previous versions in turn;
- the roles catalog and each scope's owner survive both moves;
- a newer target edit survives the downgrade and the return to agt;
- AGT and the sibling stay absent, and the guard holds;
- the scratch runtime exits and its port closes.

The runtime is macOS-only (`sandbox-exec`) and needs a desktop login.

### Agent Roles

Use Orca's native caller binding and **Settings → Agents** for access and approvals. Use the bound shell entry point when contributed MCP is unavailable or the probe cannot establish its caller binding.

Test dispatch from a fresh Orca coordinator when verifying the caller experience. Match the native Task and Dispatch receipt to the observed worker turn, completion, and requested effect. A fixture that shows prompt delivery or cancellation proves that behavior. Verify any account or permission restriction through native evidence before claiming it for an imported role. Inspect an uncertain start with its original coordinator and request ID before trying another launch.

### Agent Config Sync

Seed saved sharing targets with AGT paused and a known difference in scratch files, such as a missing skill link with a nested resource or an agent that needs a native-format copy. Check that a visible older AGT writer blocks takeover even in this paused state.

Preview the selected scope, take ownership, and preview again before Apply. Use the current fingerprint for each operation. Inspect the expected files, repeat Apply from a fresh preview for a zero-change result, then return ownership and verify that newer edits survived. Check that the legacy sharing setting is still paused after return. A zero-change live Apply confirms the current scope and convergence. The divergent fixture demonstrates the actual write.

## Hand off a build with its release evidence

Only local folder installs are supported. Git ignores `dist/`, and the source folders aren't installable. Publishing through a Git tag or a catalog would need a committed built tree. That is the person's decision; don't start it.

Development ends with a handoff to the install side. A changed package is ready to install when the handoff holds:

| Item | Check |
|---|---|
| The built folder of each changed package | The final `--output`, untouched after its checks |
| Version | Each changed manifest's `version` is above the installed one; the change map names which packages changed and why, and any AGT version or AGT-first order |
| Identity and grants | `orca plugin inspect <folder> --json` gives the `contentHash` and grants. Compare the grants with `orca plugin list --json`: new access means a new approval |
| Checks | Exit codes of validate, test and check with the `check` summaries, the type check when it applies, and the Python modules on 3.11 and the newest Python |
| Bundled agt | `unzip -p <payload> agents_router/__init__.py` names the agt version whose ownership contract the package expects |
| State formats | `catalog.json` `version` and `writer.json` `schema` are unchanged. Sync's bundled agt code also writes agt's shared share state and backups, whose format matches every agt install that reads them. Otherwise the lifecycle rehearsal crossed the change |
| Rehearsal | The scratch-runtime result, or "not run" and why |

Hand over the folder, never a commit to rebuild: each build stamps `__main__.py` with the build time, and Python 3.11 orders the zip differently from 3.15, so a rebuild gets a new content hash. Don't run `plugin types`, `dev load` or write a `tsconfig.json` in the handed-over folder.

## Install, update and roll back

Orca installs a folder from `source.reference` and re-copies that folder on `orca plugin update`. Its copies live in `<profile>/plugins/<key>/<contentHash>/`; an update keeps the previous copy and prunes older ones. Check `orca plugin --help` for a rollback command. When it has none, and Settings → Plugins offers **Roll back to …** only for catalog installs, keep the previous verified build yourself.

A shell launcher runs whatever payload file it names. MCP finds `fizzory-agent-roles` on the agent's PATH. Shell and MCP callers switch when that file changes, and the panel when Orca updates.

**Install.** Choose a package source outside any worktree you may delete, and keep it there. Inspect the final folder and check the plugin ID, version, content hash, and requested grants against the handoff and the intended Orca environment. When Orca requests approval, show the person the listed access and use Orca's fingerprint for that exact authorized package. Afterward check the installed identity, hash, worker status and each launcher's target.

**Update.**
1. In `orca plugin list --json`, read the key's `version`, `status`, `source.reference` and `source.contentHash`. `source.reference` must exist, and `orca plugin inspect <reference> --json` must give the same `contentHash`. A different hash means the folder changed since install, and an update would install unreviewed content. Stop and find out why.
2. Move the recorded folder aside as the rollback build. Move the handed-over build to `source.reference`.
3. Run `orca plugin update <key> --json`. Exit 3 lists exactly the added access. A new or changed `mcpServers` entry counts too, though `update --help` names only capabilities, execution level, commands, shortcuts and panels. Show it to the person, and approve only with their OK. Until then Orca keeps the running version, but shell callers already run the new file. Put the previous build back if the approval waits.
4. Check `version`, `status` and `source.contentHash` against the handoff's hash, read `orca plugin logs <key>`, and check each launcher's target. Agent Roles: `list` shows the catalog. Agent Config Sync: a fresh `preview` shows the same owner for each scope.

**Roll back.** Put the kept previous build back at `source.reference`, run `orca plugin update <key> --json`, and check the version and hash against that build. Don't uninstall and reinstall to roll back: uninstall drops the approval. Older code refuses newer state with `Unrecognized role catalog` or `Invalid sharing writer record`. Across a state-format change, roll forward, or rehearse the downgrade first. A package rollback keeps the roles catalog and each scope's owner.

## Return a sync scope to agt

Returning ownership is its own operation. Update, rollback, disable and uninstall never return a scope. From a fresh preview for that scope, use **Return scope to Agents Router** or `fizzory-agent-config-sync return-to-agt --fingerprint <fingerprint>`, with `--workspace <absolute-checkout>` for a registered checkout. A new preview then shows agt as owner. Newer edits are intact and the legacy sharing switch is unchanged.

For a handoff to Orca, use the selected scope and a fresh preview. Writer transfer and optional destination writes, including vendor plugins, each need their own authorization. Check the resulting writer and the applied changes in that scope.

While Orca owns a scope, every agt that can write there must honor the owner record. Releases without `src/agents_router/share/ownership.py` ignore it. Takeover checks only the `agt` on the PATH of the process running the plugin. Also check installs it can't see, such as an app-managed runtime, and any agt installed after the takeover.

## Triage

| Symptom | Check | Action |
|---|---|---|
| A panel or command fails | `orca plugin list --json` status, `orca plugin logs <key>` | `errored`: read the log. `orca plugin restart <key>` reruns the worker, and a code fix goes through Update. `invalid`: validate `source.reference` with the host's CLI. `pending`: the person approves or declines. |
| "Install Python 3.11 or newer on this Orca host." | The interpreter the worker finds: `python3`, then the Homebrew paths on macOS | Make Python 3.11 or newer reachable. Don't edit the package. |
| "The operation ended without a receipt." | Roles: `status --request <same UUID>` from the original coordinator. Sync: a fresh preview. | Never retry with a new UUID or an old fingerprint. For the error itself, reproduce in scratch (Develop and debug). |
| Shell or MCP behaves unlike the panel | Each launcher's target and its `inspect` hash, against the installed `contentHash` | Bring both to the same verified build. |
| agt refuses a share change: "Fizzory Agent Config Sync owns …" | The owner in a fresh preview | Expected. Return the scope, or make the change through the plugin. |
| Files change in an Orca-owned scope without the plugin | The version of every agt install, app-managed runtimes included | Report both writers. Return the scope or update that agt. |
| Orca was updated | `orca --version` against `engines.orca`, and `plugin list` status | Rerun the package checks and the type check on `source.reference` with the new CLI, on a copy. Recheck the MCP limitation the user guide names. |
| A plugin shows as a development folder | `isDev` in `orca plugin list --json` | A dev load overrode the install with the same key. `orca plugin dev unload <dir>` restores it. |

To contain a plugin, run `orca plugin disable <key>`. It stops Orca's panel and worker. It doesn't return a scope or stop a launcher. Enabling it again needs a fresh `--approve`.

## Recover state and ownership

Plugin state lives outside Orca's plugin folder, so update, rollback, disable and uninstall keep it:
- Agent Roles uses `fizzory_orca.state_root("agent-roles")`, today `~/.local/state/fizzory/agent-roles/`. It holds `catalog.json`, `backups/`, and request receipts under `calls/`.
- Agent Config Sync keeps each scope's owner in `writer.json` in agt's share state: `state/share/` in the agt home for the user scope, `state/share/projects/<key>/` for a checkout. It shares that state and its backups with agt. A preview reports `owner`, `scope`, `can_take_over` and `can_return`.

Recover through the packages. Never edit these files.
- A wrong catalog edit: `undo --if-revision <revision>`.
- `Unrecognized role catalog` after a rollback: the older package can't read newer state. Roll forward.
- An Orca owner with the plugin removed or broken: reinstall the same verified build, or run its payload by path with `python3 -I <payload>`. Then preview and return each scope. Never edit or delete `writer.json`: agt and the plugin change it only under the share and settings locks, and log each transfer.

## Remove

1. Agent Config Sync: return every scope it owns, the user scope and each registered checkout. A fresh preview for each shows agt.
2. Agent Roles: let open requests finish, or cancel them through Orca's worker controls.
3. Run `orca plugin uninstall <key> --json`. It removes the files and the approval, and `orca plugin list --json` no longer shows the key.
4. Remove or repoint the shell launchers and PATH links.
5. Keep `~/.local/state/fizzory/` and agt's share state unless the person asks to delete them. The catalog is their data, and a reinstall reads it.
6. agt share commands now run for the returned scopes without an ownership refusal.
