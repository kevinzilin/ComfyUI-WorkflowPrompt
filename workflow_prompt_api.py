import asyncio
import copy
import json
import os
import time
import uuid

import aiohttp
from aiohttp import web

import nodes
import execution
import folder_paths
import server

_PATCH_IMPACT_QUEUE_FLAG = "_workflow_prompt_impact_queue_patched"


def _safe_workflow_relpath(workflow_name: str) -> str:
    name = str(workflow_name or "").strip()
    if not name:
        return ""

    name = name.replace("\\", "/").strip("/")
    if not name:
        return ""

    if ":" in name:
        return ""
    if ".." in name:
        return ""

    parts = [p for p in name.split("/") if p != ""]
    if not parts:
        return ""
    for p in parts:
        if p.startswith(".") or p.startswith("~"):
            return ""
    return "/".join(parts)


def _safe_join(base_dir: str, rel_path: str) -> str:
    base_abs = os.path.abspath(base_dir)
    target_abs = os.path.abspath(os.path.join(base_abs, rel_path))
    try:
        if os.path.commonpath([base_abs, target_abs]) != base_abs:
            return ""
    except Exception:
        return ""
    return target_abs


def _find_first_by_filename(base_dir: str, filename: str) -> str:
    matches = []
    try:
        for root, _, files in os.walk(base_dir):
            for f in files:
                if f == filename:
                    abs_path = os.path.abspath(os.path.join(root, f))
                    rel = os.path.relpath(abs_path, base_dir).replace("\\", "/")
                    matches.append((rel, abs_path))
    except Exception:
        return ""
    matches.sort(key=lambda x: x[0])
    return matches[0][1] if matches else ""

def _get_default_workflows_dir() -> str:
    try:
        p = folder_paths.get_public_user_directory("default")
        if isinstance(p, str) and p:
            return os.path.join(p, "workflows")
    except Exception:
        pass
    try:
        user_dir = folder_paths.get_user_directory()
        if isinstance(user_dir, str) and user_dir:
            return os.path.join(user_dir, "default", "workflows")
    except Exception:
        pass
    return ""

def _resolve_user_default_workflow_file(workflow_name: str) -> str:
    rel = _safe_workflow_relpath(workflow_name)
    if not rel:
        return ""
    if not rel.lower().endswith(".json"):
        rel = rel + ".json"

    base_dir = _get_default_workflows_dir()
    if not base_dir:
        return ""

    if "/" in rel:
        p = _safe_join(base_dir, rel.replace("/", os.sep))
        if p:
            try:
                if os.path.isfile(p):
                    return os.path.abspath(p)
            except Exception:
                pass

    p2 = _find_first_by_filename(base_dir, os.path.basename(rel))
    if p2:
        return os.path.abspath(p2)
    return ""

def _resolve_plugin_workflow_file(workflow_name: str) -> str:
    rel = _safe_workflow_relpath(workflow_name)
    if not rel:
        return ""
    if not rel.lower().endswith(".json"):
        rel = rel + ".json"
    plugin_workflows_dir = os.path.join(os.path.dirname(__file__), "workflows")
    return _safe_join(plugin_workflows_dir, rel.replace("/", os.sep)) or ""


def _resolve_workflow_file(workflow_name: str) -> str:
    rel = _safe_workflow_relpath(workflow_name)
    if not rel:
        return ""
    if not rel.lower().endswith(".json"):
        rel = rel + ".json"

    file_name_only = os.path.basename(rel)

    plugin_workflows_dir = os.path.join(os.path.dirname(__file__), "workflows")
    p = _safe_join(plugin_workflows_dir, rel.replace("/", os.sep))
    if p:
        try:
            if os.path.isfile(p):
                return os.path.abspath(p)
        except Exception:
            pass

    base_dir = _get_default_workflows_dir()
    if base_dir:
        if "/" in rel:
            p2 = _safe_join(base_dir, rel.replace("/", os.sep))
            if p2:
                try:
                    if os.path.isfile(p2):
                        return os.path.abspath(p2)
                except Exception:
                    pass
        p3 = _find_first_by_filename(base_dir, file_name_only)
        if p3:
            return os.path.abspath(p3)

    return ""

