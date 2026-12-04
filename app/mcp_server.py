"""Servidor MCP del asistente interno.

Expone las capacidades del asistente como herramientas MCP para que cualquier cliente MCP
(Claude Desktop, Claude Code, Cursor...) las use directamente, sin pasar por la API HTTP.

Herramientas:
  - buscar_documentos              (solo lectura)  RAG sobre manuales y procedimientos
  - consultar_base_datos           (solo lectura)  text-to-SQL validado sobre MySQL
  - preguntar_agente               (solo lectura*) el agente completo con tool calling
  - listar_acciones_pendientes     (solo lectura)  solicitudes esperando aprobación
  - proponer_cambio_estado_orden   crea una solicitud PENDIENTE; no cambia la orden

A propósito NO hay herramienta para aprobar: la aprobación es humana (API o botones de Slack).
Así, ni un cliente MCP con un modelo distinto puede saltarse el human-in-the-loop.
(*) el agente puede crear solicitudes pendientes, igual que la herramienta de abajo.

Transporte stdio. Uso (con docker compose levantado):
    docker compose exec -T api python -m app.mcp_server
stdout es del protocolo MCP: los logs van a stderr.
"""
import logging
import sys

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from app import acciones, agent, rag, sql_agent

logging.basicConfig(stream=sys.stderr, level=logging.INFO)

LECTURA = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)

mcp = MCPServer(
    name="asistente-interno",
    instructions=("Asistente interno de una planta de equipo electro-médico: documentos de calidad, "
                  "datos en vivo de producción y solicitudes de cambio con aprobación humana. "
                  "Los documentos y la base están en español."),
)


@mcp.tool(annotations=LECTURA)
def buscar_documentos(consulta: str, k: int = 4) -> list[dict]:
    """Búsqueda semántica en manuales, procedimientos y políticas internas (calidad, retención, garantías).
    Devuelve fragmentos con su documento y sección."""
    k = max(1, min(k, 8))
    return [{"documento": d.metadata["documento"], "seccion": d.metadata["seccion"], "fragmento": d.page_content}
            for d in rag.retrieve(consulta, k=k)]


@mcp.tool(annotations=LECTURA)
def consultar_base_datos(pregunta: str) -> dict:
    """Pregunta en lenguaje natural sobre los datos de la planta (productos, stock, pedidos, clientes,
    órdenes de producción, inspecciones). Se genera SQL de solo lectura, se valida y se ejecuta.
    Devuelve el SQL ejecutado y hasta 50 filas."""
    r = sql_agent.generate_and_run(pregunta)
    return {"ok": r["ok"], "sql": r["sql"], "motivo": r.get("motivo"), "total_filas": len(r["filas"]),
            "filas": r["filas"][:50]}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
def preguntar_agente(pregunta: str) -> dict:
    """Pregunta al agente completo: decide solo qué consultar (documentos y/o base) y encadena pasos.
    Útil para preguntas que combinan datos y reglas. Devuelve la respuesta y los pasos que siguió."""
    r = agent.run(pregunta, origen="mcp")
    return {"respuesta": r["respuesta"],
            "pasos": [{"herramienta": p["herramienta"], "argumentos": p["argumentos"]} for p in r["pasos"]]}


@mcp.tool(annotations=LECTURA)
def listar_acciones_pendientes() -> list[dict]:
    """Solicitudes de cambio de estado que esperan aprobación humana."""
    return acciones.listar("pendiente")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                                      open_world_hint=False))
def proponer_cambio_estado_orden(orden_id: int, estado_nuevo: str, motivo: str) -> dict:
    """Propone cambiar el estado de una orden de producción (planeada, en_proceso, terminada, retenida).
    NO aplica el cambio: crea una solicitud pendiente que una persona aprueba o rechaza.
    Si ya existe una igual pendiente, devuelve esa (idempotente)."""
    try:
        return {"ok": True, **acciones.proponer(orden_id, estado_nuevo, motivo, origen="mcp")}
    except acciones.AccionInvalida as e:
        return {"ok": False, "motivo": str(e)}


if __name__ == "__main__":
    mcp.run("stdio")
