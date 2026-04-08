"""
kiln_knowledge_graph/graph_model.py -- Async Neo4j manager for the kiln FMEA
knowledge graph.

Node labels: Equipment, SubPart, SensorTag, FailureMode
Relationship types: HAS_SUBPART, HAS_SENSOR, BELONGS_TO, MONITORED_BY, AFFECTS
"""
from __future__ import annotations

import json
import logging
from typing import Any

from neo4j import AsyncGraphDatabase, AsyncDriver

from config import settings

logger = logging.getLogger(__name__)


class KilnNeo4jManager:
    """
    Async wrapper around the Neo4j driver for the kiln FMEA graph.

    Usage::

        async with KilnNeo4jManager() as neo4j:
            await neo4j.setup_schema()
            await neo4j.upsert_equipment("Kiln")
    """

    def __init__(self) -> None:
        self._driver: AsyncDriver | None = None

    # ── Lifecycle ────────────────────────────────────────────────────────────

    async def connect(self) -> None:
        self._driver = AsyncGraphDatabase.driver(
            settings.kiln_neo4j_uri,
            auth=(settings.kiln_neo4j_user, settings.kiln_neo4j_password),
        )
        await self._driver.verify_connectivity()
        logger.info("Connected to Kiln Neo4j at %s", settings.kiln_neo4j_uri)

    async def close(self) -> None:
        if self._driver:
            await self._driver.close()
            self._driver = None

    async def __aenter__(self) -> "KilnNeo4jManager":
        await self.connect()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    # ── Schema Setup ─────────────────────────────────────────────────────────

    async def setup_schema(self) -> None:
        """Idempotently create constraints and indexes."""
        async with self._driver.session() as s:
            for cql in [
                "CREATE CONSTRAINT equipment_name_unique IF NOT EXISTS "
                "FOR (e:Equipment) REQUIRE e.name IS UNIQUE",
                "CREATE CONSTRAINT subpart_name_unique IF NOT EXISTS "
                "FOR (sp:SubPart) REQUIRE sp.name IS UNIQUE",
                "CREATE CONSTRAINT sensor_param_unique IF NOT EXISTS "
                "FOR (st:SensorTag) REQUIRE st.param IS UNIQUE",
                "CREATE CONSTRAINT failure_mode_id_unique IF NOT EXISTS "
                "FOR (fm:FailureMode) REQUIRE fm.rule_id IS UNIQUE",
            ]:
                await s.run(cql)

            for cql in [
                "CREATE INDEX equipment_name_idx IF NOT EXISTS "
                "FOR (e:Equipment) ON (e.name)",
                "CREATE INDEX sensor_param_idx IF NOT EXISTS "
                "FOR (st:SensorTag) ON (st.param)",
                "CREATE INDEX failure_mode_name_idx IF NOT EXISTS "
                "FOR (fm:FailureMode) ON (fm.name)",
            ]:
                await s.run(cql)

        logger.info("Kiln FMEA schema ready")

    # ── Node Upserts ─────────────────────────────────────────────────────────

    async def upsert_equipment(self, name: str) -> None:
        async with self._driver.session() as s:
            await s.run(
                "MERGE (e:Equipment {name: $name}) "
                "ON CREATE SET e.created_at = datetime()",
                name=name,
            )

    async def upsert_subpart(
        self, subpart_key: str, label: str, equipment_name: str
    ) -> None:
        """Create SubPart node and HAS_SUBPART edge from Equipment."""
        async with self._driver.session() as s:
            await s.run(
                "MERGE (sp:SubPart {name: $key}) "
                "ON CREATE SET sp.label = $label, sp.created_at = datetime() "
                "WITH sp "
                "MATCH (e:Equipment {name: $equip}) "
                "MERGE (e)-[:HAS_SUBPART]->(sp)",
                key=subpart_key,
                label=label,
                equip=equipment_name,
            )

    async def upsert_sensor_tag(self, param: str, units: str) -> None:
        async with self._driver.session() as s:
            await s.run(
                "MERGE (st:SensorTag {param: $param}) "
                "ON CREATE SET st.units = $units, st.created_at = datetime()",
                param=param,
                units=units,
            )

    async def upsert_failure_mode(self, props: dict[str, Any]) -> None:
        async with self._driver.session() as s:
            await s.run(
                "MERGE (fm:FailureMode {rule_id: $rule_id}) "
                "ON CREATE SET "
                "  fm.name = $name, "
                "  fm.logic = $logic, "
                "  fm.diagnostics = $diagnostics, "
                "  fm.recommendation = $recommendation, "
                "  fm.created_at = datetime()",
                rule_id=props["id"],
                name=props["name"],
                logic=props["logic"],
                diagnostics=props["diagnostics"],
                recommendation=props["recommendation"],
            )

    # ── Relationship Creation ────────────────────────────────────────────────

    async def link_sensor_to_equipment(
        self, param: str, equipment: str
    ) -> None:
        """Create BELONGS_TO (SensorTag -> Equipment)."""
        async with self._driver.session() as s:
            await s.run(
                "MATCH (st:SensorTag {param: $param}) "
                "MATCH (e:Equipment {name: $equip}) "
                "MERGE (st)-[:BELONGS_TO]->(e)",
                param=param,
                equip=equipment,
            )

    async def link_sensor_to_subpart(
        self, param: str, subpart_key: str
    ) -> None:
        """Create HAS_SENSOR (SubPart -> SensorTag)."""
        async with self._driver.session() as s:
            await s.run(
                "MATCH (sp:SubPart {name: $key}) "
                "MATCH (st:SensorTag {param: $param}) "
                "MERGE (sp)-[:HAS_SENSOR]->(st)",
                key=subpart_key,
                param=param,
            )

    async def link_sensor_to_equipment_direct(
        self, param: str, equipment: str
    ) -> None:
        """Create HAS_SENSOR (Equipment -> SensorTag) when no sub-part."""
        async with self._driver.session() as s:
            await s.run(
                "MATCH (e:Equipment {name: $equip}) "
                "MATCH (st:SensorTag {param: $param}) "
                "MERGE (e)-[:HAS_SENSOR]->(st)",
                equip=equipment,
                param=param,
            )

    async def link_failure_mode_to_sensor(
        self, fm_id: int, param: str, edge_props: dict[str, Any]
    ) -> None:
        """Create MONITORED_BY (FailureMode -> SensorTag) with check metadata."""
        async with self._driver.session() as s:
            await s.run(
                "MATCH (fm:FailureMode {rule_id: $fm_id}) "
                "MATCH (st:SensorTag {param: $param}) "
                "MERGE (fm)-[r:MONITORED_BY]->(st) "
                "ON CREATE SET "
                "  r.group_index = $group_index, "
                "  r.check_index = $check_index, "
                "  r.logic = $logic, "
                "  r.op = $op, "
                "  r.threshold = $threshold, "
                "  r.duration_s = $duration_s, "
                "  r.branch = $branch",
                fm_id=fm_id,
                param=param,
                group_index=edge_props.get("group_index", 0),
                check_index=edge_props.get("check_index", 0),
                logic=edge_props.get("logic", ""),
                op=edge_props.get("op", ""),
                threshold=json.dumps(edge_props.get("value", "")),
                duration_s=edge_props.get("duration_s", 0),
                branch=edge_props.get("branch", "main"),
            )

    async def link_failure_mode_to_equipment(
        self, fm_id: int, equipment: str
    ) -> None:
        """Create AFFECTS (FailureMode -> Equipment)."""
        async with self._driver.session() as s:
            await s.run(
                "MATCH (fm:FailureMode {rule_id: $fm_id}) "
                "MATCH (e:Equipment {name: $equip}) "
                "MERGE (fm)-[:AFFECTS]->(e)",
                fm_id=fm_id,
                equip=equipment,
            )

    # ── Status ───────────────────────────────────────────────────────────────

    async def get_status(self) -> dict[str, int]:
        """Return node and relationship counts."""
        async with self._driver.session() as s:
            result = await s.run(
                "MATCH (e:Equipment) WITH count(e) AS eq "
                "MATCH (sp:SubPart) WITH eq, count(sp) AS sp "
                "MATCH (st:SensorTag) WITH eq, sp, count(st) AS st "
                "MATCH (fm:FailureMode) "
                "RETURN eq, sp, st, count(fm) AS fm"
            )
            rec = await result.single()
            if rec:
                return {
                    "equipment": rec["eq"],
                    "subparts": rec["sp"],
                    "sensor_tags": rec["st"],
                    "failure_modes": rec["fm"],
                }
            return {"equipment": 0, "subparts": 0, "sensor_tags": 0, "failure_modes": 0}