def _convert_ui_workflow_to_prompt(workflow: dict) -> tuple[dict, list, bool]:
    errors = []
    fatal = False

    ui_nodes = workflow.get("nodes")
    if not isinstance(ui_nodes, list):
        return {}, [{"error": "workflow_nodes_not_list"}], True

    links = workflow.get("links")
    link_by_id = {}
    if isinstance(links, list):
        for li in links:
            if not isinstance(li, list) or len(li) < 3:
                continue
            link_id = li[0]
            origin_node_id = li[1] if len(li) > 1 else None
            origin_slot = li[2] if len(li) > 2 else None
            if isinstance(link_id, int) and isinstance(origin_node_id, int) and isinstance(origin_slot, int):
                link_by_id[link_id] = (origin_node_id, origin_slot)

    node_by_id = {}
    for n in ui_nodes:
        if isinstance(n, dict) and isinstance(n.get("id"), int):
            node_by_id[int(n.get("id"))] = n

    def _align_widgets_values(widget_input_names: list[str], widgets_values):
        if not isinstance(widgets_values, list):
            return widgets_values
        if len(widget_input_names) + 1 != len(widgets_values):
            return widgets_values
        if not any(isinstance(n, str) and n.lower().endswith("seed") for n in widget_input_names):
            return widgets_values
        seed_index = None
        for i, name in enumerate(widget_input_names):
            if isinstance(name, str) and name.lower().endswith("seed"):
                seed_index = i
                break
        if seed_index is None:
            return widgets_values
        control_index = seed_index + 1
        if control_index >= len(widgets_values):
            return widgets_values
        v = widgets_values[control_index]
        if isinstance(v, str) and v in {"fixed", "increment", "decrement", "randomize"}:
            return widgets_values[:control_index] + widgets_values[control_index + 1 :]
        return widgets_values

    def _resolve_passthrough_source(origin_node_id: int, origin_slot: int) -> tuple[int, int]:
        current_node_id = origin_node_id
        current_slot = origin_slot
        seen = set()
        for _ in range(64):
            if current_node_id in seen:
                break
            seen.add(current_node_id)
            n = node_by_id.get(current_node_id)
            if not isinstance(n, dict):
                break
            t = n.get("type")
            mode = n.get("mode")
            if t not in {"Reroute", "Reroute (rgthree)", "ReroutePrimitive|pysssss"} and mode != 4:
                break
            inps = n.get("inputs")
            if not isinstance(inps, list) or not inps:
                break
            in_link_id = None
            for inp in inps:
                if not isinstance(inp, dict):
                    continue
                lid = inp.get("link")
                if isinstance(lid, int):
                    in_link_id = lid
                    break
            if not isinstance(in_link_id, int):
                break
            if in_link_id not in link_by_id:
                break
            current_node_id, current_slot = link_by_id[in_link_id]
        return current_node_id, current_slot

    processed_nodes = []
    for node in ui_nodes:
        if not isinstance(node, dict):
            errors.append({"error": "node_not_object"})
            fatal = True
            continue
        node_id = node.get("id")
        class_type = node.get("type")
        if not isinstance(node_id, int) or not isinstance(class_type, str) or not class_type.strip():
            errors.append({"error": "node_missing_id_or_type"})
            fatal = True
            continue

        if node.get("mode") == 4:
            continue
        if class_type in {
            "Reroute", "Note", "Fast Groups Bypasser (rgthree)", "PrimitiveNode",
            "Reroute (rgthree)", "Fast Muter (rgthree)", "Fast Bypasser (rgthree)",
            "Fast Actions Button (rgthree)", "Node Collector (rgthree)",
            "ReroutePrimitive|pysssss", "Anything Everywhere", "Anything Everywhere?",
            "Anything Everywhere3", "Prompts Everywhere"
        }:
            continue

        node_id_str = str(node_id)

        node_inputs = node.get("inputs")
        if isinstance(node_inputs, list):
            widgets_values = node.get("widgets_values")
            widget_input_names = []
            for inp in node_inputs:
                if not isinstance(inp, dict):
                    continue
                name = inp.get("name")
                if not isinstance(name, str) or not name.strip():
                    continue
                if "widget" in inp:
                    widget_input_names.append(name)
            widgets_values = _align_widgets_values(widget_input_names, widgets_values)
            widget_index = 0
            widget_group = []
            link_group = []
            if not widget_input_names and isinstance(widgets_values, list) and widgets_values:
                if isinstance(class_type, str) and "showAnything" in class_type:
                    widget_group.append(("text", widgets_values[0]))
            for inp in node_inputs:
                if not isinstance(inp, dict):
                    continue
                name = inp.get("name")
                if not isinstance(name, str) or not name.strip():
                    continue

                link_id = inp.get("link")
                has_widget = "widget" in inp
                value_set = False
                value = None
                if isinstance(link_id, int) and link_id in link_by_id:
                    origin_node_id, origin_slot = link_by_id[link_id]
                    origin_node = node_by_id.get(origin_node_id)
                    if (
                        isinstance(origin_node, dict)
                        and origin_node.get("mode") == 4
                        and class_type == "SaveImageAndMetadata_"
                        and name == "images"
                    ):
                        origin_node_id = None
                        origin_slot = None
                    else:
                        origin_node_id, origin_slot = _resolve_passthrough_source(origin_node_id, origin_slot)
                    if isinstance(origin_node_id, int) and isinstance(origin_slot, int):
                        resolved_origin_node = node_by_id.get(origin_node_id)
                        if isinstance(resolved_origin_node, dict) and resolved_origin_node.get("type") == "PrimitiveNode":
                            prim_widgets_values = resolved_origin_node.get("widgets_values")
                            if isinstance(prim_widgets_values, list) and prim_widgets_values:
                                value = prim_widgets_values[0]
                                value_set = True
                        else:
                            value = [str(origin_node_id), int(origin_slot)]
                            value_set = True

                if not value_set and has_widget:
                    if isinstance(widgets_values, list) and widget_index < len(widgets_values):
                        value = widgets_values[widget_index]
                        value_set = True
                    elif isinstance(widgets_values, list):
                        value = None
                        value_set = True

                if has_widget:
                    widget_index += 1

                if not value_set:
                    continue

                if has_widget:
                    widget_group.append((name, value))
                else:
                    link_group.append((name, value))

            inputs_obj = dict(widget_group + link_group)
        elif isinstance(node_inputs, dict):
            inputs_obj = node_inputs
        else:
            inputs_obj = {}

        node_struct = {"inputs": inputs_obj, "class_type": class_type}
        try:
            title = nodes.NODE_DISPLAY_NAME_MAPPINGS.get(class_type)
            if isinstance(title, str) and title.strip():
                node_struct["_meta"] = {"title": title}
        except Exception:
            pass

        processed_nodes.append((node_id, node_id_str, node_struct))

    processed_nodes.sort(key=lambda x: x[0])
    prompt_graph = {node_id_str: node_struct for _, node_id_str, node_struct in processed_nodes}
    return prompt_graph, errors, fatal


