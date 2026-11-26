# Plugin Authoring

`unified.plugin_authoring` (formerly `unified.dev_tools` -- renamed in place, see
[`design/developers/impl_plan.md`](../../../design/developers/impl_plan.md)) is a tool set/system
prompt for the same agentic loop the customer-facing runtime uses (`nucore` +
`unified.loop.AgenticLoop`) -- just with a different `tools/`, `dispatch.py`, and prompt builder
wired in. **One tool set, two audiences, not two tool sets**: it serves a plugin *developer*
testing/debugging an already-installed plugin by hand, and a non-technical *customer* who wants a
plugin for some device/service and is guided through finding or generating one -- both through the
same natural-language chat loop instead of one-off scripts or a wizard UI. See
[`prompt/system_prompt.md`](prompt/system_prompt.md) for exactly how the model is told to tell
these two apart and behave in each.

Distinct from [`design/developers/`](../../../design/developers/), which documents the plugin
*architecture* itself (domain model, Dynamic Profiles spec, lifecycle) -- this package is the
runnable tool set built on top of that architecture.

## Running it

Enabled by giving the runtime config file's `nucore_runtime` a `plugin_authoring` profile with
`enabled: true` (the default once the profile exists) and a `plugin_output_root` -- the tool set
refuses to start if `plugin_output_root` is missing while enabled. It then runs alongside
`unified` (customer) in the same process, reachable over the same connection via the
`/developer`/`/customer` chat commands or a model-driven switch tool (see
[`design/developers/merged-toolsets.md`](../../../design/developers/merged-toolsets.md)) --
there is no `--tool-set` CLI flag. Still requires a live backend via `--backend-api-classpath`,
same as the customer tool set -- the plugin-lifecycle tools it reuses (`configure_plugin`,
`plugin_ops`, etc.) talk to a real hub.

```shell
python -m unified.run_unified_runtime \
  --runtime-config src/unified/runtime_config.example.json \
  --backend-api-classpath iox.IoXWrapper \
  --backend-api-base-url https://192.168.6.134 \
  --backend-api-username admin \
  --backend-api-password yourpassword
> I want a plugin that exposes my pool controller
```

This drops into an interactive REPL. Every other flag (`--secrets-file`, `--log-*`,
`--websocket-*`, etc.) works exactly as documented in the top-level `README.md`. Which tool
set(s) are reachable, and all of `plugin_authoring`'s own settings (`plugin_output_root`,
`max_iterations`, model/provider, etc.), come entirely from the runtime config file.

## Discovery and generation workflow

