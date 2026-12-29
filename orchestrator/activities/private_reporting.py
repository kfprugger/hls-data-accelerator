"""Publish the accelerator's single-lakehouse models over a configured VNet SQL connection."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote
from uuid import UUID

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared.fabric_client import FabricClient
from shared.onelake_client import private_workspace_id, require_private_fabric_dns

ROOT = Path(__file__).resolve().parents[2]
_GATEWAY = "VirtualNetworkGateway"
_SQL = re.compile(r'Sql\.Database\("[^"\n]+",\s*"[^"\n]+"\)')
_ENTITY = re.compile(
    r"(?m)^(\tpartition [^\n]+) = entity\n\t\tmode: directLake\n\t\tsource\n"
    r"\t\t\tentityName: (\w+)\n\t\t\tschemaName: (\w+)\n\t\t\texpressionSource: (\w+)$"
)


@dataclass(frozen=True)
class ReportProject:
    lakehouse: str
    model: str
    report: str
    model_dir: Path
    report_dir: Path


def project(name: str, toolkit: Path | None = None) -> ReportProject:
    if name == "cma":
        root = ROOT / "phase-2/cma-report"
        model = "healthcare1_msft_cma_semantic_model"
        report = "healthcare1_msft_cma_report"
        return ReportProject("healthcare1_msft_gold_cma", model, report,
                             root / f"{model}.SemanticModel", root / f"{report}.Report")
    if name == "omop":
        root = ROOT / "phase-2/omop-research-report"
        report = "OMOP Academic Research Dashboard"
        model = "healthcare1_msft_omop_semantic_model"
        lakehouse = "healthcare1_msft_gold_omop"
    elif name == "quality":
        root = ROOT / "phase-5/cms-quality-report"
        report = "Population Health & Quality Dashboard"
        model = "Population Health & Quality Semantic Model"
        lakehouse = "healthcare1_reporting_gold"
    elif name == "imaging" and toolkit:
        root = toolkit
        report = model = "ImagingReport"
        lakehouse = "healthcare1_reporting_gold"
    else:
        raise ValueError("Expected cma, omop, quality, or imaging with --toolkit")
    return ReportProject(lakehouse, model, report, root / f"{report}.SemanticModel", root / f"{report}.Report")


def _part(path: str, data: bytes) -> dict[str, str]:
    return {"path": path, "payloadType": "InlineBase64", "payload": base64.b64encode(data).decode("ascii")}


def _sql_query(text: str, server: str, database: str) -> str:
    rewritten, count = _SQL.subn(f'Sql.Database("{server}", "{database}")', text)
    if count != 1 or rewritten.count("Sql.Database") != 1:
        raise ValueError("Expected one SQL database per query in private reporting")
    return rewritten


def direct_query_definition(directory: Path, server: str, database: str) -> dict:
    """Render in memory. Keep the staged HDS M transformations and PBIP model metadata."""
    if (directory / "model.bim").is_file():
        model = json.loads((directory / "model.bim").read_bytes())
        for table in model["model"]["tables"]:
            partition, = table["partitions"]
            if partition["mode"] != "directQuery" or partition["source"]["type"] != "m":
                raise ValueError("HDS model requires SQL DirectQuery partitions")
            source = partition["source"]
            source["expression"] = _sql_query("\n".join(source["expression"]), server, database).splitlines()
        metadata = directory / "definition.pbism"
        if not metadata.is_file():
            metadata = directory / "definition.pbidataset"
        return {"format": "TMSL", "parts": [_part("definition.pbism", metadata.read_bytes()),
                                           _part("model.bim", json.dumps(model).encode())]}

    parts = [_part("definition.pbism", (directory / "definition.pbism").read_bytes())]
    definition = directory / "definition"
    expressions = definition / "expressions.tmdl"
    shared = None
    if expressions.is_file():
        text = expressions.read_text(encoding="utf-8-sig")
        shared, = re.findall(r"(?m)^expression (\w+) =", text)
    sql_tables = 0
    for file in sorted(definition.rglob("*.tmdl")):
        text = file.read_text(encoding="utf-8-sig")
        if file == expressions:
            text = _sql_query(text, server, database)
        elif file.parent.name == "tables":
            partitions = re.findall(r"(?m)^\tpartition .+ = (\w+)$", text)
            if not partitions and "\tmeasure " in text and "\tcolumn " not in text and "\tpartition " not in text:
                # A measures-only table has no storage partition.
                parts.append(_part(file.relative_to(directory).as_posix(), text.encode()))
                continue
            if partitions == ["entity"]:
                match = _ENTITY.search(text)
                if not match or match[4] != shared:
                    raise ValueError(f"Unsupported Direct Lake source in {file.name}")
                # Use entityName, not the display name (ImagingStudy maps to ImagingStudyReporting).
                m = (f'{match[1]} = m\n\t\tmode: directQuery\n\t\tsource =\n'
                     f'\t\t\t{shared}{{[Schema="{match[3]}",Item="{match[2]}"]}}[Data]')
                text = text[:match.start()] + m + text[match.end():]
                sql_tables += 1
            elif partitions == ["m"] and "\t\tmode: directQuery\n" in text:
                text = _sql_query(text, server, database)
                sql_tables += 1
            elif partitions != ["calculated"] or "DATATABLE(" not in text:
                raise ValueError(f"Unsupported private partition in {file.name}")
        if re.search(r"(?im)^\s*(?:mode|defaultMode|directLakeBehavior):\s*directlake|^\s*partition .+ = entity$", text):
            raise ValueError(f"Unconverted Direct Lake source in {file.name}")
        parts.append(_part(file.relative_to(directory).as_posix(), text.encode()))
    if not sql_tables:
        raise ValueError("No SQL tables found for private reporting")
    return {"format": "TMDL", "parts": parts}


def report_definition(directory: Path, model_id: str) -> dict:
    # PBIR v4 accepts a model UUID alone; do not retain exported workspace names or dataset IDs.
    pbir = {"version": "4.0", "datasetReference": {"byConnection": {"connectionString": f"semanticmodelid={UUID(model_id)}"}}}
    parts = [_part("definition.pbir", json.dumps(pbir).encode())]
    modern = (directory / "definition/report.json").is_file()
    if not modern:
        parts.append(_part("report.json", (directory / "report.json").read_bytes()))
        for theme in directory.glob("CY*.json"):
            parts.append(_part(f"StaticResources/SharedResources/BaseThemes/{theme.name}", theme.read_bytes()))
    for folder in ("definition", "StaticResources"):
        for file in sorted((directory / folder).rglob("*")):
            if file.is_file() and not file.name.startswith("."):
                parts.append(_part(file.relative_to(directory).as_posix(), file.read_bytes()))
    return {"format": "PBIR" if modern else "PBIR-Legacy", "parts": parts}


def _list(fabric: FabricClient, endpoint: str):
    path = endpoint
    while True:
        page = fabric.call("GET", path)
        yield from page["value"]
        token = page.get("continuationToken")
        if not token:
            return
        path = f"{endpoint}?continuationToken={quote(unquote(token), safe='')}"


def _verify_online(fabric: FabricClient, connection_id: str) -> None:
    response = fabric.request_raw("POST", f"/connections/{connection_id}/testConnection")
    if response.status_code == 202:
        operation = UUID(response.headers["x-ms-operation-id"])
        fabric._poll_lro(response)
        status = fabric.call("GET", f"/operations/{operation}/result")
    else:
        status = response.json()
    if status.get("status") != "Online":
        raise RuntimeError("The VNet SQL gateway connection is not online")


@dataclass(frozen=True)
class PrivateReporting:
    data: str
    reporting: str
    gateway: str

    @classmethod
    def from_env(cls, workspace_id: str = "") -> PrivateReporting:
        data = private_workspace_id()
        if not data or (workspace_id and workspace_id.lower() != data):
            raise ValueError("Private reporting requires the runner's private data workspace")
        reporting = UUID(os.getenv("HLS_REPORTING_WORKSPACE_ID", ""))
        gateway = UUID(os.getenv("HLS_REPORTING_GATEWAY_ID", ""))
        if not reporting.int or not gateway.int or str(reporting) == data:
            raise ValueError("Private reporting requires a separate reporting workspace and VNet gateway")
        return cls(data, str(reporting), str(gateway))

    def _sql_source(self, fabric: FabricClient, lakehouse: str) -> tuple[str, str]:
        item = fabric.find_item(self.data, lakehouse, "Lakehouse")
        if not item:
            raise RuntimeError(f"Private lakehouse not found: {lakehouse}")
        detail = fabric.call("GET", f"/workspaces/{self.data}/lakehouses/{item['id']}")
        sql = detail["properties"]["sqlEndpointProperties"]
        zone = f"z{self.data[:2]}"
        match = re.fullmatch(rf"([a-z0-9-]+)(?:\.{zone})?\.datawarehouse\.fabric\.microsoft\.com", sql["connectionString"].lower())
        if not match:
            raise ValueError(f"Unexpected SQL endpoint for private lakehouse {lakehouse}")
        host = f"{match[1]}.{zone}.datawarehouse.fabric.microsoft.com"
        require_private_fabric_dns(host)
        return host, str(UUID(sql["id"]))

    def _gateway_connections(self, fabric: FabricClient, paths: set[str]) -> dict[str, str]:
        # OAuth2 consent is interactive. Do not substitute workspace identity or a cloud connection.
        deadline = time.monotonic() + 45 * 60
        announced = set()
        while time.monotonic() < deadline:
            found = {}
            for c in _list(fabric, "/connections"):
                details = c.get("connectionDetails") or {}
                path = details.get("path")
                credentials = c.get("credentialDetails") or {}
                if (c.get("connectivityType") != _GATEWAY or c.get("gatewayId") != self.gateway
                        or details.get("type") != "SQL" or path not in paths
                        or credentials.get("credentialType") not in ("OAuth2", "ServicePrincipal")
                        or credentials.get("connectionEncryption") != "Encrypted"):
                    continue
                if path in found:
                    raise RuntimeError(f"Ambiguous SQL connections for {path} on VNet gateway {self.gateway}")
                found[path] = str(UUID(c["id"]))
            missing = paths - found.keys()
            if not missing:
                for connection_id in found.values():
                    _verify_online(fabric, connection_id)
                return found
            for path in sorted(missing - announced):
                server, database = path.split(";")
                print(f"HLS_GATEWAY_SETUP: In Manage connections and gateways, create an encrypted SQL Server "
                      f"connection on VNet gateway {self.gateway}. Server: {server}. Database: {database}. "
                      "Sign in with OAuth2 and grant the deployment identity access. Waiting up to 45 minutes.",
                      flush=True)
            announced.update(missing)
            time.sleep(max(0, min(30, deadline - time.monotonic())))
        raise TimeoutError(f"Missing encrypted SQL connections on VNet gateway {self.gateway}: {sorted(announced)}")

    def _put(self, fabric: FabricClient, name: str, kind: str, definition: dict) -> str:
        item = fabric.find_item(self.reporting, name, kind)
        if item:
            fabric.update_item_definition(self.reporting, item["id"], {"definition": definition})
        else:
            fabric.create_item(self.reporting, name, kind, definition)
            # An asynchronous create returns operation metadata, not an item ID.
            item = fabric.find_item(self.reporting, name, kind)
            if not item:
                raise RuntimeError(f"Reporting workspace did not expose {kind} {name}")
        return str(UUID(item["id"]))

    def bind(self, fabric: FabricClient, model_id: str, details: dict, connection_id: str) -> None:
        path = f"/workspaces/{self.reporting}/items/{model_id}/connections"
        sources = list(_list(fabric, path))
        if len(sources) != 1 or sources[0].get("connectionDetails") != details:
            raise RuntimeError("Semantic model does not reference exactly the private lakehouse SQL source")
        binding = {"id": connection_id, "connectivityType": _GATEWAY, "connectionDetails": details}
        fabric.call("POST", f"/workspaces/{self.reporting}/semanticModels/{model_id}/bindConnection",
                    {"connectionBinding": binding})
        bound = list(_list(fabric, path))
        expected = {**binding, "gatewayId": self.gateway}
        if len(bound) != 1 or any(bound[0].get(k) != v for k, v in expected.items()):
            raise RuntimeError("Fabric did not confirm the exact VNet gateway binding")

    def publish(self, fabric: FabricClient, *projects: ReportProject) -> list[dict[str, str]]:
        endpoints = {p: self._sql_source(fabric, p.lakehouse) for p in projects}
        connections = self._gateway_connections(fabric, {f"{s};{d}" for s, d in endpoints.values()})
        results = []
        for source, (server, database) in endpoints.items():
            details = {"type": "SQL", "path": f"{server};{database}"}
            definition = direct_query_definition(source.model_dir, server, database)
            model_id = self._put(fabric, source.model, "SemanticModel", definition)
            self.bind(fabric, model_id, details, connections[details["path"]])
            report_id = self._put(fabric, source.report, "Report", report_definition(source.report_dir, model_id))
            results.append({"workspace_id": self.reporting, "semantic_model_id": model_id, "report_id": report_id})
        return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", choices=("cma", "quality", "imaging", "omop"))
    parser.add_argument("--toolkit", type=Path)
    args = parser.parse_args()
    target = PrivateReporting.from_env()
    print(json.dumps(target.publish(FabricClient(), project(args.project, args.toolkit))))
