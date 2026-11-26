"""Build a companion GraphModel definition from a Fabric IQ Ontology v2 (TMDL) definition.

Fabric Data Agents answer ontology questions with GQL against the ontology's companion
GraphModel. A v2 ontology created through REST leaves that GraphModel empty, so the agent has
no ontology runtime until the graph is materialized from the ontology's own bindings.
"""
from __future__ import annotations

import re

_GRAPH_TYPES = {"string": "STRING", "int64": "INT", "double": "FLOAT", "decimal": "FLOAT", "boolean": "BOOLEAN"}
_SQL_DATABASE = re.compile(r'Sql\.Database\(\s*"[^"]+"\s*,\s*"([^"]+)"\s*\)')


def _lines(text: str):
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("///"):
            continue
        yield len(raw) - len(raw.lstrip("\t")), stripped


def _value(line: str, key: str) -> str | None:
    prefix = f"{key}:"
    return line[len(prefix):].strip() if line.startswith(prefix) else None


def _split_column(ref: str) -> tuple[str, str]:
    table, sep, column = ref.partition(".")
    if not sep or not table or not column:
        raise ValueError(f"Expected <table>.<column>, got {ref!r}")
    return table, column


def parse_tables(texts: list[str]) -> dict[str, dict]:
    tables: dict[str, dict] = {}
    for text in texts:
        table = None
        column = None
        for depth, line in _lines(text):
            if depth == 0 and line.startswith("table "):
                table = {"name": line[6:].strip(), "columns": {}, "entityName": None, "schemaName": None}
                tables[table["name"]] = table
            elif table is None:
                continue
            elif depth == 1 and line.startswith("column "):
                column = {"dataType": "string", "sourceColumn": line[7:].strip()}
                table["columns"][line[7:].strip()] = column
            elif depth == 1:
                column = None
            elif depth == 2 and column is not None:
                column["dataType"] = _value(line, "dataType") or column["dataType"]
                column["sourceColumn"] = _value(line, "sourceColumn") or column["sourceColumn"]
            elif depth == 3:
                table["entityName"] = _value(line, "entityName") or table["entityName"]
                table["schemaName"] = _value(line, "schemaName") or table["schemaName"]
    return tables


def parse_entities(texts: list[str]) -> dict[str, dict]:
    entities: dict[str, dict] = {}
    for text in texts:
        entity = None
        prop = None
        for depth, line in _lines(text):
            if depth == 0 and line.startswith("entity "):
                entity = {"name": line[7:].strip(), "backingTable": None, "keyProperty": None, "properties": []}
                entities[entity["name"]] = entity
            elif entity is None:
                continue
            elif depth == 1 and line.startswith("property "):
                prop = {"name": line[9:].strip(), "dataType": "string", "valueColumn": None}
                entity["properties"].append(prop)
            elif depth == 1:
                prop = None
                entity["backingTable"] = _value(line, "backingTable") or entity["backingTable"]
                entity["keyProperty"] = _value(line, "keyProperty") or entity["keyProperty"]
            elif depth == 2 and prop is not None:
                prop["dataType"] = _value(line, "dataType") or prop["dataType"]
            elif depth == 3 and prop is not None:
                prop["valueColumn"] = _value(line, "valueColumn") or prop["valueColumn"]
    return entities


def parse_blocks(text: str, keyword: str, keys: tuple[str, ...]) -> dict[str, dict]:
    blocks: dict[str, dict] = {}
    current = None
    for depth, line in _lines(text):
        if depth == 0 and line.startswith(f"{keyword} "):
            current = {"name": line[len(keyword) + 1:].strip()}
            blocks[current["name"]] = current
        elif current is not None:
            for key in keys:
                value = _value(line, key)
                if value is not None:
                    current[key] = value
    return blocks


def sql_endpoint_id(parts: dict[str, str]) -> str:
    match = _SQL_DATABASE.search(parts.get("expressions.tmdl", ""))
    if not match:
        raise ValueError("Ontology v2 expressions.tmdl does not name a Sql.Database SQL endpoint")
    return match.group(1)


def is_v2(parts: dict[str, str]) -> bool:
    return "database.tmdl" in parts and any(p.startswith("entities/") for p in parts)


