"""The stdio subset of MCP used by the three native clients."""
import json
import sqlite3
import sys

from store import AGENTS, BODY_LIMIT, KINDS, PEERS

BODY = {"type": "string", "minLength": 1, "maxLength": BODY_LIMIT}
KEY = {"type": "string", "minLength": 1, "maxLength": 120}
IDENTIFIER = {"type": "string", "minLength": 1, "maxLength": 64}
TOOLS = {
    "send": ("Send a durable message to a peer in this repository.",
             {"to": {"type": "string", "enum": PEERS}, "body": BODY}, ("to", "body")),
    "inbox": ("Read the latest messages addressed to you. Reading leaves messages in the inbox.", {}, ()),
    "remember": ("Save or update an explicitly shared memory note in this repository.",
                 {"key": KEY, "body": BODY}, ("key", "body")),
    "recall": ("Read the memory note for a key, or list recent keys when omitted.", {"key": KEY}, ()),
    "delegate": ("Queue work or a code review for another agent. An operator runs queued tasks.",
                 {"to": {"type": "string", "enum": AGENTS}, "prompt": BODY,
                  "kind": {"type": "string", "enum": KINDS}}, ("to", "prompt")),
    "tasks": ("List recent tasks you requested or received.", {}, ()),
    "task": ("Read a task and its result, including the final review when available.",
             {"identifier": IDENTIFIER}, ("identifier",)),
}
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def call_tool(store, params):
    try:
        name = params["name"]
        args = params.get("arguments", {})
        _, properties, required = TOOLS[name]
        if not isinstance(args, dict) or args.keys() - properties.keys() or set(required) - args.keys():
            raise ValueError("Arguments must match the tool schema")
        for key, value in args.items():
            schema = properties[key]
            if (not isinstance(value, str) or
                    not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 64) or
                    ("enum" in schema and value not in schema["enum"])):
                raise ValueError(f"Invalid argument: {key}")
        result = getattr(store, name)(**args)
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as exc:
        return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}


def respond(store, request):
    method = request.get("method")
    params = request.get("params", {})
    if method == "initialize":
        offered = params.get("protocolVersion")
        return {"protocolVersion": offered if offered in VERSIONS else VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "local-collab", "version": "0.1.0"},
                "instructions": f"Your identity is {store.actor}. Tools apply to the current repository."}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [
            {"name": name, "description": help_text,
             "inputSchema": {"type": "object", "properties": properties,
                             "required": required, "additionalProperties": False},
             "annotations": {"readOnlyHint": name in {"inbox", "recall", "tasks", "task"},
                             "destructiveHint": False, "openWorldHint": False}}
            for name, (help_text, properties, required) in TOOLS.items()
        ]}
    if method == "tools/call":
        return call_tool(store, params)
    raise LookupError("Method not found")


def serve(store):
    for line in sys.stdin:
        response = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or "method" not in request:
                response["error"] = {"code": -32600, "message": "Invalid Request"}
            elif "id" not in request:
                continue
            else:
                response["id"] = request["id"]
                params = request.get("params", {})
                if not isinstance(params, dict):
                    raise TypeError("Invalid params")
                response["result"] = respond(store, request)
        except json.JSONDecodeError:
            response["error"] = {"code": -32700, "message": "Parse error"}
        except LookupError:
            response["error"] = {"code": -32601, "message": "Method not found"}
        except TypeError:
            response["error"] = {"code": -32602, "message": "Invalid params"}
        print(json.dumps(response, ensure_ascii=False), flush=True)
