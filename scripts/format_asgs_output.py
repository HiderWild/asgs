#!/usr/bin/env python3
"""Print a readable summary of one ASGS JSON result read from standard input.

Used by the ``start.sh`` wrapper to turn the compact one-line JSON emitted by
``asgs-workspace`` into a few human-readable lines. Non-JSON input (help text,
pass-through output) is echoed unchanged.
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    text = sys.stdin.read().strip()
    if not text:
        return 0
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        print(text)
        return 0

    status = obj.get("status")
    if status == "ready":
        inst = obj.get("instance") or {}
        print("ASGS workbench: ready")
        if "api_alive" in obj:
            print(f"  api: {obj['api_alive']}   ui: {obj['ui_alive']}")
        print(f"  API: {inst.get('api_url')}")
        print(f"  UI : {inst.get('ui_url')}")
        print(f"  api log: {inst.get('api_log')}")
        print(f"  ui log : {inst.get('ui_log')}")
        service = obj.get("service")
        if service and service.get("installed"):
            print(f"  service: installed ({service.get('kind')})")
    elif status == "starting":
        print("ASGS workbench: starting")
    elif status == "stopped":
        print("ASGS workbench: stopped")
        service = obj.get("service") or {}
        if service.get("installed"):
            print(f"  service: installed ({service.get('kind')}, {service.get('service_name')})")
        else:
            print("  service: not installed")
    elif status == "installed":
        service = obj.get("service") or {}
        print("ASGS autostart service: installed")
        print(f"  kind: {service.get('kind')}   name: {service.get('service_name')}")
        print(
            f"  API: http://{service.get('api_host')}:{service.get('api_port')}"
            f"   UI: http://{service.get('ui_host')}:{service.get('ui_port')}"
        )
        print(f"  project: {service.get('project_root')}")
    elif status == "uninstalled":
        print("ASGS autostart service: uninstalled")
        if obj.get("service_name"):
            print(f"  removed: {obj['service_name']}")
        if obj.get("stopped_pids"):
            print(f"  stopped pids: {', '.join(map(str, obj['stopped_pids']))}")
    elif status == "not_installed":
        print("ASGS autostart service: not installed")
    elif status == "error":
        error = obj.get("error") or {}
        print(f"ASGS error: {error.get('message')} [{error.get('code')}]")
        if error.get("details"):
            print(json.dumps(error["details"], ensure_ascii=False, indent=2))
    else:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