def _normalize_loaded_workflow(workflow_json) -> tuple[dict, list, bool, bool]:
    if not isinstance(workflow_json, dict):
        return {}, [{"error": "workflow_root_not_object"}], True, False
    if "nodes" in workflow_json and isinstance(workflow_json.get("nodes"), list):
        g, errs, fatal = _convert_ui_workflow_to_prompt(workflow_json)
        return g, errs, fatal, True
    return workflow_json, [], False, False

def _is_ui_workflow_dict(obj) -> bool:
    return isinstance(obj, dict) and isinstance(obj.get("nodes"), list) and isinstance(obj.get("links"), list)

def _is_prompt_graph_dict(obj) -> bool:
    if not isinstance(obj, dict):
        return False
    sample = 0
    for k, v in obj.items():
        if not isinstance(k, str):
            continue
        if not isinstance(v, dict):
            continue
        if "class_type" not in v or "inputs" not in v:
            continue
        if not isinstance(v.get("inputs"), dict):
            continue
        sample += 1
        if sample >= 2:
            return True
    return sample >= 1


def _read_json_file(path: str):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def _build_extra_pnginfo(workflow_name: str, prompt_graph: dict) -> dict:
    extra_pnginfo = {"workflowName": workflow_name}
    user_file = _resolve_user_default_workflow_file(workflow_name)
    if user_file and os.path.isfile(user_file):
        try:
            user_json = _read_json_file(user_file)
            if _is_ui_workflow_dict(user_json):
                extra_pnginfo["workflow"] = user_json
        except Exception:
            pass
    if "workflow" not in extra_pnginfo:
        workflow_file = _resolve_workflow_file(workflow_name)
        if workflow_file and os.path.isfile(workflow_file):
            try:
                wf_json = _read_json_file(workflow_file)
                if _is_ui_workflow_dict(wf_json):
                    extra_pnginfo["workflow"] = wf_json
            except Exception:
                pass
    if isinstance(prompt_graph, dict):
        extra_pnginfo["prompt"] = prompt_graph
    return extra_pnginfo

