# Plugin authoring — design decisions and implementation history

> Living history doc: research → design → what actually shipped, for the `plugin_authoring`
> tool set and the dev-tooling research that led to it. Consolidated from `plugin_dev_tooling.md`,
> `ai_plugin_authoring_pipeline.md`, `impl_plan.md`, and `plugin_authoring_p4_impl.md` (originals
> archived under `legacy/`). Where an earlier doc's design was superseded by what actually
> shipped, this says so explicitly rather than presenting the superseded version as current.

See also: [Domain and plugin models](domain_and_plugin_models.md) · [APIs](plugin_apis.md) ·
[Lifecycle and runtime](plugin_lifecycle_and_runtime.md)

## Current status

**Shipped and tested** (full suite green on the `plugin_authoring` branch): the merged
developer-testing + customer-facing-authoring tool set (`src/unified/plugin_authoring/`,
renamed in place from `unified.dev_tools`), covering all of Phases 1-7 below plus everything in
Stages 1-6 of the Phase 4 scope — discovery (store/GitHub/web search, with native Claude search
support), workspace recall, full scaffold generation (profile/code/tests/README/
`server_entry.json`, OAuth placeholders, AI-tool wiring, a `data/` directory for anything a
generated plugin needs to persist), real local install (register → install → start), and
USB/serial hardware detection. Since Phase 4's own "Shipped" note was written, the system prompt
and both `plugin_authoring` READMEs were rewritten to cover all 17 tools and the merged
developer+customer audience (they previously only documented 7 developer tools and claimed no
install path existed); `validate_profile` gained a UOM-table cross-check that catches an
*existing*-but-wrong UOM paired with the wrong range shape, not just a missing one; and the
generated plugin's bootstrap was fixed to actually call `polyglot.updateJsonProfile()` on
startup — before that fix, every generated plugin (including the first real one produced)
installed and started with no profile registered with the hub at all, since writing
`profile.json` to disk never did anything by itself (see
[Domain and plugin models](domain_and_plugin_models.md) §6).

A direct comparison of the generated `authorize=True` wiring against the installed
`udi_interface` package's own OAuth source (not just its docs) found that OAuth support, while
present since Stage 2, was non-functional in practice: `__customNSHandler` forwarded the `CUSTOMNS`
`"oauth"` key to `oauthService` but never the `"oauthTokens"` key it resends on every restart, so a
previously-authenticated user's tokens were never reloaded; `__oauthHandler` never called
`oauthService.oauthHandler(token)` at all, so even a brand-new authentication was silently
discarded; and even with both fixed, nothing re-invoked `start()` once the human got around to
authenticating, since `__start`'s own 10s `configDone` wait gives up long before that realistically
happens. All three are fixed (see stage 8) — `start()` now always runs exactly once, regardless of
which of the three paths (on-time `configDone`, a delayed one, or a later `OAUTH` event) first
observes a real access token. The `oauth` config was also completed: `name`/`parameters` were
missing from both the schema and (`name`) from validation entirely.

## 1. Developer tooling research (`plugin_dev_tooling.md`)

**Ecosystem research**, done live (GitHub, UDI's own wiki/PyPI/VS Code Marketplace), since the
plugin-developer experience lives entirely outside this repo. Found the official Python starter
template (`udi-poly-template-python`), the `udi_interface` PyPI package (whose `API.md`
documents the Dynamic Profiles API), several community plugins, and UDI's own practical wiki
pages (node-server tutorial, testing/debugging, packaging for distribution).

**`ioxplugin` + `iox-vscode-plugin`** — both real, actively maintained, both this project's own
prior tooling (same author). `ioxplugin` (Python, PyPI) generates the **classic static PG3
profile tree** (`nodedef.xml`/`editor.xml`/`nls`) plus AST-generated Python stub files from a
`*.iox_plugin.json` input — it never touches the Dynamic Profiles JSON format at all.
`iox-vscode-plugin` is a VS Code extension wrapping `ioxplugin`'s codegen with schema-backed
JSON authoring and a real breakpoint/step-through debug loop (confirmed by the team; not
independently line-verified).

**Decision: both frozen, not extended.** The static-XML format they generate is itself
runtime-obsolete — IoX regenerates any static profile files a plugin ships into Dynamic Profiles
and removes the static files, so static-XML generation is a bootstrapping shim the platform
already routes around. A new, Dynamic-Profiles-focused core was built instead, reviewed against
both tools' source and *selectively* carrying forward only the JSON Schemas (the single
highest-value asset — chiefly `iox-vscode-plugin`'s `uom.schema.json`, a ready-made UDI
UOM table, and its general editor-shape pattern) — restructured to validate the Dynamic Profiles
shape, not copied as-is. Explicitly dropped: the `ast`/`astor` code-generation engine (an LLM
generates Python stub code directly — no AST templating needed) and the static-XML/NLS emission
layer entirely.