def build_graph_definition(parts: dict[str, str], workspace_id: str, lakehouse_id: str, default_schema: str | None = None) -> dict:
    """Return graphType/dataSources/graphDefinition JSON bodies for the ontology's bound entities.

    `parts` maps definition part paths to decoded TMDL text. Entities without a backing table
    (ontology-first entities such as live telemetry) and relationships that touch them are not
    materializable and are skipped. A relationship whose columns do not join an entity key fails.
    """
    tables = parse_tables([t for p, t in parts.items() if p.startswith("tables/")])
    entities = parse_entities([t for p, t in parts.items() if p.startswith("entities/")])
    tom_rels = parse_blocks(parts.get("relationships.tmdl", ""), "relationship", ("fromColumn", "toColumn"))
    ent_rels = parse_blocks(parts.get("entityRelationships.tmdl", ""), "entityRelationship", ("fromEntity", "toEntity", "relationship"))

    data_sources: list[dict] = []
    ds_names: dict[str, str] = {}

    def data_source(table_name: str) -> str:
        if table_name not in ds_names:
            table = tables.get(table_name)
            if not table or not table["entityName"]:
                raise ValueError(f"Table {table_name!r} has no entity partition binding")
            schema = table["schemaName"] if default_schema else None
            folder = f"{schema}/{table['entityName']}" if schema else table["entityName"]
            ds_names[table_name] = f"ds_{len(ds_names)}"
            data_sources.append({"name": ds_names[table_name], "type": "DeltaTable", "properties": {
                "path": f"abfss://{workspace_id}@onelake.dfs.fabric.microsoft.com/{lakehouse_id}/Tables/{folder}"}})
        return ds_names[table_name]

    def source_column(table_name: str, column: str) -> str:
        col = tables.get(table_name, {}).get("columns", {}).get(column)
        if col is None:
            raise ValueError(f"Column {table_name}.{column} is not declared in tables/{table_name}.tmdl")
        return col["sourceColumn"]

    node_types, node_tables, keys = [], [], {}
    for entity in entities.values():
        if not entity["backingTable"] or not entity["keyProperty"]:
            continue
        props, mappings = [], []
        for prop in entity["properties"]:
            if not prop["valueColumn"]:
                continue
            table_name, column = _split_column(prop["valueColumn"])
            if table_name != entity["backingTable"]:
                raise ValueError(f"{entity['name']}.{prop['name']} binds {table_name}, not backing table {entity['backingTable']}")
            props.append({"name": prop["name"], "type": _GRAPH_TYPES.get(prop["dataType"].lower(), "STRING")})
            mappings.append({"propertyName": prop["name"], "sourceColumn": source_column(table_name, column)})
            if prop["name"] == entity["keyProperty"]:
                keys[entity["name"]] = column
        if entity["name"] not in keys:
            raise ValueError(f"{entity['name']} key property {entity['keyProperty']!r} has no backing column")
        node_types.append({"alias": entity["name"], "labels": [entity["name"]], "properties": props,
                           "primaryKeyProperties": [entity["keyProperty"]]})
        node_tables.append({"id": f"nt_{entity['name']}", "nodeTypeAlias": entity["name"],
                            "dataSourceName": data_source(entity["backingTable"]), "propertyMappings": mappings})

    edge_types, edge_tables = [], []
    for rel in ent_rels.values():
        src, dst = entities.get(rel.get("fromEntity")), entities.get(rel.get("toEntity"))
        if not src or not dst or src["name"] not in keys or dst["name"] not in keys:
            continue
        tom = tom_rels.get(rel.get("relationship"))
        if not tom:
            raise ValueError(f"{rel['name']} references undefined relationship {rel.get('relationship')!r}")
        from_table, from_col = _split_column(tom["fromColumn"])
        to_table, to_col = _split_column(tom["toColumn"])

        def endpoint_column(entity: dict) -> str:
            # The edge row lives in the fromColumn table: the entity backed by that table joins on
            # its own key; the other entity joins through the foreign-key column it references.
            if entity["backingTable"] == from_table:
                return keys[entity["name"]]
            if entity["backingTable"] == to_table and to_col == keys[entity["name"]]:
                return from_col
            raise ValueError(f"{rel['name']}: {tom['fromColumn']} -> {tom['toColumn']} does not join {entity['name']}'s key")

        src_col, dst_col = endpoint_column(src), endpoint_column(dst)
        edge_types.append({"alias": rel["name"], "labels": [rel["name"]], "properties": [],
                           "sourceNodeType": {"alias": src["name"]}, "destinationNodeType": {"alias": dst["name"]}})
        edge_tables.append({"id": f"et_{rel['name']}", "edgeTypeAlias": rel["name"], "dataSourceName": data_source(from_table),
                            "propertyMappings": [], "sourceNodeKeyColumns": [source_column(from_table, src_col)],
                            "destinationNodeKeyColumns": [source_column(from_table, dst_col)]})

    schema = "https://developer.microsoft.com/json-schemas/fabric/item/graphIndex/definition"
    return {
        "graphType.json": {"$schema": f"{schema}/graphType/1.0.0/schema.json", "nodeTypes": node_types, "edgeTypes": edge_types},
        "dataSources.json": {"$schema": f"{schema}/dataSources/1.0.0/schema.json", "dataSources": data_sources},
        "graphDefinition.json": {"$schema": f"{schema}/graphDefinition/1.0.0/schema.json", "nodeTables": node_tables, "edgeTables": edge_tables},
    }