def _is_link_value(v) -> bool:
    if not isinstance(v, list) or len(v) != 2:
        return False
    return isinstance(v[0], str) and isinstance(v[1], int)


def _normalize_prompt_graph_for_export(prompt_graph: dict) -> dict:
    if not isinstance(prompt_graph, dict):
        return prompt_graph

    ordered_keys = []
    for k in prompt_graph.keys():
        if not isinstance(k, str):
            continue
        try:
            ordered_keys.append((int(k), k))
        except Exception:
            ordered_keys.append((10**18, k))
    ordered_keys.sort(key=lambda x: x[0])

    for _, key in ordered_keys:
        node_struct = prompt_graph.get(key)
        if not isinstance(node_struct, dict):
            continue
        inputs = node_struct.get("inputs")
        if isinstance(inputs, dict) and inputs:
            widget_items = []
            link_items = []
            for in_key, in_val in inputs.items():
                if _is_link_value(in_val):
                    link_items.append((in_key, in_val))
                else:
                    widget_items.append((in_key, in_val))
            node_struct["inputs"] = dict(widget_items + link_items)

        if "_meta" in node_struct:
            continue
        class_type = node_struct.get("class_type")
        if not isinstance(class_type, str) or not class_type.strip():
            continue
        try:
            title = nodes.NODE_DISPLAY_NAME_MAPPINGS.get(class_type)
            if isinstance(title, str) and title.strip():
                node_struct["_meta"] = {"title": title}
        except Exception:
            continue

    ordered_graph = {}
    for _, key in ordered_keys:
        ordered_graph[key] = prompt_graph.get(key)
    return ordered_graph


def _save_converted_prompt_to_plugin_workflows(workflow_name: str, prompt_graph: dict) -> str:
    target = _resolve_plugin_workflow_file(workflow_name)
    if not target:
        return ""

    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
    except Exception:
        return ""

    try:
        if os.path.exists(target):
            base, ext = os.path.splitext(target)
            backup = f"{base}.bak{ext or '.json'}"
            try:
                for fname in os.listdir(os.path.dirname(target)):
                    if not isinstance(fname, str):
                        continue
                    if not fname.startswith(os.path.basename(base) + ".bak."):
                        continue
                    if ext and not fname.endswith(ext):
                        continue
                    try:
                        os.remove(os.path.join(os.path.dirname(target), fname))
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                if os.path.exists(backup):
                    try:
                        os.remove(backup)
                    except Exception:
                        pass
                os.replace(target, backup)
            except Exception:
                try:
                    if os.path.exists(backup):
                        try:
                            os.remove(backup)
                        except Exception:
                            pass
                    os.rename(target, backup)
                except Exception:
                    pass
    except Exception:
        pass

    try:
        prompt_graph = _normalize_prompt_graph_for_export(prompt_graph)
        with open(target, "w", encoding="utf-8") as f:
            json.dump(prompt_graph, f, ensure_ascii=False, indent=2)
    except Exception:
        return ""

    return os.path.abspath(target)

