import sys
import json
import base64
import requests
import time
import subprocess
import shutil
import argparse
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ontology_v2_graph  # noqa: E402

def get_fabric_token():
    az = shutil.which("az") or "az"
    res = subprocess.run([az, "account", "get-access-token", "--resource", "https://api.fabric.microsoft.com", "-o", "json"], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Failed to get az token: {res.stderr.strip()}")
    return json.loads(res.stdout)["accessToken"]

def wait_for_lro(loc, headers, timeout_seconds=1200, interval_seconds=3):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        time.sleep(min(interval_seconds, max(0, deadline - time.monotonic())))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            response = requests.get(loc, headers=headers, timeout=min(60, remaining))
        except requests.exceptions.SSLError:
            raise
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            continue
        if response.status_code in (429, 500, 502, 503, 504):
            continue
        response.raise_for_status()
        op = response.json()
        if time.monotonic() >= deadline:
            break
        status = op.get("status")
        if status in ("Succeeded", "Completed"):
            return op
        if status in ("Failed", "Cancelled", "Canceled", "Deduped"):
            raise RuntimeError(f"Operation did not succeed: {op}")
    raise TimeoutError(f"Operation did not complete within {timeout_seconds} seconds: {loc}")

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-id", required=True)
    parser.add_argument("--ontology-id", required=True)
    parser.add_argument("--graph-id", required=True)
    parser.add_argument("--skip-refresh", action="store_true", help="Materialize definition; the caller owns the subsequent refresh")
    parser.add_argument("--if-empty", action="store_true", help="Preserve an existing populated graph definition")
    args = parser.parse_args()

    token = get_fabric_token()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "x-ms-fabric-skill": "fabriciq-ontology-cli"}
    ws_id = args.workspace_id
    ont_id = args.ontology_id
    graph_id = args.graph_id
    
    print(f"Getting Ontology {ont_id} definition...")
    r = requests.post(f"https://api.fabric.microsoft.com/v1/workspaces/{ws_id}/ontologies/{ont_id}/getDefinition", headers=headers, timeout=60)
    if r.status_code == 200:
        ont_def = r.json()
    elif r.status_code == 202:
        loc = r.headers.get("Location")
        if not loc: loc = f"https://api.fabric.microsoft.com/v1/operations/{r.headers.get('x-ms-operation-id')}"
        wait_for_lro(loc, headers)
        res_uri = loc if loc.endswith("/result") else loc + "/result"
        result = requests.get(res_uri, headers=headers, timeout=60)
        result.raise_for_status()
        ont_def = result.json()
    else:
        r.raise_for_status()

    ontology_parts = {p['path']: base64.b64decode(p['payload']).decode('utf-8') for p in ont_def['definition']['parts']}
    if not ontology_v2_graph.is_v2(ontology_parts):
        raise RuntimeError("Ontology is not a v2 (TMDL) definition; redeploy it with deploy-ontology.ps1 before materializing its graph")
    endpoint_id = ontology_v2_graph.sql_endpoint_id(ontology_parts)
    r = requests.get(f"https://api.fabric.microsoft.com/v1/workspaces/{ws_id}/lakehouses", headers=headers, timeout=60)
    r.raise_for_status()
    lakehouse = next((lh for lh in r.json().get("value", [])
                      if ((lh.get("properties") or {}).get("sqlEndpointProperties") or {}).get("id") == endpoint_id), None)
    if not lakehouse:
        raise RuntimeError(f"No lakehouse in workspace {ws_id} owns the ontology's SQL endpoint {endpoint_id}")
    graph = ontology_v2_graph.build_graph_definition(ontology_parts, ws_id, lakehouse["id"], (lakehouse.get("properties") or {}).get("defaultSchema"))
    graphTypeJson, dataSourcesJson, graphDefinitionJson = graph["graphType.json"], graph["dataSources.json"], graph["graphDefinition.json"]
    nodeTypes, nodeTables = graphTypeJson["nodeTypes"], graphDefinitionJson["nodeTables"]
    print(f"Graph from {lakehouse['displayName']}: {len(nodeTypes)} node types, {len(graphTypeJson['edgeTypes'])} edge types")

    print("Backing up GraphModel...")
    r = requests.post(f"https://api.fabric.microsoft.com/v1/workspaces/{ws_id}/items/{graph_id}/getDefinition", headers=headers, timeout=60)
    if r.status_code == 200:
        graph_def_orig = r.json()
    elif r.status_code == 202:
        loc = r.headers.get("Location")
        if not loc: loc = f"https://api.fabric.microsoft.com/v1/operations/{r.headers.get('x-ms-operation-id')}"
        wait_for_lro(loc, headers)
        res_uri = loc if loc.endswith("/result") else loc + "/result"
        result = requests.get(res_uri, headers=headers, timeout=60)
        result.raise_for_status()
        graph_def_orig = result.json()
    else:
        r.raise_for_status()

    original_type = next((p for p in graph_def_orig['definition']['parts'] if p['path'] == 'graphType.json'), None)
    if args.if_empty and original_type:
        current_type = json.loads(base64.b64decode(original_type['payload']))
        if current_type.get('nodeTypes'):
            print("Existing populated graph definition preserved.")
            return
    if not nodeTypes or not nodeTables:
        raise RuntimeError("Ontology has no materializable Lakehouse nodes; refusing an empty graph definition")
        
    backup_dir = Path(os.environ.get("HLS_DATA_DIR") or ".")
    backup_dir.mkdir(parents=True, exist_ok=True)
    with (backup_dir / f".graph_backup_{graph_id}.json").open("w") as f:
        json.dump(graph_def_orig, f, indent=2)

    parts = graph_def_orig['definition']['parts']
    for p in parts:
        if p['path'] == 'graphType.json':
            p['payload'] = base64.b64encode(json.dumps(graphTypeJson).encode('utf-8')).decode('utf-8')
        elif p['path'] == 'dataSources.json':
            p['payload'] = base64.b64encode(json.dumps(dataSourcesJson).encode('utf-8')).decode('utf-8')
        elif p['path'] == 'graphDefinition.json':
            p['payload'] = base64.b64encode(json.dumps(graphDefinitionJson).encode('utf-8')).decode('utf-8')
            
    print("Updating GraphModel definition...")
    r = requests.post(f"https://api.fabric.microsoft.com/v1/workspaces/{ws_id}/items/{graph_id}/updateDefinition", headers=headers, json={
        "definition": {
            "parts": parts
        }
    }, timeout=60)
    
    if r.status_code == 200:
        print("GraphModel updated directly.")
    elif r.status_code == 202:
        loc = r.headers.get("Location")
        if not loc: loc = f"https://api.fabric.microsoft.com/v1/operations/{r.headers.get('x-ms-operation-id')}"
        wait_for_lro(loc, headers)
        print("GraphModel update LRO completed.")
    else:
        raise RuntimeError(f"Update failed: {r.status_code} {r.text}")
    if args.skip_refresh:
        print("Graph definition materialized; caller must verify the subsequent refresh.")
        return

    print("Triggering graph refresh...")
    r = requests.post(f"https://api.fabric.microsoft.com/v1/workspaces/{ws_id}/graphModels/{graph_id}/jobs/refreshGraph/instances", headers=headers, timeout=60)
    if r.status_code == 202:
        loc = r.headers.get("Location")
        if not loc:
            raise RuntimeError("Graph refresh accepted without a Location; completion cannot be verified")
        job_id = loc.rstrip('/').split('/')[-1]
        loc = f"https://api.fabric.microsoft.com/v1/workspaces/{ws_id}/graphModels/{graph_id}/jobs/instances/{job_id}"
        wait_for_lro(loc, headers, timeout_seconds=1200, interval_seconds=5)
        print("Graph refresh completed.")
    else:
        raise RuntimeError(f"Failed to start refresh: {r.status_code} {r.text}")

if __name__ == "__main__":
    main()