For the customer-facing half (see `prompt/system_prompt.md` for the authoritative version the
model is actually given): check the NuCore store first and stop there if it already has a viable
match; otherwise research via GitHub search and/or web search (either order, either omitted) with
every GitHub-domain result license-checked the same way regardless of which tool surfaced it;
fall back to asking the customer for URLs only once web search has been tried or wasn't
available; generate a scaffold only once real evidence exists; confirm with the customer before
overwriting existing files or before installing anything on the real hub. `generate_plugin_scaffold`
and `install_generated_plugin` are deliberately separate tools -- generation only ever writes
local files, nothing touches the hub until install is called and confirmed. Any persistent data a
generated plugin needs beyond `customParams`/`customData` belongs under its own `persist/`
subdirectory (`self.persist_dir`, always created) -- never loose elsewhere in the plugin's
directory. `files/` (`self.files_dir`) is created only when `server_entry.fileManager` is true: like
`persist/` it is persisted (included in the host's backup), but it is the folder customers
themselves edit, upload to and delete from in eisy-ui's File Manager -- so `persist/` is for
persisted state customers must not see, `files/` for persisted files they should. The host reports
each (debounced, batched) set of changes as a `FILES` event; the generated `__filesHandler` passes
its ordered `changes` list (`{op, path, type, newPath?}`) to the required
`handle_files_changed(self, changes)` override.

### Native Claude web search vs. the Brave/Tavily fallback

`search_web` (Brave/Tavily) is registered only when runtime config's top-level `search_engine`
(`"brave"` or `"tavily"`) is set explicitly (with `SEARCH_ENGINE_API_KEY` set) -- setting it
always forces that fallback, on any LLM provider. Otherwise, when the resolved provider for this
tool set is Claude, Claude's own native `web_search` server tool is used instead automatically:
no second API key, no `search_web` tool offered to the model at all, invoked by Claude itself
mid-response. For any other provider with no engine configured, there is no web search capability
at all and the flow falls through to asking the customer for URLs. See `runtime_config.py`'s
`search_engine` handling for the exact precedence.

(The `unified` tool set has its own, separate native-search wiring for two providers -- Claude's
`web_search_20250305` tool and OpenAI's `web_search` tool (for an `openai-responses` profile) --
wired in `runtime.py`'s `UnifiedRuntime.__init__` rather than here, since it's specific to
`unified`'s own hardcoded default bundle, and unconditional on `search_engine` since `unified`
has no Brave/Tavily fallback tool to fall back to. None of this extends to `plugin_authoring`: an
`openai-responses` profile here still gets no web search at all unless
`search_engine`/`search_engine_api_key` are set -- only `plugin_authoring`'s own Claude-native
gate above is shared between the two tool sets, and even that is evaluated independently per
tool set's own resolved provider. See `design/migration-to-openai-response-api.md`.)

## Layout

| File/dir | Purpose |
|---|---|
| `dispatch.py` | Tool name -> handler dispatch table (`execute_tool`) and the per-connection `build_tool_handlers` factory (binds a fresh `EvidenceLedger` and server-side config to each connection's discovery/generation tools), same shape/contract as `unified.dispatch`. |
| `evidence_ledger.py` | Per-connection/session bookkeeping: what's been tried, what was found, whether `generate_plugin_scaffold`/the ask-for-URLs step are allowed yet. One fresh instance per connection -- never shared. |
| `search_result_enrichment.py` | Shared GitHub-domain classifier: any URL from `search_web`, native web search, or a user-supplied link gets the same follow-up license lookup `search_github_plugins` gets for free from its own search API, and is recorded onto the ledger identically regardless of which tool found it. |
| `secret_guard.py` | Shared "does this text contain a configured secret value" check, used by the discovery tools (before an outbound call) and `generate_plugin_scaffold` (before a write) to refuse rather than silently redact. Also defines the fixed OAuth placeholder string. |
| `path_confinement.py` | Shared "resolve and require this path stays under the allowed root" check used by `generate_plugin_scaffold`, `read_generated_plugin`, and `install_generated_plugin` -- rejects traversal, absolute escapes, and symlinked parents/targets. |
| `permissions_refresh.py` | Shared post-write hook, `refresh_permissions_after_write` -- calls `NuCoreInterface.refresh_eisy_ai_permissions()` once after a handler finishes writing/rewriting a batch of a plugin's on-disk files, never once per file. Non-fatal: returns an error string to fold into the caller's own result dict (as `permissions_refresh_error`), never raises. Used by `handlers/scaffold.py`, `handlers/vscode_debug.py`, `handlers/boilerplate.py`, and `handlers/dev_venv.py`. |
| `file_change_notify.py` | Shared post-write hook, `notify_files_changed` -- calls `NuCoreInterface.notify_plugin_files_changed()` once after a handler finishes generating/updating/removing a batch of a plugin's on-disk files, never once per file (a no-op if the batch is empty). Non-fatal: returns an error string to fold into the caller's own result dict (as `files_changed_notify_error`), never raises. Used by `handlers/scaffold.py`, `handlers/vscode_debug.py`, `handlers/boilerplate.py`, and `handlers/install.py`. |
| `vscode_remote_config.py` | Shared root-level config, `vscode_remote_config.json` -- whether `NuCoreInterface.setup_eisy_ai_vscode_remote()` (installs missing packages, configures the environment) has already succeeded for this `plugin_output_root`. One record for the whole workspace, not per plugin, since the hub-side setup isn't plugin-specific. Deliberately its own file rather than a key on `developer_config.json`: that file's writer rebuilds its dict from scratch on every call, which would silently drop this flag. Consulted by `handlers/vscode_debug.py`. |
| `plugin_skeleton.py` | Renders the deterministic, regenerated-every-time half of a generated plugin's `plugin.py` (the `udi_interface` wiring methods, `main.py`, `version.py`) that `handlers/scaffold.py` splices LLM-authored override bodies into -- including always setting `self.persist_dir` (and `self.files_dir` too, only when `fileManager` is true, subscribing the `FILES` event), for anything an override body needs to persist beyond `customParams`/`customData`. |
| `handlers/profile_authoring.py` | `validate_profile`/`lookup_uom`/`lookup_property_id` -- local, hub-free authoring aids. |
| `handlers/discovery.py` | `search_store_plugins`, `search_github_plugins`, `search_web`, `fetch_reference` -- the customer-facing research tools. |
| `handlers/workspace.py` | `list_generated_plugins`/`read_generated_plugin` -- local-disk-only, always registered (no key/engine gating), so a returning customer's prior work is discoverable. `read_generated_plugin` returns every generated file (profile, plugin.py/main.py/version.py, server_entry.json, install.sh, requirements.txt, generation_inputs.json, tests, README, LICENSE.md, context.md, sources.md) by default, or just a requested subset via its `files` argument. `context.md`'s append-only iteration entries cite which `sources.md` rows (title + license) actually drove that call's change, scoped to only what's new since the prior call -- no timestamp cross-referencing needed to connect the two files. |
| `handlers/developer_config.py` | `get_developer_config` (read-only -- the commissioned `{email, name, github_url?}` on file for this `plugin_output_root`, or `configured: false`) and `configure_developer` (one-time-per-workspace commissioning write, covering every plugin generated under it -- not a per-plugin step; callers should check `get_developer_config` first and only call this reactively). |
| `handlers/scaffold.py` | `generate_plugin_scaffold` -- the real artifact generator (profile, plugin code, tests, README, `server_entry.json`, an empty `persist/` directory and, only when `fileManager` is true, an empty `files/` directory plus the `FILES` -> `handle_files_changed` wiring and its required override; and, only when `mdns_enabled` is true, a `search_mdns` wrapper over `poly.bonjour` plus the `BONJOUR` -> `handle_mdns_results` wiring and its required override), with its guard sequence (evidence required, profile validation, override-method allowlist, `ast.parse` round-trip, secret scan, overwrite confirmation). Calls `permissions_refresh.refresh_permissions_after_write` once after every write completes (non-fatally; a failure there is reported as `permissions_refresh_error` but never blocks the write). Also notifies the platform of every file written, same non-fatal `files_changed_notify_error` convention. |
| `handlers/dev_venv.py` | `setup_dev_venv` -- local/dev-testing only: creates a per-plugin `.venv` and installs `requirements.txt` into it, for running the plugin's own `tests/` or for `install.sh`'s own `.venv` check to find before install. `install_generated_plugin` now calls this itself automatically, first thing, before touching the real hub -- call it directly only before running `tests/`, or with `force` after `requirements.txt` changes. Idempotent -- a no-op if a working `.venv` already exists, unless `force` is passed. Also refreshes permissions once after a real create/rebuild (not on the no-op path), same non-fatal `permissions_refresh_error` convention. |
| `handlers/boilerplate.py` | `regenerate_plugin_boilerplate` -- picks up a template/tooling fix on an already-generated plugin by re-rendering only `plugin.py`/`main.py`/`version.py`/`install.sh` with today's template code, reading back `generation_inputs.json` (written by `generate_plugin_scaffold`) instead of the caller re-supplying everything. An optional `version` argument also performs a pure version bump this same cheap way -- updates `generation_inputs.json`'s `version` and appends a `context.md` entry (defaulting to `"Version bumped X -> Y."`, or a caller-supplied `iteration_note`), a no-op if `version` matches what's already stored. Never touches `server_entry.json`/`profile.json`/README/tests/node-class files. Plugins generated before this existed have no `generation_inputs.json` and need one `generate_plugin_scaffold` call first. Refreshes permissions once after writing, same non-fatal `permissions_refresh_error` convention. Also notifies the platform of every file written, same non-fatal `files_changed_notify_error` convention. |
| `handlers/install.py` | `install_generated_plugin` -- runs `setup_dev_venv` automatically first (non-fatally; a failure there is reported as `venv_setup_error` but never blocks what follows), then register -> install -> start on the real hub, each stage's failure reported distinctly. Persists the host-assigned `nsid` back into `server_entry.json` after a successful registration, and checks it against the host's local-store/installed-plugins lists on every later call, refusing with a `"conflict"` response rather than silently re-registering/re-installing. `update_registered_plugin`/`delete_registered_plugin` resolve a reported conflict's registered half. Never refreshes permissions itself -- it only overwrites an already-permission-correct `server_entry.json`'s content, never creates a new file; its automatic `setup_dev_venv` call already refreshes for the `.venv` it may write. Unlike permissions, this *does* notify the platform every time `server_entry.json`'s content actually changes -- after the nsid persist in `install_generated_plugin`, after `update_registered_plugin`'s re-persist, and after `delete_registered_plugin` clears the nsid back out -- each non-fatally, as `files_changed_notify_error`. |
| `handlers/vscode_debug.py` | `setup_vscode_debug_config` -- local/dev-testing only: after `install_generated_plugin`, copies the plugin's real `PG3INIT` value from its `/usr/local/etc/rc.d/plugin_<profileNum>` script into a local `.iox_env`, and writes a `.vscode/launch.json` pointing at it, so a developer can attach a local debugger with the same identity the real daemonized process uses. Always overwrites both files -- `PG3INIT` rotates on every real restart. Ahead of that: if the hub's VS Code Remote setup (`vscode_remote_config.py`) hasn't succeeded yet (or `force` is passed), returns `{"stage": "vscode_remote_confirm", "needs_confirmation": true, "question": ...}` instead, for the model to relay; a follow-up call with `confirm_vscode_remote: true/false` then actually runs (or skips) `NuCoreInterface.setup_eisy_ai_vscode_remote()`, records the outcome, and -- on success -- includes ready-to-relay VS Code Remote-SSH instructions (using the hub's real IP/friendly name from `get_full_system_config()`) before continuing to the unconditional `.iox_env`/`launch.json` write. Refreshes permissions once after all writes in the call (including `vscode_remote_config.json` when it changed), same non-fatal `permissions_refresh_error` convention. Also notifies the platform of every file written this call, same non-fatal `files_changed_notify_error` convention. |
| `handlers/github_repo.py` | `setup_github_repo` -- local/dev-testing only: one-time version-control bootstrap (`git init`, write/merge `.gitignore`, first commit, create-or-link a GitHub remote, first push). Always writes/extends `.gitignore` before that first commit so `.iox_env`'s live `PG3INIT` secret can never be committed. Idempotent -- safe to re-call later to commit/push whatever changed since. |
| `handlers/github_ssh.py` | `setup_github_ssh` -- configures the host's SSH access to GitHub if it isn't already, ahead of `setup_github_repo`'s push. Default is a per-repo deploy key (dedicated ed25519 key plus a `~/.ssh/config` Host alias; the returned `ssh_remote_url` uses the alias); `key_scope="account"` reuses/creates the default key instead. Requires a signed-in user and a `github_email` equal to their email (an attestation -- SSH only reveals a username). Fingerprint-verifies github.com before touching `known_hosts`; parses GitHub's "successfully authenticated" message because `ssh -T` exits 1 on success. Idempotent; returns `needs_key_upload` with the public key and instructions for the one step it can't do (adding the key on GitHub). |
| `handlers/package.py` | `package_generated_plugin` -- builds `dist/<plugin-name>-<version>.tar.gz`, the artifact that will eventually be submitted to the plugin store (submission itself is out of scope). Denylist-based: walks the whole plugin directory and excludes a known-bad set (extending `setup_github_repo`'s `_REQUIRED_GITIGNORE_LINES`), so any file a developer hand-added is still included, unlike an allowlist tied to `generation_inputs.json`. Always excludes `server_entry.json`/`sources.md`/`context.md`/`tests/`/`generation_inputs.json`/`persist/`/`data/`/`.venv/`/`__pycache__/`/`.git/`/`.vscode/`/its own `dist/`, plus anything that looks like a secret/key/certificate or a runtime temp file. Also scans every included text file's content via `secret_guard.find_secret` and refuses to write anything if a configured secret value is found. Archive members are stored flat (no top-level directory); the name comes from `server_entry.json`'s `name` field, the version from `version.py`'s `ud_plugin_version` (never `generation_inputs.json`'s own version field). Always overwrites any prior archive for the plugin. Refreshes permissions and notifies the platform of the archive file, same non-fatal conventions as the rest of this package. |
| `handlers/device_detection.py` | `detect_usb_device` -- diffs two shell-command snapshots to extract a USB device's vendor/product id. |
| `mdns_client.py` | A stdlib-only mDNS (RFC 6762) browser, the same approach the generated `hp_printer` plugin uses: questions go out from an ephemeral UDP port (never 5353, which the eisy's own responder owns) with the unicast-response bit, on IPv4 and every non-loopback IPv6 interface, in rounds that re-ask for missing SRV/TXT/A/AAAA records. Browses given service types, or -- with none -- lists every service type (`_services._dns-sd._udp.local`) and browses each. Blocking; IPv4 uses the default interface only. |
| `handlers/mdns.py` | `mdns_search` -- validates `service_types` (full strings like `_ipp._tcp`, at most 10, `.local` added) and `timeout_seconds` (default 6, or 10 when browsing everything; clamped 1-20), runs `mdns_client.browse` in a thread, and returns its results. Never raises. |
| `prompt/prompt_builder.py`, `prompt/system_prompt.md` | Builds the plugin_authoring system prompt. Deliberately not `unified.prompt_builder` -- that one assembles customer-specific `DEVICE DATABASE`/`ROUTINES DATABASE`/preference sections that don't belong here. |
| `tools/` | One `tool_<name>.json` spec per tool authored in this package, auto-discovered via a `tool_*.json` glob (minus `tool_search_web.json` when no engine/key is configured) plus the reused plugin-lifecycle specs (see `run_unified_runtime.py`'s `_resolve_tool_set`). |

## Tools

Developer-testing tools (reused directly from `unified.handlers.plugin_management`/`unified.handlers.shell`,
not reimplemented, so the tool sets never drift on what they do):

| Tool | Description |
|---|---|
| `list_installed_plugins` | Lists plugins installed on the device -- name, `plugin_id`, `isLocal`. Resolves `plugin_id` for every other plugin tool. |
| `configure_plugin` | Sets/changes an installed plugin's own custom-config parameters (API keys, polling interval, device settings, ...); also how a generated plugin's real OAuth `client_id`/`client_secret` are set post-install (`key="oauth"`), since the generated `server_entry.json` only ever contains a placeholder there. |
| `plugin_ops` | Starts/stops/restarts an installed plugin's own service. |
| `get_plugin_capabilities` / `call_plugin` | Inspect and exercise the tools an AI-capable plugin itself declares. |
| `run_shell_command` | Direct shell access, reused for `detect_usb_device`'s device-enumeration commands (and general diagnostics). |
| `delete_plugin` | Frees an installed plugin's slot entirely (unlike `plugin_ops`'s "stop", which keeps it) -- resolves `install_generated_plugin`'s "already installed" conflict. A real, permanent delete, shared verbatim with the customer tool set, gated by a code-enforced two-call confirm (`confirmed: true`) -- which itself only takes effect if the developer's literal next reply was exactly `YES` (all caps), verified independently in code. |

Customer-facing discovery/generation tools (authored in this package -- see `handlers/` above for
which module each lives in):

| Tool | Description |
|---|---|
| `search_store_plugins` | Checks the NuCore plugin store first, before any research or generation; scores candidates against the customer's own words and flags a viable match to recommend-and-stop on. |
| `search_github_plugins` | Public GitHub repo search for an existing implementation or a device's own API client -- a fallback tier, callable in any order relative to `search_web`. Flags any non-permissively-licensed result as reference-only. |
| `search_web` | Brave/Tavily general web search for official API docs -- registered only when runtime config's `search_engine`+key are configured; otherwise Claude's own native `web_search` may be active instead (see below), transparent to this tool list. |
| `fetch_reference` | Fetches one URL (from either search tier, or user-supplied once web search has been tried/was unavailable) as untrusted reference text. |
| `list_generated_plugins` | Lists everything already generated under this profile's `plugin_output_root` for this installation, most-recently-worked-on first -- always registered, local-disk-only. |
| `read_generated_plugin` | Loads one previously-generated plugin's files back into context before discussing/modifying it -- every file by default, or just a requested subset via `files`. |
| `generate_plugin_scaffold` | Writes a complete local plugin (profile, code, tests, README, `server_entry.json`) once real evidence has been gathered; refuses and writes nothing otherwise, or on an unconfirmed overwrite. Refreshes OS permissions once after writing (non-fatally -- a failure there is reported as `permissions_refresh_error` but never blocks what was already written). Also notifies the platform of every file written, same non-fatal `files_changed_notify_error` convention. |
| `setup_dev_venv` | Local/dev-testing only: creates a per-plugin `.venv` and installs `requirements.txt` into it. `install_generated_plugin` now calls this automatically -- call it directly only before running the plugin's own `tests/`, or with `force` after `requirements.txt` changes. Idempotent -- a no-op if a working `.venv` already exists, unless `force` is passed. Refreshes permissions once after a real create/rebuild, same non-fatal `permissions_refresh_error` convention. |
| `install_generated_plugin` | Runs `setup_dev_venv` for this plugin automatically first (non-fatally -- a failure there is reported as `venv_setup_error` but never blocks what follows), then registers, installs, and starts it on the real hub -- the one tool in this flow that isn't purely local; always confirm with the customer first. Refuses with a `"conflict"` response if this plugin's `nsid` is already registered and/or installed, rather than silently duplicating/re-installing. After persisting the host-assigned `nsid` into `server_entry.json`, also notifies the platform of that change, non-fatally, as `files_changed_notify_error`. |
| `update_registered_plugin` | Resolves a reported conflict: pushes the current `server_entry.json` to the host in place (update, not create); also syncs to the installed record automatically if installed. Also notifies the platform after re-persisting `server_entry.json`, same non-fatal `files_changed_notify_error` convention. |
| `delete_registered_plugin` | Resolves a reported conflict the other way: deletes the registration entirely (and the hub's own on-disk files for it) and clears the locally-known `nsid`, so the next `install_generated_plugin` call registers fresh. A real, permanent delete, gated by the identical code-enforced two-call confirm (`confirmed: true`) as `delete_plugin` -- which itself only takes effect if the developer's literal next reply was exactly `YES` (all caps), verified independently in code. Also notifies the platform after clearing the nsid from `server_entry.json`, same non-fatal `files_changed_notify_error` convention. |
| `setup_vscode_debug_config` | Local/dev-testing only: call after `install_generated_plugin`. Copies the real `PG3INIT` value from `/usr/local/etc/rc.d/plugin_<profileNum>` into a local `.iox_env`, and writes a `.vscode/launch.json` pointing at it, for attaching a local VS Code/debugpy debugger with the same identity the real process uses. Always overwrites both files. Also gates a separate VS Code *Remote* hub-side setup once per workspace -- asks for confirmation (`needs_confirmation`/`question`) the first time, or whenever `force` is passed, then on a follow-up call with `confirm_vscode_remote` either runs it and returns Remote-SSH instructions (using the hub's real detected IP/name) on success, or skips it. Refreshes permissions once after all writes in the call, same non-fatal `permissions_refresh_error` convention. Also notifies the platform of every file written this call, same non-fatal `files_changed_notify_error` convention. |
| `setup_github_repo` | Local/dev-testing only: one-time version-control bootstrap, plain `git` only -- `git init`, write/merge `.gitignore` (always excludes `.iox_env`'s live secret before the first commit), first commit, link an existing remote (`remote_url` -- the developer must create it themselves; this tool never creates one), first push. Idempotent -- safe to re-call later to commit/push whatever changed. Confirm with the customer first; not code-enforced. Never refreshes OS permissions -- its `.gitignore`/`.git` output is version-control metadata the hub never executes. |
| `setup_github_ssh` | Local/dev-testing only: sets up this system's SSH access to GitHub when it isn't already working, so `setup_github_repo`'s push succeeds. Defaults to a per-repo deploy key (pass `remote_url`; the developer must create the empty repo first and tick "Allow write access" when adding the key); `key_scope="account"` offers an account-level key instead. Requires the person to be signed in and `github_email` to equal their signed-in email, otherwise refuses with `instructions` text. Returns `configured` (with `ssh_remote_url` to hand to `setup_github_repo`), `needs_key_upload` (public key plus instructions -- re-call after the developer adds it), or `error`. Idempotent. Confirm with the customer first; not code-enforced. Never creates a repository or uploads the key itself. |
| `package_generated_plugin` | Builds `dist/<plugin-name>-<version>.tar.gz` -- the artifact that will eventually be submitted to the plugin store (submission itself is a separate, not-yet-built step). Walks the whole plugin directory and excludes a known-bad set rather than only including what `generation_inputs.json` recorded, so a hand-added extra file is still packaged. Always excludes `server_entry.json`, `sources.md`, `context.md`, `tests/`, `generation_inputs.json`, `persist/`/`data/`, `.venv/`, `__pycache__/`, `.git/`, `.vscode/`, its own `dist/` output, and anything secret/key/certificate/temp-file-shaped -- and refuses to write anything if a configured secret value turns up in any included file's content. Archive members are flat, no top-level directory. Always overwrites any prior archive for the plugin. Refreshes permissions and notifies the platform of the archive file, same non-fatal conventions as everything else here. |
| `regenerate_plugin_boilerplate` | Local/dev-testing only: re-renders `plugin.py`/`main.py`/`version.py`/`install.sh` with today's template code, reusing the `override_bodies`/`authorize`/`ai_enabled`/etc. recorded in `generation_inputs.json` -- how an already-generated plugin picks up a template/tooling fix without a full regenerate. Also doubles as the cheap path for a pure version bump: pass `version` (optionally with `iteration_note`) to update `generation_inputs.json` and append a `context.md` entry with none of `generate_plugin_scaffold`'s evidence/profile/secret-scan machinery, since a version bump introduces no new authored content. Requires `generation_inputs.json` (plugins generated before this tool existed need one `generate_plugin_scaffold` call first). Never touches `server_entry.json`/`profile.json`/README/tests/node-class files. Refreshes permissions once after writing, same non-fatal `permissions_refresh_error` convention. Also notifies the platform of every file written, same non-fatal `files_changed_notify_error` convention. |
| `detect_usb_device` | Diffs a before/after shell-command snapshot pair to extract a plugged-in device's vendor/product id, for plugins needing direct hardware access. |
| `mdns_search` | Searches the eisy's local network over mDNS/Bonjour for given `service_types` (e.g. a printer's `_ipp._tcp`, `_printer._tcp`, `_pdl-datastream._tcp`) or, with none, for everything online. Each result is `{service_type, instance, host, port, addresses, txt}`. No polyglot or daemon needed; the eisy's default interface only. An empty result means nothing answered in time. |

Developer-authoring tools (authored in this package):

| Tool | Description |
|---|---|
| `validate_profile` | Parses a Dynamic Profiles JSON document with `nucore`'s own profile loader and reports structural problems, including every property id's format and every editor range's UOM consistency. Purely local. See `src/nucore/schemas/README.md` for the JSON Schema equivalent of the shape this validates. |
| `lookup_uom` | Searches the Unit of Measure catalogue by keyword. Purely local. |
| `lookup_property_id` | Searches the standard NodeDef Property id catalogue (`ST`, `CLITEMP`, `CLIHUM`, ...) by keyword -- use before inventing a custom property id. Purely local. |

Deliberately excluded: `buy_plugin`/`delete_plugin`/`list_store_plugins`/`list_purchased_plugins`
(marketplace-only concerns) and the customer tool set's own `install_plugin` (a purchase-flow stub
that hands back a URL rather than installing anything -- `generate_plugin_scaffold` +
`install_generated_plugin` are the real local-dev generate/install path).

## Using `nucore-ai` itself as a dependency

A generated plugin isn't limited to its own discovered nodes -- it can add `"nucore-ai"` to
`server_entry.extra_requirements` and construct `IoXWrapper` (`src/iox/iox_wrapper.py`,
`poly=self.poly`) from an override body for reach across anything already configured on eisy
(devices, scenes, programs, variables, events) -- an ordinary third-party-API dependency, not a
new scaffold mode. See `prompt/system_prompt.md`'s "Using `nucore-ai` itself as a dependency" for
the one plugin-specific wiring detail; `nucore`/`iox`'s own source is the API reference, not
duplicated here.

## Tests

`tests/unified/plugin_authoring/` -- one file per module above
(`test_dispatch.py`, `test_evidence_ledger.py`, `test_search_result_enrichment.py`,
`test_path_confinement.py`, `test_profile_authoring.py`, `test_discovery.py`, `test_workspace.py`,
`test_scaffold.py`, `test_install.py`, `test_device_detection.py`, `test_dev_venv.py`,
`test_vscode_debug.py`, `test_github_repo.py`, `test_github_ssh.py`), network mocked throughout.