def _try_load_user_ui_workflow_and_convert(workflow_name: str) -> tuple[dict | None, list, bool]:
    user_workflow_file = _resolve_user_default_workflow_file(workflow_name)
    if not user_workflow_file:
        return None, [], False
    try:
        with open(user_workflow_file, "r", encoding="utf-8") as f:
            workflow_json = json.load(f)
    except Exception:
        return None, [{"error": "user_workflow_read_failed", "path": user_workflow_file}], True

    if not _is_ui_workflow_dict(workflow_json):
        return None, [], False

    prompt_graph, errors, fatal = _convert_ui_workflow_to_prompt(workflow_json)
    if fatal:
        return None, errors, True

    if isinstance(prompt_graph, dict) and prompt_graph:
        _save_converted_prompt_to_plugin_workflows(workflow_name, prompt_graph)
    return prompt_graph, errors, False

def _install_impact_add_queue_server_side_patch():
    if getattr(server.PromptServer, _PATCH_IMPACT_QUEUE_FLAG, False):
        return

    original_send_sync = server.PromptServer.send_sync

    def patched_send_sync(self, event, data, sid=None):
        try:
            if event == "impact-node-feedback" and isinstance(data, dict):
                prompt_id = getattr(self, "last_prompt_id", None)
                if isinstance(prompt_id, str) and prompt_id:
                    pending = getattr(self, "_workflow_prompt_pending_widget_updates", None)
                    if not isinstance(pending, dict):
                        pending = {}
                        setattr(self, "_workflow_prompt_pending_widget_updates", pending)
                    p = pending.get(prompt_id)
                    if not isinstance(p, dict):
                        p = {}
                        pending[prompt_id] = p
                    node_id = str(data.get("node_id") or "")
                    widget_name = str(data.get("widget_name") or "")
                    if node_id and widget_name:
                        n = p.get(node_id)
                        if not isinstance(n, dict):
                            n = {}
                            p[node_id] = n
                        n[widget_name] = data.get("value")
        except Exception:
            pass

        if event == "impact-add-queue":
            try:
                prompt_id = getattr(self, "last_prompt_id", None)
                if isinstance(prompt_id, str) and prompt_id:
                    item_snapshot = None
                    item_id_snapshot = None
                    try:
                        with self.prompt_queue.mutex:
                            for item_id, item in self.prompt_queue.currently_running.items():
                                if isinstance(item, (list, tuple)) and len(item) >= 6 and item[1] == prompt_id:
                                    item_id_snapshot = item_id
                                    item_snapshot = copy.deepcopy(item)
                                    break
                    except Exception:
                        item_snapshot = None

                    if isinstance(item_snapshot, (list, tuple)) and len(item_snapshot) >= 6:
                        extra_data = item_snapshot[3].copy() if isinstance(item_snapshot[3], dict) else {}
                        if extra_data.get("_workflow_prompt_source") == "api":
                            prompt = copy.deepcopy(item_snapshot[2]) if isinstance(item_snapshot[2], dict) else None
                            if isinstance(prompt, dict):
                                pending = getattr(self, "_workflow_prompt_pending_widget_updates", None)
                                widget_updates = None
                                if isinstance(pending, dict):
                                    widget_updates = pending.pop(prompt_id, None)
                                if isinstance(widget_updates, dict):
                                    for node_id, updates in widget_updates.items():
                                        if not isinstance(updates, dict):
                                            continue
                                        node = prompt.get(str(node_id))
                                        if not isinstance(node, dict):
                                            continue
                                        inputs = node.get("inputs")
                                        if not isinstance(inputs, dict):
                                            continue
                                        for k, v in updates.items():
                                            if isinstance(k, str) and k:
                                                inputs[k] = v

                                number = getattr(self, "number", 0)
                                try:
                                    self.number += 1
                                except Exception:
                                    pass
                                new_prompt_id = str(uuid.uuid4())
                                extra_data["create_time"] = int(time.time() * 1000)
                                self.prompt_queue.put((number, new_prompt_id, prompt, extra_data, item_snapshot[4], item_snapshot[5]))
                                try:
                                    self.queue_updated()
                                except Exception:
                                    pass
                                return
            except Exception:
                pass

        return original_send_sync(self, event, data, sid=sid)

    server.PromptServer.send_sync = patched_send_sync
    setattr(server.PromptServer, _PATCH_IMPACT_QUEUE_FLAG, True)