**Difficulty assessment**: moderate-to-high, but not because the programming model is hard (a
simple subclass pattern, roughly a day's work to understand). The real friction is
environmental — no testing without a physical hub exists anywhere, official or community;
real-world plugins still hand-author/generate static XML despite the better JSON API existing;
and a scaffolding tool does exist, it just targets the older format.

**Recommendation** (confirmed, sequencing below): (1) build the new Dynamic-Profiles-focused
core, carrying forward only the restructured JSON Schemas — **done**, see
[Domain and plugin models](domain_and_plugin_models.md) §12; (2) build a web/AI-assisted flow in
eisy-ai on top of it — the primary near-term target, since this persona (non-technical, building
a local plugin for their own eisy, which is the hub eisy-ai already runs on) has no
personal-hardware gap to solve — **this is what `plugin_authoring` is**; (3) a CLI for the new
core, sequenced after (2), confirmed in scope but not yet built; (4) a VS Code front-end for the
new core, explicitly deferred, not scoped; (5) a personal-hardware-gap fix (simulator, or
remote/shared real-hub access, Claude-Code-Remote-Control-style) for CLI/IDE-based development —
runs independently, doesn't block (1)-(3), not yet designed.

## 2. The early pipeline design (`ai_plugin_authoring_pipeline.md`) — what carried forward, what didn't

This was the original end-to-end design for "Front-end 3" above: describe a device, get a
working plugin, fully automated through install → pytest simulation → live validation against
the real hub, with three named terminal failure modes (**E1** no usable public API, **E2**
pytest never passes after 3 fix attempts, **E3** live validation never passes after 3 fix
attempts).

**What it correctly identified as already available**: the `AgenticLoop` tool-calling
infrastructure, `validate_profile`/`lookup_uom`, `configure_plugin`/`plugin_ops`, the
ordinary device command-dispatch path (no plugin special-casing), and eisy-ai's own hub-side
access meaning no simulator gap for this persona specifically. **The one real blocker it found**:
no automatable local-install path existed (`install_plugin` was, and still is for the
*marketplace* flow, a URL-handback stub) — it recommended starting with a human-in-the-loop
install (hand the user a link, poll for completion) rather than blocking everything on building
real local-store automation first.

**What actually shipped is simpler than this design, by deliberate choice — stated plainly so
nothing here is mistaken for describing the current system:**
- **No retry-budget orchestrator/state-machine was built.** The pipeline's Stage 5-6 envisioned
  a driver sitting above the chat loop tracking attempt counters across an automated
  generate→test→fix→retry→live-validate loop (capped at 3 attempts per stage). What shipped
  instead is two discrete, conversational tools — `generate_plugin_scaffold` and
  `install_generated_plugin` — called explicitly, turn by turn, with the human (model + customer)
  as the retry loop. There is no Stage 5 (automated pytest-against-mocked-external-API
  generation and retry) and no Stage 6 (automated live-IoX command/response validation with
  retry) in the shipped tool set at all.
- **Local install was resolved via option (a), not the recommended (b)**: `install_generated_plugin`
  really does register → install → start a plugin directly (Phase 4, Stage 3 below) — the
  human-in-the-loop fallback this doc recommended starting with was superseded once Phase 4
  built real local-store automation.
- **Still genuinely open today** (survived from this doc's §4, independent of the
  never-built orchestrator): the **blast radius of generated code** — this whole feature's
  premise is LLM-generated code calling an arbitrary third-party API, executed on the user's
  real eisy under the same elevated access any marketplace plugin gets, and nothing here grants
  it more, but nothing sandboxes it further either; and **cleanup on terminal failure** — a
  failed or abandoned generation can leave a plugin installed-but-never-started, and neither
  `install_generated_plugin` nor anything else automatically uninstalls it (`delete_plugin` is
  still a URL-returning stub for the marketplace flow, not a direct action usable here either).
  Both remain unaddressed design gaps, not resolved by anything that shipped.

## 3. The prototype implementation plan (`impl_plan.md`) — Phases 1-7

**Problem and approach.** Renamed the existing developer-facing `unified.dev_tools` tool set to
`unified.plugin_authoring` in place (a merge, not a new parallel package) and extended it to also
serve a non-technical customer: focused intake questions, check the NuCore plugin store first and
recommend a viable existing plugin rather than generating a duplicate, and — only if the customer
explicitly wants a custom plugin — seek credible implementation evidence through a bounded
fallback chain. Never invents undocumented API behavior; creates no files when no credible source
is available. For a viable custom request, generates a scaffold (Dynamic Profiles JSON, Python
backend, pytest tests, README) using the wire-format shape, not the nested catalog shape. The
prototype never installs/starts/executes/live-tests generated code **without being asked** —
installing is a separate, explicitly-confirmed tool call (Phase 4, Stage 3), not an automatic
step after generation.

**Decisions confirmed with the user**:
- Output goes to a customer-selected directory restricted to a configured allowed root
  (`--plugin-output-root`).
- A viable store match is recommended first and the flow stops; a custom plugin is generated only
  if the customer asks to continue.
- Fallback order after no viable store match: (1) GitHub search — callable any time, not a
  required first step; (2) web search — Claude's own native `web_search` when the resolved
  provider is Claude (no second API key), otherwise a configurable engine (`--search-engine
  brave|tavily`, key via `SEARCH_ENGINE_API_KEY`, env-var-only, never in `runtime_config`) — a
  GitHub result surfacing through *either* path gets the same license check; (3) ask the customer
  for URLs; (4) if nothing credible turns up, report why and create no files.
- Public plugin source is a baseline only after license/quality/compatibility vetting; preserve
  notices, never copy incompatible or unlicensed code.
- Existing output files: warn and require explicit confirmation before overwriting.
- Never put customer credentials/secrets in search queries, generated source, prompts, or logs;
  generated code uses configuration placeholders.

**Wiring**: a tool set is plain constructor injection into `UnifiedRuntime` — nothing registers
it. `_resolve_tool_set(tool_set, nucore_interface)` returns `(tool_spec_paths, dispatch,
system_prompt_builder)`; `customer` returns `(None, None, None)` and gets the runtime's built-in
defaults, so every `plugin_authoring`-only change is additive and verified unreachable from the
customer path. The dispatch is a **per-connection factory**, not a shared closure — each
connection/session gets its own fresh `EvidenceLedger`, so one customer's evidence can never
satisfy another's "credible source" check.

**Phases** (all shipped; see "Current status" above for what's been added since):
1. **Skeleton and runtime wiring** — the `dev_tools`→`plugin_authoring` rename in place,
   `--plugin-output-root`, the per-connection dispatch factory.
2. **Discovery tools** — `search_store_plugins`, `search_github_plugins`, `search_web`/native
   Claude search, `fetch_reference`, the `EvidenceLedger`. The original "GitHub must be tried
   before web search" sequencing rule was later **removed** (a Claude-native web search call is
   a server-side tool the dispatch layer never sees invoked, so that rule couldn't be enforced
   once native search existed) and replaced with uniform domain-based classification: any
   `github.com` URL surfacing from *either* path gets the same license-vetting treatment,
   regardless of which tool found it.
3. **Workspace discovery** — `list_generated_plugins`/`read_generated_plugin`, local-disk-only,
   always registered (no key/engine gating), so a returning customer's prior work is
   discoverable.
4. **Scaffold generation** — see Phase 4 full scope below; this phase's original draft (profile
   validation bridging the wire/catalog shapes, output confinement, overwrite-consent flow) was
   superseded by a substantially larger rewrite once real local install/OAuth/AI-tool-wiring/
   hardware-detection requirements were confirmed.
