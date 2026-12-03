"""Tool name -> handler dispatch for the unified agentic loop."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from nucore import NuCoreInterface
from utils import get_logger

from .handlers import (
    attachments,
    chat_commands,
    command_control_status,
    diagnostics,
    folder_ops,
    group_scene_ops,
    history,
    node_ops,
    pair_device,
    plugin_management,
    preferences,
    routine_automation,
    routine_status_ops,
    shell,
    time_info,
    variable_ops,
)

logger = get_logger(__name__)

ToolHandler = Callable[[NuCoreInterface, dict[str, Any]], Awaitable[Any]]

TOOL_HANDLERS: dict[str, ToolHandler] = {
    "get_property": command_control_status.get_property,
    "send_command": command_control_status.send_command,
    "node_op": node_ops.node_op,
    "pair_device": pair_device.pair_device,
    "group_scene_op": group_scene_ops.group_scene_op,
    "get_group_detail": group_scene_ops.get_group_detail,
    "multi_device_scene": group_scene_ops.multi_device_scene,
    "routine_status_op": routine_status_ops.routine_status_op,
    "create_or_update_routine": routine_automation.create_or_update_routine,
    "get_device_detail": routine_automation.get_device_detail,
    "get_device_history": history.get_device_history,
    "get_routine_details": routine_automation.get_routine_details,
    "delete_folder": folder_ops.delete_folder,
    "variable_op": variable_ops.variable_op,
    "list_variables": variable_ops.list_variables,
    "list_store_plugins": plugin_management.list_store_plugins,
    "list_purchased_plugins": plugin_management.list_purchased_plugins,
    "list_installed_plugins": plugin_management.list_installed_plugins,
    "install_plugin": plugin_management.install_plugin,
    "buy_plugin": plugin_management.buy_plugin,
    "delete_plugin": plugin_management.delete_plugin,
    "get_plugin_capabilities": plugin_management.get_plugin_capabilities,
    "call_plugin": plugin_management.call_plugin,
    "plugin_ops": plugin_management.plugin_ops,
    "configure_plugin": plugin_management.configure_plugin,
    "get_plugin_config": plugin_management.get_plugin_config,
    "diagnostics_not_responding": diagnostics.diagnostics_not_responding,
    "diagnostics_no_status_feedback": diagnostics.diagnostics_no_status_feedback,
    "restart_core_service": diagnostics.restart_core_service,
    "get_full_system_config": diagnostics.get_full_system_config,
    "get_core_services_status": diagnostics.get_core_services_status,
    "get_device_family": diagnostics.get_device_family,
    "scene_test": diagnostics.scene_test,
    "list_preferences": preferences.list_preferences,
    "preference_op": preferences.preference_op,
    "run_shell_command": shell.run_shell_command,
    "get_time_info": time_info.get_time_info,
    "list_chat_commands": chat_commands.list_chat_commands,
    "read_attachment": attachments.read_attachment,
}


async def execute_tool(name: str, args: dict[str, Any], *, nucore_interface: NuCoreInterface) -> Any:
    """Look up and run *name*'s handler, returning a JSON-serializable
    result or ``{"error": ...}`` -- never raises, so one bad tool call can't
    take down the agentic loop."""
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        return {"error": f"unknown tool '{name}'"}

    try:
        return await handler(nucore_interface, args)
    except Exception as exc:
        logger.error(f"tool '{name}' raised: {exc}")
        return {"error": f"'{name}' failed: {exc}"}