def _apply_node_info_list_strict(prompt_graph: dict, node_info_list) -> tuple[list, bool]:
    errors = []
    fatal = False
    if node_info_list is None or node_info_list == "":
        return errors, fatal
    if not isinstance(node_info_list, list):
        errors.append({"index": 0, "error": "nodeInfoList_not_list"})
        return errors, True
    for i, item in enumerate(node_info_list):
        if not isinstance(item, dict):
            errors.append({"index": i, "error": "node_info_not_object"})
            fatal = True
            continue
        node_id = str(item.get("nodeId") or "").strip()
        field_name = str(item.get("fieldName") or "").strip()
        if not node_id or not field_name:
            errors.append({"index": i, "error": "missing_nodeId_or_fieldName"})
            fatal = True
            continue
        node = prompt_graph.get(node_id)
        if not isinstance(node, dict):
            errors.append({"index": i, "error": "node_not_found", "nodeId": node_id})
            fatal = True
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            errors.append({"index": i, "error": "node_inputs_not_object", "nodeId": node_id})
            fatal = True
            continue
        if field_name not in inputs:
            errors.append({"index": i, "error": "field_not_found", "nodeId": node_id, "fieldName": field_name})
            fatal = True
            continue
        inputs[field_name] = item.get("fieldValue")
    return errors, fatal


async def _send_callback(callback_url: str, payload: dict, headers: dict | None):
    if not isinstance(callback_url, str) or not callback_url.strip():
        return
    callback_url = callback_url.strip()
    if not (callback_url.startswith("http://") or callback_url.startswith("https://")):
        return
    request_headers = {}
    if isinstance(headers, dict):
        for k, v in headers.items():
            if not isinstance(k, str):
                continue
            if isinstance(v, (str, int, float, bool)):
                request_headers[k] = str(v)
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(callback_url, json=payload, headers=request_headers if request_headers else None) as resp:
            await resp.text()


def _schedule_callback(server_instance, extra_data: dict, prompt_id: str, status: str, msg: str, result: dict):
    if not isinstance(extra_data, dict):
        return
    callback_url = extra_data.get("callback_url")
    callback_headers = extra_data.get("callback_headers")
    callback_context = extra_data.get("callback_context")
    if not isinstance(callback_url, str) or not callback_url.strip():
        return
    loop = getattr(server_instance, "loop", None)
    if loop is None:
        return
    payload = {
        "prompt_id": prompt_id,
        "status": status,
        "msg": msg,
        "completed": False,
        "result": result,
        "context": callback_context,
        "timestamp": int(time.time() * 1000),
        "callback_attempt": 1,
        "callback_max_attempts": 1,
    }
    loop.call_soon_threadsafe(
        asyncio.create_task,
        _send_callback(
            callback_url=callback_url,
            payload=payload,
            headers=callback_headers if isinstance(callback_headers, dict) else None,
        ),
    )


