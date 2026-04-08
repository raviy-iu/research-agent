"""
kiln_knowledge_graph/graph_builder.py -- Orchestrate kiln FMEA knowledge graph
construction from kiln_rules.json into Neo4j.

Usage::

    uv run python -m kiln_knowledge_graph.graph_builder
    uv run python -m kiln_knowledge_graph.graph_builder --rules path/to/rules.json
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from kiln_knowledge_graph.graph_model import KilnNeo4jManager
from kiln_knowledge_graph.ingestion import load_rules

logger = logging.getLogger(__name__)
console = Console()


class KilnGraphBuilder:
    """Orchestrate kiln FMEA knowledge graph construction."""

    def __init__(self, neo4j: KilnNeo4jManager) -> None:
        self.neo4j = neo4j

    async def build(
        self, rules_path: Path | None = None
    ) -> dict[str, int]:
        """
        Full pipeline: load rules -> create nodes -> create edges.

        Returns counts of created entities.
        """
        parsed_rules = load_rules(rules_path)
        console.print(f"Loaded {len(parsed_rules)} rules", style="bold")

        # Collect unique entities across all rules
        all_equipment: set[str] = set()
        all_subparts: dict[str, tuple[str, str]] = {}  # key -> (label, equipment)
        all_sensors: dict[str, str] = {}  # param -> units
        sensor_equipment: dict[str, str] = {}  # param -> equipment
        sensor_subpart: dict[str, str | None] = {}  # param -> subpart_key

        for rule_data in parsed_rules:
            all_equipment.update(rule_data["affected_equipment"])
            for check in rule_data["checks"]:
                param = check["param"]
                equip = check["equipment"]
                sp_key = check.get("subpart_key")
                sp_label = check.get("subpart_label")

                all_sensors[param] = check.get("units", "")
                sensor_equipment[param] = equip
                sensor_subpart[param] = sp_key

                if sp_key and sp_label:
                    all_subparts[sp_key] = (sp_label, equip)

        # ── Step 1: Equipment nodes ──────────────────────────────────────
        console.print(f"Creating {len(all_equipment)} Equipment nodes...")
        for name in sorted(all_equipment):
            await self.neo4j.upsert_equipment(name)

        # ── Step 2: SubPart nodes + HAS_SUBPART edges ────────────────────
        console.print(f"Creating {len(all_subparts)} SubPart nodes...")
        for sp_key, (sp_label, equip) in sorted(all_subparts.items()):
            await self.neo4j.upsert_subpart(sp_key, sp_label, equip)

        # ── Step 3: SensorTag nodes + ownership edges ────────────────────
        console.print(f"Creating {len(all_sensors)} SensorTag nodes...")
        for param, units in sorted(all_sensors.items()):
            await self.neo4j.upsert_sensor_tag(param, units)
            equip = sensor_equipment[param]
            sp_key = sensor_subpart.get(param)

            # BELONGS_TO (SensorTag -> Equipment)
            await self.neo4j.link_sensor_to_equipment(param, equip)

            # HAS_SENSOR (SubPart -> SensorTag) or (Equipment -> SensorTag)
            if sp_key:
                await self.neo4j.link_sensor_to_subpart(param, sp_key)
            else:
                await self.neo4j.link_sensor_to_equipment_direct(param, equip)

        # ── Step 4: FailureMode nodes + MONITORED_BY + AFFECTS edges ─────
        console.print(f"Creating {len(parsed_rules)} FailureMode nodes...")
        for rule_data in parsed_rules:
            fm = rule_data["failure_mode"]
            await self.neo4j.upsert_failure_mode(fm)

            # AFFECTS edges
            for equip in rule_data["affected_equipment"]:
                await self.neo4j.link_failure_mode_to_equipment(fm["id"], equip)

            # MONITORED_BY edges
            for check in rule_data["checks"]:
                await self.neo4j.link_failure_mode_to_sensor(
                    fm["id"],
                    check["param"],
                    check,
                )

        # ── Summary ──────────────────────────────────────────────────────
        counts = {
            "equipment": len(all_equipment),
            "subparts": len(all_subparts),
            "sensor_tags": len(all_sensors),
            "failure_modes": len(parsed_rules),
        }

        table = Table(title="Kiln FMEA Knowledge Graph - Ingestion Summary")
        table.add_column("Entity", style="cyan")
        table.add_column("Count", style="green", justify="right")
        for entity, count in counts.items():
            table.add_row(entity.replace("_", " ").title(), str(count))
        console.print(table)

        return counts


# ── CLI Entry Point ──────────────────────────────────────────────────────────

async def _main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Build Kiln FMEA Knowledge Graph in Neo4j"
    )
    parser.add_argument(
        "--rules",
        type=Path,
        default=None,
        help="Path to kiln_rules.json (default: kiln_knowledge_graph/kiln_rules.json)",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s - %(message)s",
    )

    async with KilnNeo4jManager() as neo4j:
        await neo4j.setup_schema()
        builder = KilnGraphBuilder(neo4j)
        counts = await builder.build(rules_path=args.rules)

    console.print("[bold green]Done![/bold green] Graph built successfully.")

    # Print verification queries
    console.print("\n[bold]Verify in Neo4j Browser (http://localhost:7474):[/bold]")
    queries = [
        ("Node counts", "MATCH (n) RETURN labels(n)[0] AS label, count(n) AS count ORDER BY label"),
        ("Failure modes for Kiln", "MATCH (fm:FailureMode)-[:AFFECTS]->(e:Equipment {name: 'Kiln'}) RETURN fm.name, fm.diagnostics"),
        ("Equipment hierarchy", "MATCH (e:Equipment)-[:HAS_SUBPART]->(sp:SubPart)-[:HAS_SENSOR]->(st:SensorTag) RETURN e.name, sp.label, st.param LIMIT 20"),
        ("Sensors for a failure mode", "MATCH (fm:FailureMode {rule_id: 1})-[r:MONITORED_BY]->(st:SensorTag) RETURN fm.name, st.param, r.op, r.threshold"),
    ]
    for title, cql in queries:
        console.print(f"\n-- {title}")
        console.print(f"[dim]{cql}[/dim]")


if __name__ == "__main__":
    asyncio.run(_main())
