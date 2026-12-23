"""Abstract interface and event-handling base for NuCore backends.

Defines :class:`NuCoreInterface` — the ABC that all concrete backends
(e.g. :class:`IoXWrapper`) must implement — and :class:`PromptFormatTypes`
which controls how device data is formatted into LLM prompts.
"""

from __future__ import annotations

from time import sleep
import threading

import asyncio
import uuid

from .device_event_listener import DeviceEventListener
from .profile import Profile
from .group import Group, GroupMemberType
from .node import Node
from .folder import Folder
from .nodedef import Property
from .cmd import Command
from typing import Any, Literal
from abc import ABC, abstractmethod
from utils import get_logger

logger = get_logger(__name__)

class PromptFormatTypes:
    """Constants for the two supported device-data prompt formats."""
    DEVICE = "per-device"
    PROFILE = "shared-features"


def _normalize_name(name: str | None) -> str:
    """Case/whitespace-normalize a display name for exact-match comparison."""
    return " ".join((name or "").strip().casefold().split())

class NuCoreInterface(ABC):

    def __init__(self, json_output:bool, formatter_type:str):
        self.device_structure_changed = True # flag to track if device structure has changed and needs refreshing
        self.routines_changed = True # flag to track if programs have changed so that we can refresh them
        # Tracks the hub's own _5 (System Busy Events) reports -- defaults to
        # not-busy since this only ever flips True on an actual observed
        # _5/"1" (DEVINTIX_SYSTEM_IS_BUSY_ACTION); a hub that never emits _5
        # at all (most of the time -- it's transient, not a heartbeat) should
        # never be treated as permanently busy for want of a signal. See
        # IoXWrapper._on_device_event for where this is actually set.
        self.system_busy = False
        self.is_subscribed = False
        self.formatter_type = formatter_type
        self.json_output = json_output
        #we manage all the objects and device information. Subclasses must fill these out upon refresh
        self.nodes = {}
        self.groups = {}
        self.folders = {} 
        self.rags = None
        self.summary_rags = None
        self.profile = Profile(timestamp="", families=[])
        self.all_routines: dict[str, Any] = {}
        self.condensed_routines: list = []
        # Variables (integer/state counters routines can reference), keyed
        # "<type>:<id>" (type 1=integer, 2=state) to keep the two id spaces
        # from colliding -- see _load_variables/variable_ops.
        self.variables: dict[str, Any] = {}
        self.condensed_variables: list = []
        self.json_output = json_output
        self._subscribe_thread: threading.Thread | None = None
        self._subscribe_lock = threading.Lock()
        self._event_listeners: dict[tuple[str, str, str | None], DeviceEventListener] = {}
        self._event_listeners_lock = threading.Lock()

    def get_groups_for_device(self, device_address: str, controller_only: bool = False) -> list[Group]:
        """Return all groups that contain the given device address.

        Args:
            device_address: Device/group node address to search for.
            controller_only: When True, only return groups where the device is
                a controller member.

        Returns:
            List of :class:`~nucore.group.Group` instances containing the
            device.
        """
        address = (device_address or "").strip()
        if not address:
            return []

        out: list[Group] = []
        for group in self.groups.values():
            if not isinstance(group, Group):
                continue

            member = group.members.get(address, None)
            if member is None:
                continue

            if controller_only and member.type != GroupMemberType.MEMBER_IS_CONTROLLER:
                continue

            out.append(group)

        return out

    def get_node(self, device_id: str) -> Node | Group | Folder | None:
        """Resolve a device_id (as emitted by the compact DEVICE DATABASE) to
        its real Node/Group/Folder object.

        Checks ``self.nodes``, then ``self.groups``, then ``self.folders`` --
        the same three-dict-fallback order used throughout ``IoXWrapper``
        (e.g. ``get_device_name``, ``_get_node_type``). ``device_id`` is
        decoded first (a no-op today, correct if id-encoding is ever turned
        on) so this stays compatible with the same ids the compact device
        database and every existing lookup already use.

        Returns:
            The matching ``Node``/``Group``/``Folder``, or ``None``.
        """
        # Deferred import: src/rag imports from src/nucore at module load
        # time, so importing it eagerly here would be a circular import.
        from rag.profile_rag_formatter import ProfileRagFormatter

        address = ProfileRagFormatter.decode_id(device_id)
        node = self.nodes.get(address)
        if node is None:
            node = self.groups.get(address)
        if node is None:
            node = self.folders.get(address)
        return node

    def resolve_property_id(self, device_id: str, name: str) -> str | None:
        """Exact-match a property display name (as read from the compact
        DEVICE DATABASE) to its real property id, scoped to this one
        device's own NodeDef.

        Case/whitespace-normalized exact match only -- never fuzzy. Never
        looks outside this device's own ``properties``, which is what keeps
        a name shared between a property and an accepts/sends command (a
        real, confirmed case in this system -- e.g. "On Level" is both a
        property and a command on the same device) from resolving
        ambiguously: the caller picks the namespace by which resolver it
        calls, the same way ``get_property``/``send_command`` are separate
        tools.

        Returns:
            The real property id, or ``None`` if no exact match was found.
        """
        node = self.get_node(device_id)
        if node is None or not getattr(node, "node_def", None):
            return None
        target = _normalize_name(name)
        for prop in node.node_def.properties.values():
            if prop.name and _normalize_name(prop.name) == target:
                return prop.id
        return None

    def resolve_command_id(
        self, device_id: str, name: str, direction: Literal["accepts", "sends"] = "accepts"
    ) -> Command | None:
        """Exact-match a command display name to its real ``Command``,
        scoped to this device's own ``accepts`` or ``sends`` list (never
        both combined, and never a device's ``properties`` -- same
        namespace-scoping rationale as :meth:`resolve_property_id`).

        Returns the matched ``Command`` object (not just its id) since
        callers need its ``.parameters`` to resolve/validate a value too.

        Returns:
            The matched ``Command``, or ``None`` if no exact match was found.
        """
        node = self.get_node(device_id)
        if node is None or not getattr(node, "node_def", None):
            return None
        commands = node.node_def.cmds.accepts if direction == "accepts" else node.node_def.cmds.sends
        target = _normalize_name(name)
        for cmd in commands:
            if cmd.name and _normalize_name(cmd.name) == target:
                return cmd
        return None

    async def _refresh_device_structure(self) -> bool:
        """
        Refresh device structure if necessary.
        Check for changes in device structure and update internal state if changes are detected.
        :return: True if device structure has changed, False otherwise.
        """
        if not self.device_structure_changed:
            return False #already refreshed no need to check again

        while not self.is_subscribed:
        ## subscribe to get events from devices
            self.subscribe_events(self._on_device_event, self._on_connect_callback, self._on_disconnect_callback)
            sleep(1) # wait a bit for the subscription to be established

        await self._load(include_profiles=True)
        self.device_structure_changed = False 
        return True

    @abstractmethod 
    async def _load(self, **kwargs):
        """
        Load devices and profiles from the specified paths or URL.
        :param kwargs: Optional parameters for loading.
        - profile_path: Path to the profile file. If not provided, will use the configured URL.
        - nodes_path: Path to the nodes XML file. If not provided, will use the configured URL.
        - dump: If True, dump the processed RAG documents to a file.
        - include_profiles: If True, include profiles in the loading process.
        """
        raise NotImplementedError("Subclasses must implement the _load method.")
    
    async def _refresh_routines_database(self):
        """
            Refresh routines (and variables) database if necessary.
            :return True if routines were refreshed, False otherwise.
            return is mandatory because we want to make sure the caller knows whether the routines were refreshed or not so that it can decide whether to refresh the prompt or not.
        """
        await self._refresh_device_structure() # make sure we have the latest device structure before refreshing routines
        if not self.routines_changed:
            return False # already refreshed no need to check again
        # Variables load first -- routines cross-reference which variables
        # they use (variable_names on each condensed routine), which needs
        # self.variables already populated. Both are gated by the same
        # routines_changed flag: variables and routines always refresh
        # together, no separate dirty flag needed.
        await self._load_variables()
        await self._load_routines() # load routines from the device
        self.routines_changed = False
        return True

    @abstractmethod
    async def _load_routines(self):
        """
        Load routines from the device and update internal state.
        :return: True if routines were successfully loaded, False otherwise.
        """
        raise NotImplementedError("Subclasses must implement the _load_routines method.")

    @abstractmethod
    async def _load_variables(self):
        """
        Load all variables (integer and state) from the device and populate
        self.variables/self.condensed_variables.
        """
        raise NotImplementedError("Subclasses must implement the _load_variables method.")

    def get_variable(self, var_type: int | str, var_id: int | str) -> dict | None:
        """Resolve a (type, id) pair to its variable record (see
        self.variables' "<type>:<id>" keying) -- parallel to get_node."""
        return self.variables.get(f"{var_type}:{var_id}")

    @abstractmethod
    async def send_commands(self, commands:list):
        """
        Send commands to the device using the nucore API.
        :param commands: A list of commands to send. Each command should be a dictionary containing the command details.
        :return: The response from the API or raises an error if the command fails.
        """
        raise NotImplementedError("Subclasses must implement the send_commands method.")

    @abstractmethod 
    async def create_automation_routine(self, routine:dict):
        """
        Create automation routines using the nucore API.
        """
        raise NotImplementedError("Subclasses must implement the create_automation_routine method.")

    @abstractmethod 
    async def update_routine(self, routine:dict):
        """
        Update an existing automation routine using the nucore API.
        """
        raise NotImplementedError("Subclasses must implement the create_automation_routine method.")

    @abstractmethod
    async def get_properties(self, device_id:str)-> dict[str, Property]:
        """
        Get properties of a device by its ID.
        
        Args:
            device_id (str): The ID of the device to get properties for.
        
        Returns:
            dict[str, Property]: A dictionary of properties for the device.
        Raises:
            NuCoreError: If the device_id is empty or if the response cannot be parsed.
        """
        raise NotImplementedError("Subclasses must implement the get_properties method.")

    @abstractmethod
    def get_device_name(self, device_id:str)-> str:
        """
        Get the name of a device by its ID.
        
        Args:
            device_id (str): The ID of the device to get the name for.
        
        Returns:
            str: The name of the device, or None if not found.
        """
        raise NotImplementedError("Subclasses must implement the get_device_name method.")

    @abstractmethod
    def get_device_id(self, device_str:str)-> str:
        """
        Get the id of a device by a string. It searches id first, if not by name 
        
        Args:
            device_str (str): The string to identify the device (either ID or name).
        
        Returns:
            str: The ID of the device, or None if not found.
        """
        raise NotImplementedError("Subclasses must implement the get_device_id method.")

    @abstractmethod
    async def get_all_routines_summary(self):
        """
        Get the runtime-state summary (enabled/running/last-run-time/etc.) for
        every routine and folder from the IoX device -- not the if/then/else
        logic itself (see get_all_routines() for that).
        :return: JSON response containing all routine/folder summaries or None if failure.
        """
        raise NotImplementedError("Subclasses must implement the get_all_routines_summary method.")

    @abstractmethod
    async def get_routine_summary(self, routine_id:str):
        """
        Get all the runtime information for a specific routine from the IoX device.
        :param routine_id: The ID of the program to retrieve.
        :return: JSON response containing the routine information or None if failure.
        """
        raise NotImplementedError("Subclasses must implement the get_routine_summary method.")

    @abstractmethod
    async def get_all_routines(self):
        """
        Get complete information for all routines from the IoX device including their logic, triggers, and actions. 
        :return: JSON response containing all routines or None if failure
        """
        raise NotImplementedError("Subclasses must implement the get_all_routines method.")

    @abstractmethod  
    async def get_routine(self, routine_id:str):
        """
        Get complete information for a specific routine from the IoX device including its logic, triggers, and actions. 
        :param routine_id: The ID of the program to retrieve.
        :return: JSON response containing the routine information or None if failure
        """
        raise NotImplementedError("Subclasses must implement the get_routine method.")

    @abstractmethod
    async def add_node(self, node_name:str, type:Literal["folder", "group"]):
        """
        Add a new node (folder or group) to the device structure. Distinct
        from start_device_pairing -- this creates a software organizational
        node via the REST API; it has nothing to do with physical devices,
        despite "AddNode" being the (unrelated) name of the SOAP action
        start_device_pairing uses.
        :param node_name: The name of the node to add.
        :param type: The type of the node, either "folder" or "group".
        :return: response from the API or None if failure
        """
        raise NotImplementedError("Subclasses must implement the add_node method.")
    
    @abstractmethod
    async def node_ops(self, node_id:str, operation:Literal["delete", "enable", "disable", "rename", "move", "group"], **kwargs):
        """
        Perform an operation on a node (folder or group).
        :param node_id: The ID of the node to operate on.
        :param operation: The operation to perform (e.g., "delete", "enable", "disable", "rename", "move").
        :param kwargs: Additional parameters for the operation:
          new_name for rename
          new_parent_id for move -- empty/omitted means move to the top
            level/root, not an invalid call
        :return: response from the API or None if failure
        """
        raise NotImplementedError("Subclasses must implement the node_ops method.")

    @abstractmethod 
    async def routine_ops(self, routine_id:int, operation:Literal["runIf", "runThen", "runElse", "stop", "enable", "disable", "enableRunAtStartup", "disableRunAtStartup"]):
        """
        Perform an operation on a program.
        :param routine_id: The ID of the program/routine to operate on.
        :param operation: The operation to perform (e.g., "runIf", "runThen", "runElse", "stop", "enable", "disable", "enableRunAtStartup", "disableRunAtStartup").
        :return: response from the API or None if failure 
        """
        raise NotImplementedError("Subclasses must implement the routine_ops method.")

    @abstractmethod
    async def variable_ops(self, var_type: int, var_id: str | None, operation: Literal["create", "update", "delete"], **kwargs):
        """
        Create, update, or delete a NuCore variable.
        :param var_type: 1 (integer variable) or 2 (state variable).
        :param var_id: The variable's id -- required for "update"/"delete", ignored for "create".
        :param operation: "create", "update", or "delete".
        :param kwargs: For "create"/"update": name, prec, value, init (all optional).
        :return: response from the API or None if failure
        """
        raise NotImplementedError("Subclasses must implement the variable_ops method.")

    # ------------------------------------------------------------------
    # Group/scene API orchestration
    # ------------------------------------------------------------------

    @abstractmethod
    async def group_scene_add_member(
        self,
        group_address: str,
        link_address: str,
        is_controller: bool,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Add a node as controller/responder member to a group."""
        raise NotImplementedError("Subclasses must implement group_scene_add_member.")

    @abstractmethod
    async def group_scene_remove_member(self, group_address: str, link_address: str) -> dict[str, Any]:
        """Remove a node member from a group."""
        raise NotImplementedError("Subclasses must implement group_scene_remove_member.")

    @abstractmethod
    async def group_scene_update_link(
        self,
        group_address: str,
        controller_address: str,
        link: dict[str, Any],
    ) -> dict[str, Any]:
        """Create or update link behavior for a group member pair."""
        raise NotImplementedError("Subclasses must implement group_scene_update_link.")

    @abstractmethod
    async def group_scene_get_node_roles(self, node_address: str) -> dict[str, Any] | None:
        """Fetch node role capability details for a group member candidate."""
        raise NotImplementedError("Subclasses must implement group_scene_get_node_roles.")

    @abstractmethod
    async def group_scene_get_link_types(self, controller_address: str, link_address: str) -> dict[str, Any] | None:
        """Fetch supported link types for a controller/responder pair."""
        raise NotImplementedError("Subclasses must implement group_scene_get_link_types.")

    @abstractmethod
    async def scene_test(self, device_id: str) -> dict[str, Any]:
        """Test a scene's physical wiring with a raw PLM group-off, and
        listen for whatever device-response events it triggers.
        physicalGroupNum addresses a PLM ALL-Link group, an INSTEON-specific
        concept -- the backend call this makes is INSTEON-only.

        Resolves device_id to its Group node; if found, sends a raw
        All-Link group-off addressed to the group's device_group (the PLM
        ALL-Link group number) so a scene's physical responders can be
        verified independent of NuCore's own link bookkeeping, then collects
        the resulting device-response events into a file until the stream
        goes quiet for a few seconds.

        :param device_id: The scene/group's device id.
        :return: ``{"successful": bool, ...}``. On failure (device_id did
            not resolve to a group, the group has no usable device_group,
            or the raw group-off command failed), just
            ``{"successful": False, "error": str}``. On success, also
            ``"file_path"`` (where collected events were written),
            ``"event_count"`` (raw events received), ``"summary"`` (one
            ``{"name", "address", "status": "success"|"failure", "note"?}``
            entry per scene member), and ``"details"`` (the raw collected
            event text that looks like an actual scene response, behind
            that summary) -- see
            INSTEONDiagnostics._process_scene_test_file.
        """
        raise NotImplementedError("Subclasses must implement the scene_test method.")

    # ------------------------------------------------------------------
    # Timezone management 
    # ------------------------------------------------------------------
    async def get_timespecs(self) -> dict[str, str]:
        """
        Get time configuration and timezone information from the device. 

        API:
        /rest/time
        """
        raise NotImplementedError("Subclasses must implement the get_timespecs method.")

    # ------------------------------------------------------------------
    # Hub login/JWT auth (design/mcp-server.md Phase 2; see
    # design/iox_apis/authentication.md for the full hub-side API this
    # wraps)
    # ------------------------------------------------------------------
    async def verify_bearer_token(self, access_token: str, base_url: str) -> bool | None:
        """
        Confirm an access-token JWT is currently valid, by replaying it as
        a Bearer credential against a cheap, side-effect-free authenticated
        endpoint (``GET /rest/time``) -- the hub's own documented "primary
        method" of authenticating ``/rest``/``/services`` routes. No local
        JWT signature verification is attempted; the hub is the source of
        truth.

        :param base_url: An address where the hub actually enforces
            authentication (eisy-ui over HTTP/HTTPS). Never the internal
            Unix socket, which accepts any credential.
        :return: ``True`` if the hub returned ``200`` (token accepted).
            ``False`` if the hub returned any other clean HTTP response
            (token rejected). ``None`` if the hub could not be reached at
            all (connection error) -- callers must not treat this the same
            as a confirmed-bad token.

        API:
        GET /rest/time
        Authorization: Bearer <access_token>
        """
        raise NotImplementedError("Subclasses must implement the verify_bearer_token method.")

    async def login_with_credentials(self, username: str, password: str, base_url: str) -> dict[str, Any] | None:
        """
        Log in with the hub's real portal/admin credentials, cloud login
        mode (mode 1 in design/iox_apis/authentication.md -- plain
        username/password, no ``"local": true``). Deliberately not local-
        login mode: that mode authenticates against locally cached
        credentials and invalidates the user's existing JWTs issued by the
        main OAuth/portal server, which this call must not do. ``/api/login``
        is documented as "local access only" -- requests routed through the
        portal proxy or the internal Unix socket PG3 relays other REST
        calls over are silently ignored, so this call requires a genuinely
        direct HTTP(S) connection to the device. *base_url* (e.g.
        ``"https://<isy_ip>:<isy_port>"``) must be resolved by the caller
        (e.g. via Polyglot's ``ISY`` info event/``getIsyInfo``) -- this
        method does not and cannot resolve it itself.

        :return: ``{"status_code": int, "body": dict | None}`` on any
            clean HTTP response -- the real
            ``{"successful": true, "data": {"accessToken", "refreshToken",
            ...}}`` or ``{"successful": false, ...}`` shape, verbatim, with
            the real status code (``400``/``403``/``503`` are documented
            failure codes). Does not interpret ``successful``/``data``
            itself. ``None`` only on connection failure.

        API:
        POST /api/login
        {"username": <username>, "password": <password>}
        """
        raise NotImplementedError("Subclasses must implement the login_with_credentials method.")

    async def refresh_access_token(self, refresh_token: str, base_url: str) -> dict[str, Any] | None:
        """
        Exchange a refresh-token JWT for a new access-token + refresh-token
        pair. Same "local access only" restriction and *base_url*
        requirement as :meth:`login_with_credentials`. The hub invalidates
        *refresh_token* the instant this call succeeds (one-time use) --
        callers must persist the *new* refresh token immediately and never
        retry this exact call after a successful response.

        :return: Same ``{"status_code", "body"}`` envelope as
            :meth:`login_with_credentials`. ``None`` only on connection
            failure.

        API:
        POST /api/jwt/refresh
        {"refreshToken": <refresh_token>}
        """
        raise NotImplementedError("Subclasses must implement the refresh_access_token method.")

    async def logout(self, refresh_token: str, base_url: str, access_token: str | None = None) -> dict[str, Any] | None:
        """
        Invalidate *refresh_token* early (before its 30-day expiry), so it
        can no longer be used to mint new access tokens. Same "local access
        only" restriction and *base_url* requirement as
        :meth:`login_with_credentials`. The access token itself is not
        invalidated server-side (it expires naturally after 1 hour).

        :return: Same ``{"status_code", "body"}`` envelope as
            :meth:`login_with_credentials`. ``None`` only on connection
            failure.

        API:
        POST /api/jwt/logout
        {"refreshToken": <refresh_token>, "accessToken": <access_token>}
        """
        raise NotImplementedError("Subclasses must implement the logout method.")

    # ------------------------------------------------------------------
    # Plugin management
    # ------------------------------------------------------------------
    
    async def get_active_plugins(self) -> dict[str, str]:
        """
        Get a list of active plugins that can be installed on the device.
        :return: Dictionary of active plugins or None if failure

        API:
        /api/plugins/store/prod/list/active
        """
        raise NotImplementedError("Subclasses must implement the get_active_plugins method.")

    async def get_purchased_plugins(self) -> dict[str, str]:
        """
        Get the licenses this installation has purchased for plugins (may
        include more than one license row per nsid, e.g. Free + Standard
        editions). Licenses only carry ``nsid`` -- pair with
        ``get_active_plugins()`` to resolve a human-readable name.
        :return: Dictionary of purchased plugin licenses or None if failure

        API:
        /api/plugins/licenses
        """
        raise NotImplementedError("Subclasses must implement the get_purchased_plugins method.")

    async def get_installed_plugins(self) -> dict[str, str]:
        """
        Get a list of plugins installed on this device.
        :return: Dictionary of installed plugins or None if failure

        API:
        /api/plugins

        Response shape:
        {"successful": true, "data": [{"profileNum": 3, "nsid": "...", "name": "YouTube", "isLocal": false}, ...]}

        ``profileNum`` is this plugin's id -- used as ``plugin_id`` for
        subsequent plugin_ops()/configure_plugin() calls. ``nsid`` is the
        same stable local-store identity register_local_plugin()/
        get_local_store_plugins() use -- the one to match a known nsid
        against here, not profileNum (which is only assigned at install
        time and isn't known in advance).
        """
        raise NotImplementedError("Subclasses must implement the get_installed_plugins method.")

    async def _get_plugin_number(self, plugin_id: str | None) -> int | None:
        """Resolve plugin_id to the real profileNum. plugin_id may already be a
        known encoding of a real profileNum (n008_x, plugin_N, or a plain digit
        string), or -- when the caller guessed instead of using a real value --
        the plugin's display name, lowercased/slugified. Falls back to matching
        it against get_installed_plugins()' real names rather than trusting it.
        """
        if not plugin_id:
            return None

        try:
            if plugin_id.startswith("n") and "_" in plugin_id:
                return int(plugin_id.split("_")[0][1:])
            if plugin_id.startswith("plugin_"):
                return int(plugin_id.split("_")[1])
            if plugin_id.isdigit():
                return int(plugin_id)
        except (ValueError, TypeError):
            return None

        response = await self.get_installed_plugins()
        if not isinstance(response, dict) or not response.get("successful"):
            return None
        installed = response.get("data")
        if not isinstance(installed, list):
            return None

        match = next(
            (p for p in installed if (p.get("name") or "").strip().lower() == plugin_id.strip().lower()),
            None,
        )
        return match.get("profileNum") if match else None

    async def _get_plugin_nsid(self, nsid: str | None) -> str | None:
        """Resolve nsid to the real store nsid (a UUID). nsid may already be a
        real nsid, or -- when the caller guessed instead of using a real value --
        the plugin's display name. Falls back to matching it against
        get_active_plugins()' real names rather than trusting it.
        """
        if not nsid:
            return None

        try:
            uuid.UUID(nsid)
            return nsid
        except (ValueError, AttributeError, TypeError):
            pass

        response = await self.get_active_plugins()
        if not isinstance(response, dict) or not response.get("successful"):
            return None
        plugins = response.get("data")
        if not isinstance(plugins, list):
            return None

        match = next(
            (p for p in plugins if (p.get("name") or "").strip().lower() == nsid.strip().lower()),
            None,
        )
        return match.get("nsid") if match else None

    async def register_local_plugin(self, entry: dict[str, Any]):
        """
        Register (create or update) a plugin in the local dev store -- the
        developer/plugin-authoring-tool-defined record for a plugin that
        hasn't been published to the production marketplace. Does not
        install or start it; see install_local_plugin().
        :param entry: The full local-store entry body (name, status,
            developer, author, purchaseOptions, type, path, executable,
            runAs, install, desc, nsdata, oauth, customParams, devd,
            aiPrompt, aiTools, isyAccess, requireEisyui, discover, authorize,
            fileManager, shortPoll, longPoll, nsInfoPoll) -- see
            design/developers/plugin-api.md.
        :return: {"successful": bool, "data": {"nsid": str, ...}} or None if
            failure -- the host assigns nsid; it is never supplied in the
            request body.

        API:
        PUT /api/plugins/store/local/entry
        """
        raise NotImplementedError("Subclasses must implement the register_local_plugin method.")

    async def install_local_plugin(self, nsid: str, profile_num: int | None = None):
        """
        Install a plugin from the local dev store (registered via
        register_local_plugin()) and start it.
        :param nsid: The local dev store entry's nsid.
        :param profile_num: Optional plugin slot; omit for auto selection.
        :return: {"successful": bool, "data": {"profileNum": int}} or None if failure

        API:
        POST /api/plugins/store/local/install
        """
        raise NotImplementedError("Subclasses must implement the install_local_plugin method.")

    async def get_local_store_plugins(self) -> dict[str, Any]:
        """
        List every plugin registered in the local dev store (not
        installed-plugins -- see get_installed_plugins() for that).
        :return: {"successful": bool, "data": [{"nsid": str, "name": str,
            "type": str, "path": str, "updatedAt": str}, ...]} or None if
            failure

        API:
        GET /api/plugins/store/local/list
        """
        raise NotImplementedError("Subclasses must implement the get_local_store_plugins method.")

    async def update_local_plugin(self, nsid: str, entry: dict[str, Any]) -> dict[str, Any]:
        """
        Update an existing local dev store registration. All fields in
        *entry* are optional. Also syncs the changes to the installed
        plugin record if this nsid is currently installed -- does not by
        itself restart the running process, though; follow with
        plugin_ops(operation="restart") if the change needs to take effect
        immediately.
        :param nsid: The local dev store entry's nsid to update.
        :param entry: Partial or full local-store entry body -- same shape
            as register_local_plugin()'s entry, without nsid.
        :return: {"successful": bool, "data": {...}} or None if failure

        API:
        POST /api/plugins/store/local/entry/<nsid>
        """
        raise NotImplementedError("Subclasses must implement the update_local_plugin method.")

    async def delete_local_plugin(self, nsid: str) -> dict[str, Any]:
        """
        Delete a local dev store registration. Does not uninstall the
        plugin if it's currently installed -- see
        uninstall_installed_plugin() for that.
        :param nsid: The local dev store entry's nsid to delete.
        :return: {"successful": bool, ...} or None if failure

        API:
        DELETE /api/plugins/store/local/entry/<nsid>
        """
        raise NotImplementedError("Subclasses must implement the delete_local_plugin method.")

    async def uninstall_installed_plugin(self, profile_num: int) -> dict[str, Any]:
        """
        Uninstall a plugin from its slot. Does not touch its local dev
        store registration, if any -- see delete_local_plugin() for that.
        :param profile_num: The plugin's profileNum, from get_installed_plugins().
        :return: {"successful": bool, ...} or None if failure

        API:
        DELETE /api/plugin/<profileNum>
        """
        raise NotImplementedError("Subclasses must implement the uninstall_installed_plugin method.")

    async def plugin_ops(self, plugin_id:str, operation:Literal["start", "stop", "restart"]):
        """
        Start, stop, or restart a plugin's service.
        :param plugin_id: The plugin's profileNum, from get_installed_plugins().
        :param operation: The operation to perform.
        :return: response from the API or None if failure

        API:
        /api/plugin/<profileNum>/start
        /api/plugin/<profileNum>/stop
        /api/plugin/<profileNum>/restart
        """
        raise NotImplementedError("Subclasses must implement the plugin_ops method.")

    async def configure_plugin(
        self, plugin_id:str, config:dict[str, Any] | list[Any],
        key:Literal["customparams", "customtypeddata", "oauth"]="customparams",
    ):
        """
        Configure a plugin on the device -- writes a custom record value
        under the given key (plugin-api.md's key-generic
        GET/POST /api/plugin/:profileNum/custom/:key). Default key
        "customparams" covers the ordinary developer-defined custom config
        values; "customtypeddata" is the values matching a plugin's own
        "customtypedparams" schema (see get_plugin_config to read that
        schema and the current values first); "oauth" targets the same
        OAuth config udi_interface.OAuth reads via its CUSTOMNS subscription
        (client_id/client_secret/scope/auth_endpoint/token_endpoint/etc.) --
        one key-generic method rather than a dedicated tool per key.
        "customtypedparams" (the schema itself) is deliberately not a valid
        key here -- only the plugin itself may write its own schema, at
        startup.
        :param plugin_id: The ID of the plugin to configure.
        :param config: The configuration parameters -- a dict for
            "customparams"/"oauth" (confirmed flat {field: value} shape);
            for "customtypeddata" either a dict or a list, since its real
            wire shape isn't confirmed (see get_plugin_config).
        :param key: Which custom record to write.
        :return: response from the API or None if failure

        API:
        POST /api/plugin/:profileNum/custom/:key
        """
        raise NotImplementedError("Subclasses must implement the configure_plugin method.")

    async def get_plugin_config(
        self, plugin_id:str,
        key:Literal["customparams", "customtypedparams", "customtypeddata", "oauth"]="customparams",
    ):
        """
        Reads a plugin's custom record value under the given key -- the
        read side of configure_plugin. Unlike configure_plugin, "key" also
        accepts "customtypedparams" here: reading a plugin's own typed-
        params schema is safe (PG3's own config-page UI already does this
        to render the typed-params form), even though writing that schema
        externally is not allowed.
        :param plugin_id: The ID of the plugin to read.
        :param key: Which custom record to read.
        :return: response from the API (its "data" is whatever shape that
            key actually stores -- a dict for "customparams"/"oauth",
            possibly a list for "customtypedparams"/"customtypeddata") or
            None if failure

        API:
        GET /api/plugin/:profileNum/custom/:key
        """
        raise NotImplementedError("Subclasses must implement the get_plugin_config method.")

    async def get_plugin_prompt(self, plugin_id: str) -> dict:
        """
        Fetch an installed plugin's natural-language usage guidance for its
        declared capabilities. Implementations call a real per-plugin
        backend endpoint -- treat a non-2xx/connection failure as an
        ordinary, expected outcome (successful=False), same as any other
        HTTP call, not a sign the caller did something wrong.
        :param plugin_id: The installed plugin's id (profileNum).
        :return: {"successful": bool, "data": {"prompt": str}}
        """
        raise NotImplementedError("Subclasses must implement the get_plugin_prompt method.")

    async def get_plugin_tools(self, plugin_id: str) -> dict:
        """
        Fetch an installed plugin's declared tool-spec list (name/params/
        description). Same as get_plugin_prompt -- calls a real backing
        endpoint; a failure response is ordinary, not exceptional.
        :param plugin_id: The installed plugin's id (profileNum).
        :return: {"successful": bool, "data": {"tools": [...]}}
        """
        raise NotImplementedError("Subclasses must implement the get_plugin_tools method.")

    async def handle_plugin_llm_result(self, plugin_id: str, args: dict[str, Any]) -> dict:
        """
        Forward the LLM's call of one of a plugin's declared tools (name +
        arguments) to that plugin for real execution, and return whatever it
        reports back. Same as get_plugin_prompt -- calls a real backing
        endpoint; a failure response is ordinary, not exceptional.
        :param plugin_id: The installed plugin's id (profileNum).
        :param args: The arguments the LLM supplied for that tool call. ** it includes the tool_name key, which is the name of the tool to call. **
        :return: {"successful": bool, "data": {...}}
        """
        raise NotImplementedError("Subclasses must implement the handle_plugin_llm_result method.")

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Complaint-shaped diagnostic tools -- one coarse, meaningful method per
    # complaint shape (not a generic run_diagnostic_step(step, **params)
    # dispatcher exposing raw backend mechanism). The model picks the tool
    # matching the complaint from its own description, the same way it
    # already picks send_command vs. get_property -- implementations own the
    # entire investigation internally (e.g. IoXWrapper delegates to
    # IoXDiagnostics, which runs the real decision tree in Python against its
    # own private helpers) and return one consolidated result. Plain methods
    # with a raising default (the plugin_ops/get_device_history pattern), not
    # @abstractmethod -- see get_device_history above for why.
    # ------------------------------------------------------------------

    async def diagnose_not_responding(self, protocol: str, device_id: str | None = None, force: bool = False) -> dict[str, Any]:
        """
        Investigate a "customer can't control/reach a device, or nothing
        happens when they try" complaint (the NuCore -> device direction).
        :param protocol: The device's protocol family (insteon/zwave/zigbee/
            matter -- see get_device_family), never guessed from its name.
        :param device_id: The customer-named device, if they named one --
            optional even once system-level checks pass; implementations
            may sample representative devices themselves when omitted,
            rather than requiring the caller to pick one.
        :param force: Don't treat a bare on-demand "device responded"
            success as conclusive -- keep investigating for a real root
            cause instead. Default False. Only True when the customer
            explicitly insists this device isn't responding despite an
            earlier "responding" result, or right after a scene_test
            already showed this device failing a group/scene command --
            those are cases where a successful direct Query doesn't
            actually settle the complaint.
        :return: A dict with at least ``diagnosis``, plus whatever
            ``recommended_fix``/``clarifying_question``/``error`` fields
            apply -- see the implementation for the exact shape.
        """
        raise NotImplementedError("Subclasses must implement the diagnose_not_responding method.")

    async def diagnose_no_status_feedback(self, protocol: str, device_id: str | None = None) -> dict[str, Any]:
        """
        Investigate a "customer operated a device physically/locally and
        NuCore didn't show the new status" complaint (the device -> NuCore
        direction).
        :param protocol: The device's protocol family, never guessed.
        :param device_id: The customer-named device, if they named one --
            optional even once system-level checks pass; implementations
            may sample representative devices themselves when omitted,
            rather than requiring the caller to pick one.
        :return: A dict with at least ``diagnosis``, plus whatever
            ``recommended_fix``/``clarifying_question``/``error`` fields
            apply -- see the implementation for the exact shape.
        """
        raise NotImplementedError("Subclasses must implement the diagnose_no_status_feedback method.")

    async def restart_core_service(self, service: str, operation: str) -> dict[str, Any]:
        """
        Start/stop/restart a core service (isy, udx, eisyui, mosquitto.ud,
        etc.) -- not plugin services, use the plugin_ops tool for those. The
        exact service name should come from get_core_services_status,
        never guessed.
        :param service: The service name, exactly as shown by
            get_core_services_status.
        :param operation: One of "start", "stop", "restart".
        :return: A dict with the resulting status, or {"error": ...}.
        """
        raise NotImplementedError("Subclasses must implement the restart_core_service method.")

    async def get_full_system_config(self) -> dict[str, Any] | None:
        """
        Get the full system configuration: subsystem states, PLM info,
        versions, available upgrades. No params.
        :return: A flat dict of config facts.
        """
        raise NotImplementedError("Subclasses must implement the get_full_system_config method.")

    async def get_device_mac_address(self) -> str | None:
        """
        Returns the connected hub's own MAC address (from its /desc UPnP
        description), or None if the hub is unreachable or didn't return
        one. No params.
        :return: The hub's MAC address string, or None.
        """
        raise NotImplementedError("Subclasses must implement the get_device_mac_address method.")

    async def get_core_services_status(self) -> dict[str, Any] | None:
        """
        Returns the status (running/stopped/failed) of NuCore core services:
        isy, udx, eisyui, mosquitto.ud, etc. No params.
        :return: A dict of service name -> status.
        """
        raise NotImplementedError("Subclasses must implement the get_core_services_status method.")

    async def refresh_eisy_ai_permissions(self) -> dict[str, Any] | None:
        """
        Triggers the eisy-ai permissions-refresh service so freshly-written
        or freshly-regenerated plugin files pick up correct OS ownership/
        permissions. No params.
        :return: The hub's response, or {"error": ...}.
        """
        raise NotImplementedError("Subclasses must implement the refresh_eisy_ai_permissions method.")

    async def setup_eisy_ai_vscode_remote(self) -> dict[str, Any] | None:
        """
        Triggers the eisy-ai VS Code Remote setup service: installs any
        packages the hub is missing for VS Code Remote development and
        sets up the environment it needs. No params.
        :return: The hub's response, or {"error": ...}.
        """
        raise NotImplementedError("Subclasses must implement the setup_eisy_ai_vscode_remote method.")

    async def notify_plugin_files_changed(self, paths: list[str]) -> dict[str, Any] | None:
        """
        Tells the platform that one or more of a plugin's on-disk files were
        generated, updated, or removed, so eisy-ui and friends know to
        re-read them. Fire once per write/removal batch, never once per
        file.
        :param paths: Absolute paths of every file that changed in this batch.
        :return: The hub's response, or {"error": ...}.

        API:
        POST /api/plugin/code/files-changed
        Body: {"paths": [...]}
        """
        raise NotImplementedError("Subclasses must implement the notify_plugin_files_changed method.")

    async def get_device_family(self, device_id: str) -> str | None:
        """
        Returns a device's real protocol family: insteon, z-wave, zigbee,
        matter, plugin, or unknown -- never infer this from a device's name,
        address/id, or icon.
        :param device_id: The device's real id.
        :return: The family name as a string.
        """
        raise NotImplementedError("Subclasses must implement the get_device_family method.")

    async def is_protocol_enabled(self, protocol: str) -> bool:
        """
        Returns whether a given device protocol is enabled in this hub's system config.
        :param protocol: One of "insteon", "zwave", "zigbee", "matter", "x10" -- matched
            case- and hyphen-insensitively, so a DEVICE_FAMILIES display string like
            "Z-Wave" or "INSTEON" (as returned by get_device_family()) works directly.
        :return: True if enabled, False otherwise.
        """
        raise NotImplementedError("Subclasses must implement the is_protocol_enabled method.")

    # ------------------------------------------------------------------
    # Device history -- backed by the ISY/eisy firmware's own structured
    # DEV.LOG capture (DEVLOG.DB, see design/history_impl_isy.md), queried
    # directly via the `sqlite3` CLI. Replaces the older
    # get_node_property_history/set_node_property_history_recording pair
    # (design/iox_apis/history.md/design/history_impl.md, removed) -- DEVLOG.DB is always
    # populated (no recording toggle to remember to turn on) and every row
    # carries an Actor (System/Web/Routine/...), so this single tool now
    # answers both "what was the value" and "who/what caused it" questions.
    # Plain method with a raising default (the plugin_ops/configure_plugin
    # pattern above), not @abstractmethod -- 15 test-only NuCoreInterface
    # fake subclasses exist across tests/; @abstractmethod would force every
    # one of them to grow a new stub just to stay instantiable, for a
    # capability most of them never exercise.
    # ------------------------------------------------------------------

    async def get_device_history(
        self,
        device_ids: list[str] | None = None,
        properties: list[str] | None = None,
        *,
        start: str | None = None,
        end: str | None = None,
        one_before: bool = False,
        one_after: bool = False,
        limit: int = 500,
        sql: str | None = None,
    ) -> dict | None:
        """
        Query recorded historical activity for one or more devices'
        properties -- the full cross-product of device_ids x properties,
        not exact pairs (a caller wanting exact pairs makes one call per
        pair). Implementations resolve each device_id/property name the
        same way get_property does (real id/address, per-device-scoped
        property resolution), then query DEVLOG.DB for the resolved
        cross-product.

        Two mutually exclusive modes: structured (device_ids/properties,
        below) or raw SQL (``sql``, for aggregation/grouping/counting
        questions the structured params can't express) -- passing both is
        an error. Implementations must validate ``sql`` is a single
        read-only SELECT/WITH statement before executing it (not a second
        unsandboxed shell).
        :param device_ids: Real device ids, as used by get_property.
            Required unless ``sql`` is given.
        :param properties: Property display names, as used by get_property
            -- resolved per-device; a name matching none of the given
            devices' properties is an error, same shape as get_property's.
            The single-item wildcard ``["*"]`` skips resolution entirely and
            returns every control the device logged activity under in the
            window (one group per control actually found), not just one
            resolved property -- needed because a command is typically
            logged under its own control, not the status property it goes
            on to change, so a query scoped to one resolved property can
            never see the corroborating command row. Required unless
            ``sql`` is given.
        :param start: ISO-8601 timestamp with offset -- lower time bound,
            or unbounded if omitted. Structured mode only.
        :param end: ISO-8601 timestamp with offset -- upper time bound, or
            unbounded if omitted. Structured mode only.
        :param one_before: Include one record immediately before the
            requested time window, for boundary continuity. Structured
            mode only.
        :param one_after: Include one record immediately after the
            requested time window, for boundary continuity. Structured
            mode only.
        :param limit: Maximum records/rows returned by this call, either
            mode -- implementations cap rather than returning an unbounded
            result. Structured mode: page using the last returned record's
            timestamp as the next call's start. Raw-SQL mode: a hard
            maximum applies regardless of the value given; check the
            result's ``truncated`` flag.
        :param sql: A single read-only SELECT (or WITH ... SELECT)
            statement against DEVLOG.DB's DevLogEvents table. Mutually
            exclusive with device_ids/properties/start/end/one_before/
            one_after.
        :return: Structured mode: {"successful": bool, "data": <list of
            {"node", "device_name", "property", "property_name", "history":
            [{"timestamp", "action", "actor", "is_command"}]} groups, one
            per (node, property) pair present in DEVLOG.DB>} on success, or
            {"successful": False, "data": <error>}.
            Raw-SQL mode: {"successful": bool, "data": <list of row dicts>,
            "truncated": bool} on success, or {"successful": False, "data": <error>}.
        """
        raise NotImplementedError("Subclasses must implement the get_device_history method.")

    # ------------------------------------------------------------------
    # Device pairing (used by pair_device). Distinct from add_node --
    # add_node creates a software node (folder/group) via the REST API;
    # these drive the physical hub's actual pairing/linking hardware
    # workflow instead.
    #
    # Two genuinely different, mutually exclusive ways to add a physical
    # device (INSTEON/X10):
    #  - add_device(address): targeted, self-contained, no follow-up call
    #    needed -- given a specific device's own address, add it directly.
    #  - discover_devices() + finish_device_discovery(): an open-ended
    #    batch session instead -- puts the hub in linking mode, the
    #    customer presses the set button on as many devices as they want
    #    (no addresses needed upfront), and finish_device_discovery() is
    #    THEN REQUIRED to actually program everything that was linked
    #    during the session (it commits, it does not cancel/abort despite
    #    the underlying SOAP action's name).
    #
    # pair_device's add_by_address action only ever uses add_device -- the
    # batch workflow has no reliable way to map an anonymously-discovered
    # address back to which room/name the customer actually meant, so it's
    # deliberately not exposed there.
    # ------------------------------------------------------------------

    @abstractmethod
    async def add_device(self, device_address: str, **kwargs) -> bool:
        """
        Add one specific physical device by its own address. Self-contained
        -- no discover/finish follow-up call needed. Protocol-specific under
        the hood -- a backend that doesn't support this for its protocol(s)
        should raise NotImplementedError or return a clear error rather than
        silently no-op.
        :param device_address: The physical device's own address.
        :param kwargs: Reserved for additional protocol-specific parameters.
        :return: True if the hub accepted the add request, False otherwise.
            This says nothing about the device's real address -- only the
            hub's own `_3`/`"ND"` (node added) event is authoritative about
            that, since the hub's canonical case/shape for the address may
            differ from whatever was passed in here.
        """
        raise NotImplementedError("Subclasses must implement the add_device method.")

    @abstractmethod
    async def discover_devices(self, protocol: str = None, mode: str = "include", **kwargs):
        """
        Put the hub into linking mode for a batch pairing session -- the
        customer can press the set button on (or otherwise activate) as many
        devices as they want while this is active, with no addresses needed
        upfront. Must be followed by finish_device_discovery() to actually
        program the devices that were linked; there's no address-to-name
        mapping provided by this call, which is why pair_device doesn't use
        it (see above).

        :param protocol: Which protocol's linking mode to start (e.g.
            "insteon", "zwave", "zigbee", "matter"). A backend may ignore
            this if it only ever speaks one protocol.
        :param mode: For protocols with a real hardware distinction between
            adding and removing (e.g. Z-Wave's include vs exclude), which
            direction to start. Ignored by protocols without one (e.g.
            Insteon's linking mode is add-only in this codebase).
        :param kwargs: Reserved for additional protocol-specific parameters.
        :raises NuCoreError: A backend may raise this for a structurally
            valid protocol it nonetheless cannot service right now (e.g. a
            hardware generation it doesn't support) -- callers should
            surface the message rather than treating it as a bare failure.
        :return: response from the hub, or None/error info on failure.
        """
        raise NotImplementedError("Subclasses must implement the discover_devices method.")

    @abstractmethod
    async def finish_device_discovery(self, protocol: str = None, **kwargs):
        """
        End the batch pairing session started by discover_devices() and
        program every device that was linked (or removed, for an exclusion
        session) during it. This COMMITS the session -- it is not a
        cancel/abort, despite the underlying SOAP action being named
        "CancelNodesDiscovery". discover_devices() requires this call to
        actually take effect; add_device() requires neither this nor
        discover_devices() at all.

        :param protocol: Which protocol's session to end -- must match what
            was passed to the corresponding discover_devices() call.
        :param kwargs: Reserved for additional protocol-specific parameters
            (e.g. Insteon's ``flag``).
        :raises NuCoreError: See discover_devices().
        :return: response from the hub, or None/error info on failure.
        """
        raise NotImplementedError("Subclasses must implement the finish_device_discovery method.")

    @abstractmethod
    async def remove_device(self, device_address: str, protocol: str = None, **kwargs):
        """
        Directly remove one already-known, already-paired physical device by
        its own address. Self-contained -- unlike discover_devices()/
        finish_device_discovery()'s exclusion-window shape, this needs no
        activation window and no follow-up call: some protocols (e.g.
        Zigbee/Matter) can just tell the device to leave its network
        directly, with no physical activation step required from the
        customer. Not every protocol supports this -- one that doesn't
        (e.g. Z-Wave, which only exposes removal via discover_devices'
        exclusion-window mode in this codebase) should raise NuCoreError or
        return a clear error rather than silently no-op'ing.

        :param device_address: The device's own address, exactly as shown in
            DEVICE DATABASE.
        :param protocol: Which protocol this device belongs to.
        :param kwargs: Reserved for additional protocol-specific parameters.
        :raises NuCoreError: A backend may raise this for a structurally
            valid protocol it nonetheless cannot service this way.
        :return: response from the hub, or None/error info on failure.
        """
        raise NotImplementedError("Subclasses must implement the remove_device method.")

    async def dismiss_discovery_dialogs(self) -> Any:
        """
        Close any stale/already-open discovery or pairing dialog on every
        connected eisy-ui client (a broadcast -- no client to target), before
        a fresh pairing/exclusion flow starts. Not ``@abstractmethod`` --
        same reasoning as ``is_protocol_enabled``: most backends should
        implement this, but existing ``NuCoreInterface`` test fakes that
        don't care about pairing shouldn't be forced to stub it out just to
        stay instantiable.

        :return: response from the hub, or None/error info on failure.
        """
        raise NotImplementedError("Subclasses must implement the dismiss_discovery_dialogs method.")

    async def open_qr_scan(self, client_id: str, raw: str = None) -> Any:
        """
        Open the QR-scan/pairing-code dialog on one specific eisy-ui client
        (matter/zwave/insteon pairing only -- zigbee's bare include never
        needs this). Not ``@abstractmethod``, same reasoning as
        ``dismiss_discovery_dialogs`` above.

        :param client_id: The target eisy-ui client's own id (sourced from
            the UI's own context payload -- never invented).
        :param raw: The pairing code, setup code, or device address the
            customer typed in instead of scanning a QR code visually, if
            any -- passed through verbatim; the dialog itself validates/
            interprets it per protocol, not this call.
        :return: response from the hub, or None/error info on failure.
        """
        raise NotImplementedError("Subclasses must implement the open_qr_scan method.")

    async def notify_ai_busy(self, enabled: bool, message: str | None = None) -> Any:
        """
        Turn eisy-ui's "AI busy" animation on or off, broadcast to every
        connected client. Fired once at the start of an LLM-processing turn
        (``enabled=True``, with a status word) and once when that turn fully
        finishes, success or failure (``enabled=False``). Not
        ``@abstractmethod`` -- same reasoning as ``dismiss_discovery_dialogs``
        above.

        :param enabled: True to show the animation, False to clear it.
        :param message: Status word to display (e.g. "Thinking"). Only
            meaningful when enabled=True.
        :return: response from the hub, or None/error info on failure.

        API:
        POST /api/ai/busy
        Body: {"enabled": true|false, "message"?: "..."}  (message omitted when enabled=false)
        """
        raise NotImplementedError("Subclasses must implement the notify_ai_busy method.")

    def subscribe_events(self, on_message_callback, on_connect_callback=None, on_disconnect_callback=None):
        """
        Subscribe to device events using the nucore API.
        
        Args:
            on_message_callback (callable): Callback function to handle incoming messages.
            on_connect_callback (callable, optional): Callback function to handle connection events.
            on_disconnect_callback (callable, optional): Callback function to handle disconnection events.
        """
        with self._subscribe_lock:
            if self._subscribe_thread is not None and self._subscribe_thread.is_alive():
                return

            def _runner() -> None:
                try:
                    asyncio.run(
                        self._subscribe_events(
                            on_message_callback=on_message_callback,
                            on_connect_callback=on_connect_callback,
                            on_disconnect_callback=on_disconnect_callback,
                        )
                    )
                except Exception as ex:
                    logger.debug(f"Failed to subscribe to events: {str(ex)}")
                finally:
                    with self._subscribe_lock:
                        self._subscribe_thread = None

            self._subscribe_thread = threading.Thread(target=_runner, name="NuCoreEventSubscriber", daemon=True)
            self._subscribe_thread.start()

    def shutdown(self, timeout_s: float = 1.0) -> None:
        """Best-effort shutdown for background subscription worker threads."""
        self.is_subscribed = False
        with self._subscribe_lock:
            thread = self._subscribe_thread
        if thread is not None and thread.is_alive() and not thread.daemon:
            thread.join(timeout=timeout_s)
    
    @abstractmethod 
    async def _subscribe_events(self, on_message_callback, on_connect_callback=None, on_disconnect_callback=None): 
        """
        Subscribe to device events using the nucore API.
        
        Args:
            on_message_callback (callable): Callback function to handle incoming messages.
            on_connect_callback (callable, optional): Callback function to handle connection events.
            on_disconnect_callback (callable, optional): Callback function to handle disconnection events.
        """
        raise NotImplementedError("Subclasses must implement the subscribe_events method.")

    
    async def _on_device_event(self, message:dict):
        """
        Callback function to handle device events.
        What we are looking for are events that change device structure such as device added/removed, property added/removed, etc.
        :param event: The event data received.
        """
        raise NotImplementedError("Subclasses must implement the subscribe_events method.")

    def register_listener(
        self,
        listener_id: str,
        control: str,
        action: str | None,
        listener: DeviceEventListener,
    ) -> None:
        """Register *listener* to receive events matching *control*/*action*
        (``action=None`` is a wildcard, matching any action for that
        control). *listener_id* is the caller's own handle, not a device id
        -- it exists so several independent listeners can register on the
        same *(control, action)* at once, and each can later be removed by
        its own id. Called by ``DeviceEventListener.__init__`` -- not
        normally called directly.

        Raises:
            TypeError: *listener* is not a ``DeviceEventListener``.
            ValueError: *(listener_id, control, action)* is already registered.
        """
        if not isinstance(listener, DeviceEventListener):
            raise TypeError("listener must be a DeviceEventListener instance")
        key = (listener_id, control, action)
        with self._event_listeners_lock:
            if key in self._event_listeners:
                raise ValueError(f"listener already registered for {key}")
            self._event_listeners[key] = listener

    def unregister_listener(self, listener_id: str, control: str, action: str | None) -> None:
        """Remove a listener registered under *(listener_id, control,
        action)*. Idempotent -- a key that isn't present is a no-op."""
        key = (listener_id, control, action)
        with self._event_listeners_lock:
            self._event_listeners.pop(key, None)

    def _dispatch_event_listeners(self, control, action, node, eventInfo) -> None:
        """Called from ``_on_device_event`` (the subscriber thread's own
        loop) for every incoming event -- fans out to every registered
        listener whose *control* matches exactly and whose *action* is a
        wildcard (``None``) or matches exactly. Each ``notify()`` call is
        wrapped so a broken listener can't stop dispatch to the others or
        crash the subscriber's message loop."""
        with self._event_listeners_lock:
            matches = [
                listener
                for (_listener_id, c, a), listener in self._event_listeners.items()
                if c == control and (a is None or a == action)
            ]
        for listener in matches:
            try:
                listener.notify(node, control, action, eventInfo)
            except Exception as ex:
                logger.error(f"device event listener notify failed: {ex}")

    async def _on_connect_callback(self):
        """
        Callback function to handle connection established event.
        Subclasses may override this method
        """
        self.is_subscribed = True
        self.device_structure_changed = True # just to be on the safe side
        self.routines_changed = True # just to be on the safe side

    async def _on_disconnect_callback(self):
        """
        Callback function to handle disconnection event.
        Subclasses may override this method
        """
        self.is_subscribed = False