def register_workflow_prompt_routes():
    server_instance = getattr(server.PromptServer, "instance", None)
    if server_instance is None:
        return
    routes = getattr(server_instance, "routes", None)
    if routes is None:
        return
    _install_impact_add_queue_server_side_patch()

    async def post_prompt_workflow(request: web.Request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)

        workflow_name = body.get("workflowName")
        user_file = _resolve_user_default_workflow_file(workflow_name)
        plugin_file = _resolve_plugin_workflow_file(workflow_name)

        prompt_graph = None

        def _fail_with_callback(msg, errors=None, http_status=400, error_code="workflow_file_invalid_graph"):
            extra_data = body.get("extra_data") if isinstance(body.get("extra_data"), dict) else {}
            prompt_id = str(body.get("prompt_id", uuid.uuid4()))
            _schedule_callback(
                server_instance,
                extra_data,
                prompt_id=prompt_id,
                status="error",
                msg=msg,
                result={"workflowName": workflow_name, "errors": errors or []},
            )
            return web.json_response(
                {"error": error_code, "workflowName": workflow_name, "errors": errors or [], "prompt_id": prompt_id},
                status=http_status,
            )

        def _is_user_newer_than_plugin():
            if not (user_file and os.path.isfile(user_file)):
                return False
            if not (plugin_file and os.path.isfile(plugin_file)):
                return True
            try:
                return os.path.getmtime(user_file) > os.path.getmtime(plugin_file)
            except Exception:
                return False

        def _load_plugin_prompt_if_valid():
            if not (plugin_file and os.path.isfile(plugin_file)):
                return None
            try:
                plugin_json = _read_json_file(plugin_file)
            except Exception:
                return None
            if _is_ui_workflow_dict(plugin_json):
                g, errs, fatal = _convert_ui_workflow_to_prompt(plugin_json)
                if fatal:
                    return None
                if isinstance(g, dict) and g:
                    _save_converted_prompt_to_plugin_workflows(workflow_name, g)
                    return g
                return None
            return plugin_json if _is_prompt_graph_dict(plugin_json) else None

        def _load_user_workflow_and_sync_to_plugin():
            if not (user_file and os.path.isfile(user_file)):
                return None
            try:
                user_json = _read_json_file(user_file)
            except Exception:
                return None
            if _is_ui_workflow_dict(user_json):
                g, errs, fatal = _convert_ui_workflow_to_prompt(user_json)
                if fatal:
                    return None
                if isinstance(g, dict) and g:
                    _save_converted_prompt_to_plugin_workflows(workflow_name, g)
                    return g
                return None
            if _is_prompt_graph_dict(user_json):
                _save_converted_prompt_to_plugin_workflows(workflow_name, user_json)
                return user_json
            return None

        plugin_prompt = _load_plugin_prompt_if_valid()
        user_is_newer = _is_user_newer_than_plugin()

        if plugin_prompt is not None and not user_is_newer:
            prompt_graph = plugin_prompt
        else:
            prompt_graph = _load_user_workflow_and_sync_to_plugin()
            if prompt_graph is None:
                prompt_graph = plugin_prompt

        if prompt_graph is None:
            workflow_file = _resolve_workflow_file(workflow_name)
            if not workflow_file:
                extra_data = body.get("extra_data") if isinstance(body.get("extra_data"), dict) else {}
                prompt_id = str(body.get("prompt_id", uuid.uuid4()))
                _schedule_callback(
                    server_instance,
                    extra_data,
                    prompt_id=prompt_id,
                    status="error",
                    msg="workflow_not_found",
                    result={"workflowName": workflow_name},
                )
                return web.json_response({"error": "workflow_not_found", "workflowName": workflow_name, "prompt_id": prompt_id}, status=404)

            try:
                workflow_json = _read_json_file(workflow_file)
            except Exception:
                return _fail_with_callback("workflow_file_invalid", [{"error": "workflow_read_failed", "path": workflow_file}], 400, "workflow_file_invalid")

            prompt_graph, normalize_errors, normalize_fatal, normalize_converted = _normalize_loaded_workflow(workflow_json)
            if normalize_fatal:
                return _fail_with_callback("workflow_file_invalid_graph", normalize_errors, 400, "workflow_file_invalid_graph")
            if not isinstance(prompt_graph, dict):
                return _fail_with_callback("workflow_file_invalid_graph", [{"error": "workflow_root_not_object"}], 400, "workflow_file_invalid_graph")
            if normalize_converted and isinstance(prompt_graph, dict) and prompt_graph:
                _save_converted_prompt_to_plugin_workflows(workflow_name, prompt_graph)

        if not isinstance(prompt_graph, dict):
            return _fail_with_callback("workflow_file_invalid_graph", [{"error": "workflow_root_not_object"}], 400, "workflow_file_invalid_graph")

        node_info_errors, node_info_fatal = _apply_node_info_list_strict(prompt_graph, body.get("nodeInfoList"))

        prompt_id = str(body.get("prompt_id", uuid.uuid4()))
        json_data = {
            "prompt": prompt_graph,
            "extra_data": body.get("extra_data") if isinstance(body.get("extra_data"), dict) else {},
        }

        if "client_id" in body and isinstance(body.get("client_id"), str):
            json_data["client_id"] = body.get("client_id")
        if "partial_execution_targets" in body and isinstance(body.get("partial_execution_targets"), list):
            json_data["partial_execution_targets"] = body.get("partial_execution_targets")

        if "number" in json_data:
            try:
                number = float(json_data["number"])
            except Exception:
                number = server_instance.number
        else:
            number = server_instance.number
            if "front" in json_data and json_data.get("front"):
                number = -number
            server_instance.number += 1

        prompt = json_data.get("prompt")
        partial_execution_targets = json_data.get("partial_execution_targets")

        if node_info_fatal:
            _schedule_callback(
                server_instance,
                json_data.get("extra_data"),
                prompt_id=prompt_id,
                status="error",
                msg="nodeInfoList_invalid",
                result={"nodeInfoErrors": node_info_errors},
            )
            return web.json_response(
                {"error": "nodeInfoList_invalid", "nodeInfoErrors": node_info_errors, "prompt_id": prompt_id},
                status=400,
            )

        server_instance.node_replace_manager.apply_replacements(prompt)

        valid = await execution.validate_prompt(prompt_id, prompt, partial_execution_targets)

        extra_data = json_data.get("extra_data") if isinstance(json_data.get("extra_data"), dict) else {}
        if "client_id" in json_data:
            extra_data["client_id"] = json_data["client_id"]
        if "extra_pnginfo" not in extra_data:
            extra_data["extra_pnginfo"] = _build_extra_pnginfo(workflow_name, prompt)
        elif isinstance(extra_data.get("extra_pnginfo"), dict):
            extra_data["extra_pnginfo"].setdefault("workflowName", workflow_name)
        extra_data["create_time"] = int(time.time() * 1000)
        extra_data["_workflow_prompt_source"] = "api"

        if not valid[0]:
            _schedule_callback(
                server_instance,
                extra_data,
                prompt_id=prompt_id,
                status="error",
                msg=str(valid[1] or "invalid_prompt")[:800],
                result={"node_errors": valid[3], "nodeInfoErrors": node_info_errors},
            )
            return web.json_response(
                {"error": valid[1], "node_errors": valid[3], "nodeInfoErrors": node_info_errors, "prompt_id": prompt_id},
                status=400,
            )

        outputs_to_execute = valid[2]
        sensitive = {}
        for sensitive_key in execution.SENSITIVE_EXTRA_DATA_KEYS:
            if sensitive_key in extra_data:
                sensitive[sensitive_key] = extra_data.pop(sensitive_key)

        server_instance.prompt_queue.put((number, prompt_id, prompt, extra_data, outputs_to_execute, sensitive))

        return web.json_response(
            {"prompt_id": prompt_id, "number": number, "node_errors": valid[3], "nodeInfoErrors": node_info_errors}
        )

    routes.post("/prompt_workflow")(post_prompt_workflow)