5. **Prompt** — non-technical-user framing: focused intake, store-first recommend-and-stop, the
   fallback ladder with no fabricated API behavior, no secrets in queries or code,
   generation-only unless install is explicitly confirmed. Later rewritten in full (see Phase 4
   section and "Current status") once the tool set's actual scope outgrew the original 7-tool
   prompt.
6. **Tests** (`tests/unified/plugin_authoring/`, network mocked throughout).
7. **Documentation** — `plugin_authoring/README.md` and the top-level README's tool-set section,
   kept in sync with the actual shipped tool list (also later rewritten in full, see "Current
   status").

**Research and safety notes**: bound automated research (caps per tier), stop once evidence is
sufficient, report source links and vetting rationale; no writes outside the allowed root, keep
output in a dedicated directory, confirm before replacing; generated Python and external
repositories are untrusted — not imported or executed during discovery or generation, no contact
with external device APIs; generated profiles must be the wire format, tested as such explicitly.

## 4. Phase 4 full scope (`plugin_authoring_p4_impl.md`) — real scaffold generation, local install, OAuth, AI-tool wiring, hardware detection

This phase **reversed** the original prototype's "generation-only" principle (confirmed with the
user): the tool set actually registers, installs, and starts a generated plugin locally, not
just writes files for a human to finish. It also fully retires `ioxplugin` as even a structural
reference — everything salvaged from reading it (the real `subscribe()` event map, the
override-method contract, the OAuth mechanics) was independently re-verified against the
actually-installed `udi_interface` package and [the Plugin API](plugin_apis.md), not trusted on `ioxplugin`'s
say-so. One real bug was caught this way and *not* carried forward: `ioxplugin`'s own template
never wires the `OAUTH` subscription (left commented out).

**Explored and confirmed against the real, installed `udi_interface` v3.4.5** (introspected, not
assumed): the real `Node`/`Interface` method surface (`setDriver`, `reportCmd`, `start`, `ready`,
`runForever`, `subscribe`, `addNode`), and the real event constants
(`START/STOP/CONFIG/CONFIGDONE/CUSTOMPARAMS/POLL/ADDNODEDONE/DELNODEDONE/CUSTOMNS/CUSTOMDATA/
DISCOVER/BONJOUR/OAUTH`). `CUSTOMREQUEST`/`customResponse`/`customResponseError` aren't present
in this pinned version but are confirmed real/required for AI-enabled plugins — generated against
the contract given, not the locally-pinned version's gap. `udi_interface.OAuth(polyglot)` is a
real, independent config/token client: config arrives via `CUSTOMNS` (`key='oauth'`;
`auth_endpoint`/`token_endpoint`/`client_id`/`client_secret`/`addRedirect`/`addScope`/`scope`/
`token_parameters`), fresh tokens via the separate `OAUTH` topic, `getAccessToken()`
auto-refreshes.

