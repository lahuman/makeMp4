"""Local JSON-RPC stdio adapter for the bounded syd command set."""
import json
import sys

import media_runtime
from agent_cli import compact, execute, parser

# Only expose the approved subset of CLI arguments.
TOOLS = {
    "scan": ("Count local media", "folder detail limit offset"),
    "create": ("Compose a v3 draft. Supply output to also render MP4.",
               "project media images audio preset title ending subtitles portrait seconds output"),
    "inspect": ("Summarize project or page through clips", "project timeline from to limit offset fields"),
    "apply": ("Apply JSON edit array atomically", "project operations revision dry_run"),
    "preview": ("Save a JPEG contact sheet", "project sheet output"),
    "render": ("Export verified MP4", "project output background gpu audio_mode"),
    "status": ("Check a background render", "job"),
}


def describe(name):
    description, keys = TOOLS[name]
    required, props = [], {}
    actions = parser(name)._actions
    fields = {(a.option_strings[0].removeprefix("--").replace("-", "_") if a.option_strings else a.dest): a
              for a in actions}
    for key in keys.split():
        if key == "operations":
            required.append(key)
            props[key] = dict(type="array", items=dict(type="object"),
                              description="op: title, ending, text, volume, fade, motion, transition, subtitles")
            continue
        action = fields[key]
        if action.required and action.nargs != "?":
            required.append(key)
        kind = "boolean" if action.nargs == 0 else {int: "integer", float: "number"}.get(action.type, "string")
        props[key] = dict(type=kind)
        if action.choices:
            props[key]["enum"] = list(action.choices)
    return dict(name="video_"+name, description=description,
                inputSchema=dict(type="object", properties=props, required=required, additionalProperties=False))


def call(params):
    tool = params["name"]
    name = tool.removeprefix("video_")
    if tool != "video_"+name or name not in TOOLS:
        raise ValueError()
    args = params.get("arguments", {})
    schema = describe(name)["inputSchema"]
    if not isinstance(args, dict) or args.keys() - schema["properties"].keys() or not set(schema["required"]) <= args.keys():
        raise ValueError()
    argv = [name]
    for key, spec in schema["properties"].items():
        if key not in args:
            continue
        value = args[key]
        kinds = {"boolean":(bool,), "integer":(int,), "number":(float,int), "string":(str,), "array":(list,)}
        if type(value) not in kinds[spec["type"]]:
            raise ValueError()
        if key in ("folder","project","job"):
            if value.startswith("-"):
                raise ValueError()
            argv.append(value)
        elif key == "operations":
            argv.append("--ops="+compact(value))
        elif isinstance(value, bool):
            if value:
                argv.append("--"+key.replace("_","-"))
        else:
            argv.append("--"+key.replace("_","-")+"="+str(value))
    result = execute(argv)
    return dict(content=[dict(type="text", text=compact(result))], isError=not result["ok"])


def serve():
    initialized = False
    negotiated = False
    for line in sys.stdin:
        response = {"jsonrpc":"2.0","id":None}
        try:
            req = json.loads(line)
            if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"),str):
                raise ValueError()
            method = req["method"]
            if "id" not in req:
                if method == "notifications/initialized" and negotiated:
                    initialized = True
                continue
            response["id"] = req["id"]
            if method == "initialize":
                negotiated = True
                response["result"] = dict(protocolVersion="2025-06-18", capabilities={"tools":{}},
                                          serverInfo=dict(name="seonyuldam", version=media_runtime.APP_VERSION))
            elif method == "ping":
                response["result"] = {}
            elif initialized and method == "tools/list":
                response["result"] = dict(tools=[describe(name) for name in TOOLS])
            elif initialized and method == "tools/call":
                response["result"] = call(req["params"])
            else:
                response["error"] = dict(code=-32601, message="Unknown method or not initialized")
        except json.JSONDecodeError:
            response["error"] = dict(code=-32700, message="Parse error")
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            response["error"] = dict(code=-32602, message="Invalid parameters")
        print(compact(response), flush=True)
    return 0
