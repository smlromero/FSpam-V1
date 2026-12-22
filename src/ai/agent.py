"""Conversational Gemini assistant backed by strictly whitelisted read/write tools."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from google import genai
from google.genai import types

from src.ai.prompts import build_agent_system_prompt
from src.core.config import Settings
from src.core.schemas import TicketStatus

if TYPE_CHECKING:
    from src.db.repository import PicksRepository

logger = logging.getLogger(__name__)

_TICKET_STATUS_VALUES = [status.value for status in TicketStatus]
_LIST_STATUS_VALUES = [*_TICKET_STATUS_VALUES, "TODOS"]
_DEFAULT_EMPTY_REPLY = (
    "No pude generar una respuesta en este momento. Intenta reformular tu consulta."
)
_MAX_TURNS_REPLY = (
    "Se alcanzó el límite de consultas internas para responder esta solicitud. "
    "Intenta hacer una pregunta más específica."
)


def _normalize_optional_str(value: str | None) -> str | None:
    """Strip whitespace and collapse blank strings to `None`."""
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class PicksToolkit:
    """Parameterized, SQL-free tool layer exposing `PicksRepository` to Gemini."""

    def __init__(
        self,
        repository: PicksRepository | Any,
        *,
        timezone_name: str = "America/Lima",
    ) -> None:
        self.repository = repository
        self.timezone_name = timezone_name
        self._handlers: dict[str, Callable[..., Awaitable[dict[str, Any]]]] = {
            "listar_picks_activos": self.listar_picks_activos,
            "buscar_coincidencias_entre_canales": self.buscar_coincidencias_entre_canales,
            "actualizar_estado_ticket": self.actualizar_estado_ticket,
            "estadisticas_spam_canales": self.estadisticas_spam_canales,
            "detalle_ticket": self.detalle_ticket,
        }

    async def listar_picks_activos(
        self,
        *,
        fecha: str | None = None,
        deporte: str | None = None,
        cuota_minima: float | None = None,
        canal: str | None = None,
        estado: str | None = "PENDIENTE",
        limite: int = 20,
    ) -> dict[str, Any]:
        """List stored betting tickets matching optional filters."""
        clamped_limit = max(1, min(int(limite), 100))

        cleaned_estado = _normalize_optional_str(estado)
        if cleaned_estado is None or cleaned_estado.upper() == "TODOS":
            status_filter: TicketStatus | None = None
        else:
            try:
                status_filter = TicketStatus(cleaned_estado.upper())
            except ValueError:
                allowed = ", ".join(_LIST_STATUS_VALUES)
                return {
                    "ok": False,
                    "error": f"Estado inválido: {estado!r}. Valores permitidos: {allowed}.",
                }

        cleaned_fecha = _normalize_optional_str(fecha)
        date_from = cleaned_fecha
        date_to = cleaned_fecha if (cleaned_fecha and len(cleaned_fecha) == 10) else None

        tickets = await self.repository.query_tickets(
            date_from=date_from,
            date_to=date_to,
            deporte=_normalize_optional_str(deporte),
            min_cuota=float(cuota_minima) if cuota_minima is not None else None,
            channel_name=_normalize_optional_str(canal),
            status=status_filter,
            limit=clamped_limit,
        )
        return {
            "ok": True,
            "count": len(tickets),
            "tickets": [ticket.model_dump(mode="json") for ticket in tickets],
        }

    async def buscar_coincidencias_entre_canales(
        self,
        *,
        fecha: str | None = None,
        min_canales: int = 2,
    ) -> dict[str, Any]:
        """Find fixtures appearing across multiple monitored channels."""
        clamped_min = max(2, int(min_canales))
        overlaps = await self.repository.find_match_overlaps(
            date_from=_normalize_optional_str(fecha),
            min_channels=clamped_min,
        )
        return {
            "ok": True,
            "count": len(overlaps),
            "overlaps": [overlap.model_dump(mode="json") for overlap in overlaps],
        }

    async def actualizar_estado_ticket(
        self,
        *,
        ticket_id: int,
        nuevo_estado: str,
        monto_apostado: float | None = None,
    ) -> dict[str, Any]:
        """Validate status and update a ticket's lifecycle state and optional stake."""
        if not isinstance(nuevo_estado, str):
            allowed = ", ".join(_TICKET_STATUS_VALUES)
            return {
                "ok": False,
                "error": f"Estado inválido: {nuevo_estado!r}. Valores permitidos: {allowed}.",
            }
        try:
            parsed_status = TicketStatus(nuevo_estado.strip().upper())
        except ValueError:
            allowed = ", ".join(_TICKET_STATUS_VALUES)
            return {
                "ok": False,
                "error": f"Estado inválido: {nuevo_estado!r}. Valores permitidos: {allowed}.",
            }

        try:
            updated = await self.repository.update_ticket_status(
                ticket_id=int(ticket_id),
                status=parsed_status,
                monto_apostado=(
                    float(monto_apostado) if monto_apostado is not None else None
                ),
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        if updated is None:
            return {
                "ok": False,
                "error": f"No se encontró el ticket con id={ticket_id}.",
            }
        return {"ok": True, "ticket": updated.model_dump(mode="json")}

    async def estadisticas_spam_canales(
        self,
        *,
        dias: int | None = None,
    ) -> dict[str, Any]:
        """Return signal-vs-spam metrics per monitored channel."""
        parsed_days: int | None = None
        if dias is not None:
            parsed_days = int(dias)
            if parsed_days < 0:
                return {"ok": False, "error": "El parámetro 'dias' debe ser >= 0."}

        stats = await self.repository.get_channel_spam_stats(days=parsed_days)
        return {
            "ok": True,
            "count": len(stats),
            "channels": [item.model_dump(mode="json") for item in stats],
        }

    async def detalle_ticket(self, *, ticket_id: int) -> dict[str, Any]:
        """Fetch full ticket details and all selections for a given `ticket_id`."""
        ticket = await self.repository.get_ticket_by_id(int(ticket_id))
        if ticket is None:
            return {
                "ok": False,
                "error": f"No se encontró el ticket con id={ticket_id}.",
            }
        return {"ok": True, "ticket": ticket.model_dump(mode="json")}

    def get_gemini_tool(self) -> types.Tool:
        """Build the Gemini `types.Tool` declaration for all whitelisted toolkit tools."""
        return types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name="listar_picks_activos",
                    description=(
                        "Lista picks deportivos guardados filtrando por fecha, deporte, "
                        "cuota mínima, canal, estado y límite de resultados."
                    ),
                    parameters_json_schema={
                        "type": "object",
                        "properties": {
                            "fecha": {
                                "type": "string",
                                "description": (
                                    "Fecha de publicación en formato YYYY-MM-DD "
                                    "(opcional)."
                                ),
                            },
                            "deporte": {
                                "type": "string",
                                "description": (
                                    "Filtro parcial por deporte (ej. Fútbol, Tenis)."
                                ),
                            },
                            "cuota_minima": {
                                "type": "number",
                                "description": "Cuota total mínima deseada.",
                            },
                            "canal": {
                                "type": "string",
                                "description": "Filtro parcial por nombre del canal.",
                            },
                            "estado": {
                                "type": "string",
                                "enum": _LIST_STATUS_VALUES,
                                "description": (
                                    "Estado del ticket. Usa TODOS para incluir "
                                    "cualquier estado. Por defecto PENDIENTE."
                                ),
                            },
                            "limite": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100,
                                "description": "Máximo de tickets a devolver (1-100).",
                            },
                        },
                    },
                ),
                types.FunctionDeclaration(
                    name="buscar_coincidencias_entre_canales",
                    description=(
                        "Encuentra partidos que aparecen recomendados en dos o más "
                        "canales distintos."
                    ),
                    parameters_json_schema={
                        "type": "object",
                        "properties": {
                            "fecha": {
                                "type": "string",
                                "description": (
                                    "Fecha inicial YYYY-MM-DD para filtrar tickets "
                                    "(opcional)."
                                ),
                            },
                            "min_canales": {
                                "type": "integer",
                                "minimum": 2,
                                "description": (
                                    "Número mínimo de canales coincidentes (>= 2)."
                                ),
                            },
                        },
                    },
                ),
                types.FunctionDeclaration(
                    name="actualizar_estado_ticket",
                    description=(
                        "Actualiza el estado de un ticket existente y opcionalmente "
                        "el monto apostado."
                    ),
                    parameters_json_schema={
                        "type": "object",
                        "properties": {
                            "ticket_id": {
                                "type": "integer",
                                "description": "ID numérico del ticket a actualizar.",
                            },
                            "nuevo_estado": {
                                "type": "string",
                                "enum": _TICKET_STATUS_VALUES,
                                "description": "Nuevo estado del ticket.",
                            },
                            "monto_apostado": {
                                "type": "number",
                                "minimum": 0,
                                "description": (
                                    "Monto apostado opcional (>= 0)."
                                ),
                            },
                        },
                        "required": ["ticket_id", "nuevo_estado"],
                    },
                ),
                types.FunctionDeclaration(
                    name="estadisticas_spam_canales",
                    description=(
                        "Devuelve estadísticas de mensajes totales, picks activos, "
                        "resultados y ratio de spam por canal."
                    ),
                    parameters_json_schema={
                        "type": "object",
                        "properties": {
                            "dias": {
                                "type": "integer",
                                "minimum": 0,
                                "description": (
                                    "Ventana opcional en días hacia atrás (opcional)."
                                ),
                            },
                        },
                    },
                ),
                types.FunctionDeclaration(
                    name="detalle_ticket",
                    description=(
                        "Obtiene la información completa y todas las selecciones "
                        "de un ticket específico por su ID."
                    ),
                    parameters_json_schema={
                        "type": "object",
                        "properties": {
                            "ticket_id": {
                                "type": "integer",
                                "description": "ID numérico del ticket a consultar.",
                            },
                        },
                        "required": ["ticket_id"],
                    },
                ),
            ]
        )

    async def execute(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a tool call strictly against the explicit whitelist."""
        handler = self._handlers.get(tool_name)
        if handler is None:
            return {"ok": False, "error": f"Herramienta no permitida: {tool_name}"}

        if args is not None and not isinstance(args, dict):
            return {
                "ok": False,
                "error": "Los argumentos de la herramienta deben ser un diccionario.",
            }

        try:
            return await handler(**(args or {}))
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}


class PicksAgent:
    """Private betting assistant using Gemini function calling without raw SQL."""

    def __init__(
        self,
        settings: Settings,
        repository: Any,
        client: Any | None = None,
        *,
        max_tool_turns: int = 6,
    ) -> None:
        if max_tool_turns < 1:
            raise ValueError("max_tool_turns must be >= 1")

        self.settings = settings
        self.repository = repository
        self._client = client
        self.max_tool_turns = max_tool_turns
        self.toolkit = PicksToolkit(repository, timezone_name=settings.timezone)

    @property
    def client(self) -> Any:
        """Lazily initialize the modern `google.genai.Client` when not injected."""
        if self._client is None:
            self._client = genai.Client(api_key=self.settings.gemini_api_key)
        return self._client

    async def listar_picks_activos(
        self,
        *,
        fecha: str | None = None,
        deporte: str | None = None,
        cuota_minima: float | None = None,
        canal: str | None = None,
        estado: str | None = "PENDIENTE",
        limite: int = 20,
    ) -> dict[str, Any]:
        """Delegate to `PicksToolkit.listar_picks_activos`."""
        return await self.toolkit.listar_picks_activos(
            fecha=fecha,
            deporte=deporte,
            cuota_minima=cuota_minima,
            canal=canal,
            estado=estado,
            limite=limite,
        )

    async def buscar_coincidencias_entre_canales(
        self,
        *,
        fecha: str | None = None,
        min_canales: int = 2,
    ) -> dict[str, Any]:
        """Delegate to `PicksToolkit.buscar_coincidencias_entre_canales`."""
        return await self.toolkit.buscar_coincidencias_entre_canales(
            fecha=fecha,
            min_canales=min_canales,
        )

    async def actualizar_estado_ticket(
        self,
        *,
        ticket_id: int,
        nuevo_estado: str,
        monto_apostado: float | None = None,
    ) -> dict[str, Any]:
        """Delegate to `PicksToolkit.actualizar_estado_ticket`."""
        return await self.toolkit.actualizar_estado_ticket(
            ticket_id=ticket_id,
            nuevo_estado=nuevo_estado,
            monto_apostado=monto_apostado,
        )

    async def estadisticas_spam_canales(
        self,
        *,
        dias: int | None = None,
    ) -> dict[str, Any]:
        """Delegate to `PicksToolkit.estadisticas_spam_canales`."""
        return await self.toolkit.estadisticas_spam_canales(dias=dias)

    async def detalle_ticket(self, *, ticket_id: int) -> dict[str, Any]:
        """Delegate to `PicksToolkit.detalle_ticket`."""
        return await self.toolkit.detalle_ticket(ticket_id=ticket_id)

    async def chat(
        self,
        user_message: str,
        history: list[Any] | None = None,
    ) -> str:
        """Run a multi-turn Gemini tool-calling conversation and return Spanish text."""
        contents: list[Any] = list(history) if history else []
        contents.append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=user_message)],
            )
        )

        config = types.GenerateContentConfig(
            system_instruction=build_agent_system_prompt(
                timezone_name=self.settings.timezone
            ),
            tools=[self.toolkit.get_gemini_tool()],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(
                disable=True
            ),
            temperature=0.2,
        )

        for _ in range(self.max_tool_turns):
            response = await self.client.aio.models.generate_content(
                model=self.settings.gemini_model,
                contents=contents,
                config=config,
            )

            function_calls = getattr(response, "function_calls", None) or []
            if not function_calls:
                text = (getattr(response, "text", None) or "").strip()
                return text or _DEFAULT_EMPTY_REPLY

            candidates = getattr(response, "candidates", None) or []
            if candidates and getattr(candidates[0], "content", None) is not None:
                contents.append(candidates[0].content)

            tool_parts: list[types.Part] = []
            for fc in function_calls:
                raw_args = getattr(fc, "args", None)
                args_dict = dict(raw_args) if raw_args else {}
                result = await self.toolkit.execute(fc.name, args_dict)
                logger.debug("Executed tool %s -> ok=%s", fc.name, result.get("ok"))

                fc_id = getattr(fc, "id", None)
                if fc_id is not None:
                    tool_parts.append(
                        types.Part.from_function_response(
                            name=fc.name,
                            response=result,
                            id=fc_id,
                        )
                    )
                else:
                    tool_parts.append(
                        types.Part.from_function_response(
                            name=fc.name,
                            response=result,
                        )
                    )

            contents.append(types.Content(role="tool", parts=tool_parts))

        return _MAX_TURNS_REPLY