**mDNS/Bonjour** (`server_entry.mdns_enabled`, independent of `server_entry.discover`, which only
adds a UI Discover button that fires `DISCOVER`): the plugin calls `Interface.bonjour(type,
subtypes, protocol)` (verified against `udi_interface` 3.4.9: `type` str|None, `subtypes` list|None,
`protocol` `"tcp"`/`"udp"`/None; `TypeError`/`ValueError` on bad input) and the platform replies
asynchronously with a `BONJOUR` event. The generated Controller gets a `search_mdns(...)` wrapper
and a `__bonjourHandler` that forwards to the required `handle_mdns_results(self, results)`
override. `udi_interface` publishes the event item as-is and defines no shape; the `{"command":
"bonjour", "mdns": [...]}` envelope comes from `ioxplugin`'s template and is unconfirmed on a real
eisy, so the handler unwraps it defensively. Whether `bonjour()` needs any platform-side flag is
also unconfirmed.

The authoring agent's own `mdns_search` tool (`handlers/mdns.py`) deliberately does **not** use
that path. It browses with `mdns_client.py`, a stdlib-only mDNS client in the same style as the
`hp_printer` plugin: queries go out from an ephemeral UDP port with the unicast-response bit set
(never binding 5353, which the eisy's `mDNSResponderPosix` owns), because the platform's polyglot
connection is not available to the shared `IoXWrapper` in eisy-ai (it is built with `poly=None`),
and the `dns-sd`/`avahi-browse` clients cannot reach any daemon on the eisy. Its results are
`{service_type, instance, host, port, addresses, txt}`, which are *not* the shape of a plugin's
`BONJOUR` event.

`PUT /api/plugins/store/local/entry` is the authoritative local-dev-plugin parameter set (see
[APIs](plugin_apis.md)). `customParams` is the config *schema* the plugin author defines; actual
*values* are filled in later by the customer via `configure_plugin`. `shortPoll`/`longPoll` are
dedicated fields, updatable later via `POST /api/plugin/:profileNum/config`. `devd` is a
`devd.conf`-style hardware-attach rule (`UDX_OWNER_PLACE_HOLDER`/`UDX_PERMISSION_PLACE_HOLDER`
substituted by the platform at runtime). Neither `NuCoreInterface` nor `IoXWrapper` had a method
for local-store registration/install before this phase — built fresh.
`IoXWrapper.configure_plugin` was an unimplemented stub despite the tool already calling it, and
the real custom-param-*values* endpoint turned out to be `POST
/api/plugin/:profileNum/custom/customparams`, not `/config` (`/config` is
`{shortPoll,longPoll,allowIsyAccess}` only) — fixed as part of this phase since Stages 3-4
directly depend on it working, not as an unrelated audit finding.

**Design decisions**: `plugin.py` is a **hybrid**, not 100% free LLM text — a deterministic
skeleton (tool-generated `__init__` + private wiring methods, the exact verified `subscribe()`
calls, conditionally including `CUSTOMNS`/`OAUTH`/`CUSTOMREQUEST` wiring per the spec's
`authorize`/`aiTools` flags) with LLM-authored override-method **bodies only** spliced in — the
same shape `ioxplugin`'s own template used, reusing that shape, never its package or a generic
AST-templating engine. `main.py`/`version.py` are fully tool-generated (bootstrap boilerplate is
nearly identical for every plugin — no reason to risk LLM variance there).
`server_entry.json` is a 5th generated artifact, the exact `PUT .../store/local/entry` body —
`oauth`/`aiPrompt`/`aiTools`/`devd` keys present only when the spec actually calls for them.
OAuth secrets are **always** placeholders at generation time (never real values in
`server_entry.json`'s `oauth` field — real values arrive post-install via `configure_plugin
(key="oauth")`), the same principle as every other secret-handling rule in this tool set.
`devd` is generated only when the spec says the device needs direct serial/USB access — most
API/cloud-service-backed plugins never touch it. `run_shell_command` is reused into
`plugin_authoring`'s dispatch (like the four plugin-lifecycle tools already are), needed for
Stage 6's device detection.

**Stages, all shipped and tested**:
1. **Backend plumbing** — `register_local_plugin`/`install_local_plugin` on `NuCoreInterface`/
   `IoXWrapper`; the `configure_plugin` fix above, generalized to accept a `key` parameter
   (defaulting to `"customparams"`, also serving Stage 4's `key="oauth"` case).
2. **Full artifact generation** — `plugin_skeleton.py` (deterministic half:
   `render_init`/`render_private_wiring_methods`/`render_main_py`/`render_version_py`,
   plus always setting `self.persist_dir` and, as of this session, sending the profile via
   `updateJsonProfile()` on every startup — see "Current status"); `handlers/scaffold.py`'s
   `generate_plugin_scaffold`, with a six-guard sequence (location confinement; evidence
   required; profile validation, reusing `validate_profile` exactly; override-method/AI-tool-name
   allowlist; `ast.parse` round-trip on the *assembled* `plugin.py`, confirming every expected
   override actually lands inside the class, not beside it; secret-guard scan of every
   LLM-authored piece plus `server_entry`, with placeholder enforcement for OAuth secrets) and an
   overwrite flow (conflict list on the first call, proceed only with `confirm_overwrite: true`;
   `context.md` is the one exception, append-only, never part of the conflict check).
3. **Real registration, install, and start** — `install_generated_plugin`: reads
   `server_entry.json` → `register_local_plugin` → `install_local_plugin` → resolves the real
   `plugin_id` via `list_installed_plugins` → `plugin_ops(start)`. Deliberately a separate tool
   from generation, not a fused step — lets the model/customer review generated artifacts before
   anything touches the real hub, and lets this tool alone be re-called if only install/start
   failed.
4. **OAuth wiring** — covered by Stage 2's own `authorize` conditional; no separate code. (A
   token-persistence/retry correctness bug in this wiring was found and fixed later — see
   "Current status" and stage 8.)
5. **AI-tool wiring** — covered by Stage 2's own `ai_enabled` conditional
   (`CUSTOMREQUEST`/`handle_custom_request`, dispatch by `tool_name`,
   `customResponseError`/`customResponse` matching the canonical pattern); every declared AI tool
   must have a matching dispatch helper and vice versa — one without the other is a guard
   failure, not a silent gap. Expected to be the exception, not the default, for ordinary
   device/API-integration plugins.
6. **`devd`/hardware detection** — `detect_usb_device`: a thin diffing utility over two
   shell-command snapshots (before/after the customer plugs the device in), extracting
   vendor/product id for `server_entry.devd`. Never runs a shell command itself —
   `run_shell_command` does that.
7. **Webhook wiring** — covered by Stage 2's own `webhook_enabled` conditional
   (`WEBHOOK`→`handle_webhook`, an unconditional `self.poly.webhookStart()` call in `__init__`, and
   a matching `{"enableWebhook": True}` option passed into `main.py`'s `Interface(...)`
   construction — confirmed against the installed `udi_interface` package that `send()` only
   enqueues, so there's no connection-ordering reason to gate this behind `configDone` the way
   OAuth's token check is). `handle_webhook` is required in `override_bodies` whenever
   `webhook_enabled` is true, the same "generated together" rule Stage 5's AI-tool helpers use.
   `requirements.txt`'s `udi_interface` floor was also bumped from `>=3.0.57` to `>=3.4.7` for
   every generated plugin (not just webhook ones), matching this repo's own pinned version.
   Expected to be rare, like `ai_enabled` — most integrations only poll or call out, never receive
   inbound pushed calls.

   Modeled on the `ring` plugin (UniversalDevicesInc/ring), a `webhook_enabled` plugin also gets
   tool-generated support (`plugin_skeleton.render_webhook_support_methods`, never LLM-authored):
   `WEBHOOK` is subscribed to a generated `_webhookHandler` that checks a per-process random secret
   (`self.webhook_secret`, accepted as a `pragma` header or query parameter; opt out with
   `server_entry.webhook_verify_secret: false`) and only then calls `handle_webhook`;
   `self.webhook_url()` builds the portal postback URL (`https://<self.webhook_host>/api/eisy/pg3/webhook/noresponse/<uuid>/<profileNum>`);
   the portal is never guessed from the store but is the developer's explicit choice, the required
   `server_entry.webhook_host`: `my.isy.io` or `dev.isy.io` (fixed class attribute), or `configurable`,
   where the tool injects a reserved `webhook_host` custom parameter (seeded `my.isy.io`, documented
   by a paragraph appended to `custom_param_docs`, rejected if the author also lists it) and a
   generated `_webhookParamsHandler` on `CUSTOMPARAMS` accepts only those two portals (anything else
   logs an error and falls back to `my.isy.io`). `generation_inputs.json` stores only the author's
   own `customParams`/docs, so regeneration re-derives the injected pieces and never doubles them; a
   plugin with the test button but no stored `webhook_host` (generated by 4.5.0) makes
   `regenerate_plugin_boilerplate` ask for a choice and a full regeneration. A reserved Controller
   property `WEBHOOK_TEST`, editor `ED_WEBHOOK_TEST` and command `WEBHOOK_TEST` (injected into the
   profile next to `ST`, idempotently, and stripped when `webhook_enabled` is false) back a "Test
   webhook" button that POSTs to the plugin's own URL and waits for it to return through the portal
   (0 not tested, 1 testing, 2 success, 3 timeout, 4 failure, 5 remote connection offline = HTTP 503,
   6 not authorized = HTTP 423). `regenerate_plugin_boilerplate` never touches `profile.json`, so it
   emits this only for a plugin whose stored profile already has the reserved `WEBHOOK_TEST`
   command; older webhook plugins keep the direct `handle_webhook` subscription until fully
   regenerated.
8. **File Manager (`fileManager`)** — `server_entry.fileManager` creates `files/` (`self.files_dir`), the
   folder customers edit, upload to and delete from through eisy-ui's File Manager. It is persisted
   like `persist/`, but customer-accessible (`persist/` is for persisted state customers must not
   see). The host reports changes as a `FILES` event -- debounced (1s trailing edge) and batched into
   one ordered `changes` list of `{op, path, type, newPath?}` (`op`: created/deleted/renamed/moved/
   modified; `path`: `/`-prefixed, relative to `files/`, the old path for renamed/moved). Stage 2's
   `fileManager` conditional subscribes `FILES` to a tool-generated `__filesHandler` that forwards
   the list unchanged to the required `handle_files_changed(self, changes)` override inside a
   try/except. No sweep, no moving of files -- `files/` belongs to the customer.
   `handle_files_changed` is required in `override_bodies` whenever `fileManager` is true, and
   `regenerate_plugin_boilerplate` refuses, rather than stubs, when a stored `fileManager` plugin has
   no such body.
9. **OAuth2 token-lifecycle fix** — three bugs in Stage 2's `authorize` conditional, found by
   diffing the generated wiring against the installed `udi_interface` package's own OAuth source
   rather than just its docs. `__customNSHandler` now forwards both `"oauth"` and `"oauthTokens"`
   `CUSTOMNS` keys to `oauthService` (previously only `"oauth"` — the saved-tokens key PG3 resends
   on every restart was silently dropped, so re-authentication was required after every restart).
   `__oauthHandler` now calls `self.oauthService.oauthHandler(token)` (previously it only logged —
   a fresh authentication's token was discarded immediately, so OAuth never worked at all even on
   first use). And `__start`/`__configDoneHandler`/`__oauthHandler` now all funnel through a new,
   idempotent `__runStartOnce` (guarded by `self.startCalled`, a `threading.Condition`-protected
   check-and-set) instead of `__start` alone calling `self.start()` — `__start`'s own 10s
   `configDone` wait permanently gives up long before a human realistically clicks "Authenticate",
   and even an already-authenticated restart can independently blow past that same window since
   `OAuth._updateRefreshTimer()`'s token-refresh HTTP call runs synchronously inside the same
   thread `CONFIGDONE` itself waits on. Whichever of the three paths first observes a real access
   token now runs `start()`, exactly once, regardless of ordering. Separately, `server_entry.oauth`
   gained the `name`/`parameters` fields the real PG3 Oauth Configuration schema always had but
   this tool never exposed, plus a guard requiring `name`/`auth_endpoint`/`token_endpoint` whenever
   `authorize` is true (previously unvalidated — a generated plugin's `oauth` config could be
   missing all three with no error at generation time).
9. **ST-property enforcement** — every nodedef except the Controller's own now needs exactly one
   property with `id == "ST"` (`validate_profile`'s new `_check_nodedef_has_st_property`), chosen
   by the model to match whatever "status" means for that device (current temperature for a
   thermostat, on/off for a relay, current level for a dimmer, ...); its `name` stays the real,
   descriptive name rather than being forced to "Status" the way the Controller's own auto-injected
   `ST` property is. A second, closely related check (`_check_no_duplicate_property_ids`) rejects
   any nodedef — Controller included — that declares two properties sharing the same `id`; this
   also closed a latent bug in `_ensure_controller_st_property`, which previously only overwrote
   the *first* author-supplied `ST`-id property on the controller and silently left a second one
   in place. The Controller nodedef is exempted from the "must have ST" check specifically in the
   standalone `validate_profile` tool, since its `ST` property is unconditionally injected later by
   `generate_plugin_scaffold` regardless of what's submitted, and the system prompt tells the model
   never to author it itself.
10. **main.py venv re-exec: skip condition and PATH fix** — `render_main_py`'s `.venv` re-exec
    previously skipped whenever the process was reparented to `init` (`_is_framework_launch`
    alone), on the assumption that this meant a real production install. But a developer's own
    `install_generated_plugin` test-on-hub goes through the identical rc.d/`init` reparenting, so
    that check alone wrongly skipped the re-exec there too, leaving the process on a bare system
    `python3` that never got `install.sh`'s `.venv`-installed dependencies. Fixed by adding a
    second check, `_is_framework_user` (`getpass.getuser().startswith("plugin_")`, independently
    defensive like the existing ppid check) — a real production service user is provisioned by the
    host framework and named accordingly, while a developer's hub test runs as their own account.
    The re-exec is now skipped only when both checks agree. Separately, `PATH` is now prepended
    with `.venv/bin` immediately before `os.execv` — `os.execv`'s own first argument already picks
    the right interpreter for that one call, but `argv[0]` is deliberately the bare string
    `"python3"` (for rc.subr's own service-identity matching), so anything downstream that
    re-resolves that name via `PATH` instead of the exact PID would otherwise find the system
    interpreter again.
11. **`runAs` default stays `"admin"`; Stage 10's username heuristic replaced with a direct
    import probe anyway** — `runAs`'s default was briefly changed to the handler's own OS
    account (`getpass.getuser()`) on the theory that it should match whatever account actually
    owns the files `generate_plugin_scaffold` just wrote, since `install_generated_plugin` never
    re-owns anything. That default was reverted back to the hardcoded `"admin"`; an explicit
    `server_entry.runAs` still overrides it, unchanged.

    That OS-account default, while it was in place, broke Stage 10's `_is_framework_user`
    heuristic (`getpass.getuser().startswith("plugin_")`): nucore-ai's own account can itself be
    `plugin_`-prefixed while nucore-ai is being developer-tested on a real hub (a
    polyglot-provisioned node-server account, same as any other plugin on this platform), so a
    generated plugin's `runAs` could default to a `plugin_`-prefixed value that *isn't* a true
    framework-provisioned production account for that specific plugin — tripping the heuristic
    and wrongly skipping the `.venv` re-exec, then crashing on `import udi_interface` (only ever
    installed into `.venv`, never system-wide, for a local-dev-store account). Fixed by dropping
    the username/launch-parentage heuristic entirely and checking the thing that actually
    matters instead: attempt `import udi_interface` without entering `.venv`; re-exec only if
    that fails. Self-contained, doesn't depend on any account-naming convention — kept even after
    the `runAs` default reverted, since it's strictly more direct than the heuristic it replaced.
12. **Permissions refresh after every batch of plugin-file writes** — a separate hub-side service
    fixes up OS file/ownership permissions for generated eisy-ai plugin files, but nothing told it
    when a batch of files had just changed, so a freshly generated or regenerated plugin could
    fail to run until someone manually fixed permissions. Fixed with a new `NuCoreInterface`
    method, `refresh_eisy_ai_permissions` (`POST /api/udx/rest/udx.sys.ops/eisyai.ops/
    refresh_permissions`, implemented directly on `IoXWrapper` -- two-layer `NuCoreInterface` ->
    `IoXWrapper` shape, not routed through `IoXDiagnostics`, since this is a plugin-authoring/
    dev-tooling hub call rather than a diagnostic -- using the same placeholder `"e=mc2"` body as
    the existing `udx.sys.ops` calls), called
    once -- never once per file -- after each of five file-write batches finishes:
    `generate_plugin_scaffold`, `setup_vscode_debug_config` (writes both `.iox_env` and
    `.vscode/launch.json` in one call), `regenerate_plugin_boilerplate`, and `setup_dev_venv`
    (its `.venv`/installed-dependencies tree is written via a shell command, not
    `Path.write_text`, which is why it was easy to miss on a first pass). A shared helper,
    `permissions_refresh.refresh_permissions_after_write`, normalizes the call so each of the
    four handler files stays a two-line insert. Non-fatal throughout, same precedent as
    `install_generated_plugin`'s automatic `setup_dev_venv` call: the files are already on disk
    by the time this runs, so a hub-side failure is folded into the result dict as
    `permissions_refresh_error` rather than treated as the write itself having failed.
    Deliberately *not* wired into `handlers/install.py`'s `server_entry.json` nsid rewrites (no
    new file is created there -- the file's permissions were already set when
    `generate_plugin_scaffold` first wrote it) or `setup_github_repo`'s `.gitignore`/`.git`
    writes (version-control metadata the hub never executes, unlike a broken `.venv` or a
    missing-executable-bit `install.sh`).
13. **Files-changed notification after every batch of plugin-file writes/removals** — a separate
    concern from item 12 above: the platform (eisy-ui and friends) needs to know when a plugin's
    on-disk files change at all, so it can re-read them, regardless of whether their OS permission
    bits also needed fixing. Fixed with a new `NuCoreInterface` method,
    `notify_plugin_files_changed` (`POST /api/plugin/code/files-changed`, body `{"paths": [...]}`
    of absolute paths — the platform resolves the nsid itself from each one) — implemented
    directly on `IoXWrapper`, not routed through `IoXDiagnostics`, since it's a sibling of the
    other direct `/api/plugin/...` calls (`plugin_ops`, `configure_plugin`,
    `handle_plugin_llm_result`), not a `udx.sys.ops` call. Called once per write/removal batch —
    never once per file, and a no-op on an empty batch — via a parallel shared helper,
    `file_change_notify.notify_files_changed`, folded into each result dict as
    `files_changed_notify_error`. A single batch endpoint only, same single-call-per-batch
    composition as item 12's `refresh_permissions_after_write`: wired into the same three
    content-writing call sites (`generate_plugin_scaffold`, `regenerate_plugin_boilerplate`,
    `setup_vscode_debug_config`), plus — unlike item 12 — all three places `handlers/install.py`
    rewrites `server_entry.json`'s actual content (`install_generated_plugin`'s nsid persist,
    `update_registered_plugin`'s re-persist, and `delete_registered_plugin`'s nsid-clear): item
    12 skips that file because its *permission bits* never need re-touching after the first write,
    but this feature cares about *content* changing, which genuinely happens at each of those
    three call sites. Deliberately *not* wired into `setup_dev_venv` (its `.venv` tree is written
    by a subprocess; the only path available in-process is the directory itself, not real files,
    and of low value to a code-browsing UI), `setup_github_repo`'s `.gitignore`/`.git` writes
    (version-control plumbing eisy-ui has no reason to read), or `handlers/install.py`'s other,
    pre-start-only `refresh_permissions_after_write` call (no file is written there at all).
14. **VS Code Remote ask-then-setup, gated inside `setup_vscode_debug_config`** — a second,
    separate hub-side service installs whatever packages are missing and configures the
    environment eisy-ai needs for VS Code *Remote* development (distinct from the local-debugger
    `.iox_env`/`launch.json` this tool already wrote). Exposed as `NuCoreInterface.
    setup_eisy_ai_vscode_remote` (`POST /api/udx/rest/udx.sys.ops/eisyai.ops/
    setup_vscode_remote`, same two-layer `IoXWrapper`-direct shape and placeholder `"e=mc2"` body
    as item 12's `refresh_eisy_ai_permissions`). Whether it has already succeeded is tracked once
    per `plugin_output_root` in `vscode_remote_config.json` (`vscode_remote_config.py`) — a
    separate file from `developer_config.json`, deliberately: that file's writer rebuilds its
    dict from scratch on every `configure_developer` call, which would silently drop an
    `vscode_remote_enabled` key stashed there instead. `setup_vscode_debug_config` checks this
    config right after resolving the plugin's `profileNum` (before touching its rc.d script): if
    it's missing, not `true`, or the caller passed `force` (mirroring `setup_dev_venv`'s
    skip-unless-force idiom, item 10's sibling), the call returns early with `{"stage":
    "vscode_remote_confirm", "needs_confirmation": true, "question": ...}` instead of writing
    anything — a plain relayed-boolean confirmation, the same lightweight pattern
    `generate_plugin_scaffold`'s `confirm_overwrite` uses, not the heavier code-enforced
    literal-`"YES"` delete-confirmation machinery (that's for irreversible actions; this is an
    idempotent, re-runnable setup call). A follow-up call with `confirm_vscode_remote: true/false`
    then either calls `setup_eisy_ai_vscode_remote` and records the outcome (`true`/`false` into
    `vscode_remote_config.json`), or skips it — either way falling through to the unconditional
    `.iox_env`/`launch.json` write already there. On success, the result's `vscode_remote.
    instructions` field gives ready-to-relay VS Code Remote-SSH setup steps, including an
    `~/.ssh/config` `Host` block built from the hub's own real `"Network Interface IP"`/`"Friendly
    Name"` (already returned by `get_full_system_config()`'s `/desc` fetch — no new hub-side
    lookup needed), never a hardcoded example IP. The new config file is included in the same
    batched `refresh_permissions_after_write`/`notify_files_changed` calls this handler already
    makes for `.iox_env`/`launch.json`, only when it was actually (re)written this call.
15. **`setup_github_ssh`: deploy key by default, gated on the signed-in user's email** — `setup_github_repo`
    only runs plain `git push` and relies on SSH access that nothing set up, so a first push failed
    in a way the developer had to debug by hand-running `ssh-keygen`/`ssh-keyscan`/`ssh -T` through
    chat. `setup_github_ssh` does every automatable step and leaves only the one that can't be:
    adding the public key in GitHub's web UI (`needs_key_upload`, re-call to verify). Default scope
    is a per-repo **deploy key** (least privilege): GitHub rejects one public key on a second repo
    and plain `git@github.com` can't choose between keys, so each repo gets its own key file plus
    a marked `~/.ssh/config` Host alias (`HostKeyAlias github.com` keeps one `known_hosts` entry),
    and the returned `ssh_remote_url` uses that alias. `key_scope="account"` is the offered
    alternative (reuse or create the default key; reaches every repo on the account). Behaviors
    that differ from the hand-run steps: success is parsed from GitHub's "successfully
    authenticated" message because `ssh -T` exits 1 on success; `known_hosts` is only appended
    after the scanned ed25519 fingerprint matches GitHub's published one (and only if not already
    present); all ssh calls are `BatchMode`; commands get an explicit `HOME=` because
    `run_shell_command`'s child env has none; an existing private key is never overwritten. Gate:
    the person must be signed in and the supplied `github_email` must equal the signed-in user's
    email, else a refusal with plain-text `instructions` -- same two-level `get_user_id` semantics
    as `configure_developer` (no login concept on the MCP/CLI path skips the comparison). The email
    check is an attestation, not proof: SSH reveals only a GitHub username and GitHub hides most
    emails; a real check would need a GitHub token, deliberately out of scope along with creating
    the repo or uploading the key for the developer.
