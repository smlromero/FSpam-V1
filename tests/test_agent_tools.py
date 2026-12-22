"""Tests for AI agent typed tools and multi-turn function calling against SQLite."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.ai.agent import PicksAgent
from src.core.config import Settings
from src.core.schemas import BetSelection, ExtractedTicket, IncomingBundle, MessageCategory
from src.db.repository import PicksRepository


async def _seed_multi_channel_db(repository: PicksRepository) -> dict[str, int]:
    today = datetime(2026, 12, 22, 15, 0, 0, tzinfo=UTC)

    # Channel 1: Real Madrid vs Barcelona + VIP spam
    s1 = await repository.save_classified_bundle(
        IncomingBundle(
            chat_id=-1001,
            channel_title="Canal Alpha",
            message_ids=[1],
            text="Real Madrid vs Barcelona — Ambos anotan @1.80",
            timestamp=today,
        ),
        ExtractedTicket(
            categoria=MessageCategory.PICK_ACTIVO,
            confianza=0.95,
            cuota_total=1.80,
            stake="2%",
            resumen_corto="Clásico BTTS",
            razon_clasificacion="Pick activo.",
            selecciones=[
                BetSelection(
                    deporte="Fútbol",
                    liga="LaLiga",
                    partido="Real Madrid vs Barcelona",
                    mercado="Ambos anotan",
                    cuota_seleccion=1.80,
                )
            ],
        ),
    )
    await repository.save_classified_bundle(
        IncomingBundle(
            chat_id=-1001,
            channel_title="Canal Alpha",
            message_ids=[2],
            text="VIP promo",
            timestamp=today,
        ),
        ExtractedTicket(
            categoria=MessageCategory.SPAM_PROMO,
            confianza=0.99,
            resumen_corto="Spam VIP",
            razon_clasificacion="Promo.",
        ),
    )

    # Channel 2: Same match reversed with FC prefix + unique NBA pick + past result
    s2 = await repository.save_classified_bundle(
        IncomingBundle(
            chat_id=-1002,
            channel_title="Canal Beta",
            message_ids=[10],
            text="FC Barcelona - Real Madrid Over 2.5 @1.95",
            timestamp=today,
        ),
        ExtractedTicket(
            categoria=MessageCategory.PICK_ACTIVO,
            confianza=0.93,
            cuota_total=1.95,
            stake="1.5%",
            resumen_corto="Clásico Over 2.5",
            razon_clasificacion="Pick activo.",
            selecciones=[
                BetSelection(
                    deporte="Fútbol",
                    liga="LaLiga",
                    partido="FC Barcelona - Real Madrid",
                    mercado="Más de 2.5 goles",
                    cuota_seleccion=1.95,
                )
            ],
        ),
    )
    s3 = await repository.save_classified_bundle(
        IncomingBundle(
            chat_id=-1002,
            channel_title="Canal Beta",
            message_ids=[11],
            text="Lakers vs Celtics @2.20",
            timestamp=today,
        ),
        ExtractedTicket(
            categoria=MessageCategory.PICK_ACTIVO,
            confianza=0.90,
            cuota_total=2.20,
            stake="1%",
            resumen_corto="NBA Lakers ML",
            razon_clasificacion="Pick activo.",
            selecciones=[
                BetSelection(
                    deporte="Baloncesto",
                    liga="NBA",
                    partido="Lakers vs Celtics",
                    mercado="Lakers gana",
                    cuota_seleccion=2.20,
                )
            ],
        ),
    )
    # Duplicate single-channel mention of Lakers vs Celtics must NOT count as cross-channel overlap
    await repository.save_classified_bundle(
        IncomingBundle(
            chat_id=-1002,
            channel_title="Canal Beta",
            message_ids=[12],
            text="Lakers vs Celtics handicap",
            timestamp=today,
        ),
        ExtractedTicket(
            categoria=MessageCategory.PICK_ACTIVO,
            confianza=0.89,
            cuota_total=1.90,
            resumen_corto="NBA Lakers -3.5",
            razon_clasificacion="Pick activo.",
            selecciones=[
                BetSelection(
                    deporte="Baloncesto",
                    liga="NBA",
                    partido="Lakers vs Celtics",
                    mercado="Lakers -3.5",
                    cuota_seleccion=1.90,
                )
            ],
        ),
    )
    await repository.save_classified_bundle(
        IncomingBundle(
            chat_id=-1002,
            channel_title="Canal Beta",
            message_ids=[13],
            text="GREEN ayer",
            timestamp=today,
        ),
        ExtractedTicket(
            categoria=MessageCategory.RESULTADO_SEGUIMIENTO,
            confianza=0.97,
            resumen_corto="Verde pasado",
            razon_clasificacion="Resultado pasado.",
        ),
    )
    assert s1.ticket_id and s2.ticket_id and s3.ticket_id
    return {
        "alpha_clasico": s1.ticket_id,
        "beta_clasico": s2.ticket_id,
        "beta_nba": s3.ticket_id,
    }


async def test_buscar_coincidencias_entre_canales(
    dummy_settings: Settings,
    repository: PicksRepository,
) -> None:
    """Detects overlapping match across distinct channels ignoring prefixes/order."""
    await _seed_multi_channel_db(repository)
    agent = PicksAgent(dummy_settings, repository, client=SimpleNamespace())

    result = await agent.buscar_coincidencias_entre_canales(fecha="2026-12-22", min_canales=2)
    assert result["ok"] is True
    assert result["count"] == 1
    overlap = result["overlaps"][0]
    assert overlap["channel_count"] == 2
    assert set(overlap["channels"]) == {"Canal Alpha", "Canal Beta"}
    assert len(overlap["tickets"]) == 2


async def test_actualizar_estado_ticket_and_validation(
    dummy_settings: Settings,
    repository: PicksRepository,
) -> None:
    """Updates ticket status and stake amount persistently and rejects invalid states."""
    ids = await _seed_multi_channel_db(repository)
    agent = PicksAgent(dummy_settings, repository, client=SimpleNamespace())

    updated = await agent.actualizar_estado_ticket(
        ticket_id=ids["alpha_clasico"],
        nuevo_estado="APOSTADO",
        monto_apostado=150.5,
    )
    assert updated["ok"] is True
    assert updated["ticket"]["status"] == "APOSTADO"
    assert updated["ticket"]["monto_apostado"] == 150.5

    stored = await repository.get_ticket_by_id(ids["alpha_clasico"])
    assert stored is not None
    assert stored.status.value == "APOSTADO"
    assert stored.monto_apostado == 150.5

    bad = await agent.actualizar_estado_ticket(
        ticket_id=ids["alpha_clasico"],
        nuevo_estado="ESTADO_INVALIDO",
    )
    assert bad["ok"] is False


async def test_listar_picks_and_spam_stats(
    dummy_settings: Settings,
    repository: PicksRepository,
) -> None:
    """Filters active picks and computes spam ratio stats per channel."""
    await _seed_multi_channel_db(repository)
    agent = PicksAgent(dummy_settings, repository, client=SimpleNamespace())

    nba = await agent.listar_picks_activos(
        fecha="2026-12-22",
        deporte="Baloncesto",
        cuota_minima=2.0,
        canal="Beta",
    )
    assert nba["ok"] is True
    assert nba["count"] == 1
    assert nba["tickets"][0]["cuota_total"] == 2.20

    stats = await agent.estadisticas_spam_canales()
    assert stats["ok"] is True
    by_title = {item["title"]: item for item in stats["channels"]}
    assert by_title["Canal Alpha"]["total_messages"] == 2
    assert by_title["Canal Alpha"]["picks_count"] == 1
    assert by_title["Canal Alpha"]["spam_count"] == 1
    assert by_title["Canal Alpha"]["spam_ratio"] == 0.5
    assert by_title["Canal Beta"]["total_messages"] == 4
    assert by_title["Canal Beta"]["picks_count"] == 3
    assert by_title["Canal Beta"]["results_count"] == 1
    assert by_title["Canal Beta"]["spam_count"] == 0


async def test_agent_blocks_unknown_tools_and_runs_function_calling_loop(
    dummy_settings: Settings,
    repository: PicksRepository,
) -> None:
    """Unsafe tool names are rejected; valid tool call loop runs against SQLite."""
    await _seed_multi_channel_db(repository)

    blocked = await PicksAgent(
        dummy_settings,
        repository,
        client=SimpleNamespace(),
    ).toolkit.execute("run_sql", {"query": "DROP TABLE tickets;"})
    assert blocked["ok"] is False
    assert "no permitida" in blocked["error"].lower()

    first_response = SimpleNamespace(
        function_calls=[
            SimpleNamespace(
                name="buscar_coincidencias_entre_canales",
                args={"fecha": "2026-12-22", "min_canales": 2},
            )
        ],
        candidates=[SimpleNamespace(content=None)],
        text="",
    )
    second_response = SimpleNamespace(
        function_calls=[],
        candidates=[],
        text="Encontré 1 coincidencia entre Canal Alpha y Canal Beta: Real Madrid vs Barcelona.",
    )
    generate_content = AsyncMock(side_effect=[first_response, second_response])
    mock_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    )

    agent = PicksAgent(dummy_settings, repository, client=mock_client)
    answer = await agent.chat("¿Qué partidos coinciden hoy entre canales?")
    assert "Real Madrid vs Barcelona" in answer
    assert generate_content.await_count == 2
