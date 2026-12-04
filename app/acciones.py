"""Acciones con aprobación humana (human-in-the-loop).

El agente puede PROPONER un cambio de estado de una orden de producción, pero nunca ejecutarlo.
Flujo:
  1. El LLM llama la herramienta con (orden_id, estado_nuevo, motivo).
  2. Se valida la salida del modelo: tipos y rangos (Pydantic) y que la transición sea válida
     para el estado ACTUAL de la orden (leído de la base, no de lo que diga el modelo).
  3. Se registra una solicitud "pendiente" (sin duplicados: índice único en la base).
  4. Se avisa a Slack con botones Aprobar / Rechazar (opcional, con reintentos).
  5. Una persona aprueba o rechaza. Al aprobar, el UPDATE solo procede si la orden sigue en el
     estado que tenía al proponerse; si alguien la cambió mientras tanto, la solicitud queda "fallida".

Seguridad en capas:
  - El LLM no tiene una herramienta de escritura: solo puede crear solicitudes.
  - La escritura usa `agente_acciones`, un usuario de MySQL que solo puede tocar estado/fecha_fin.
  - Reglas de transición en código: retenida -> terminada, por ejemplo, nunca se puede proponer.
"""
import logging
import re
import unicodedata
from typing import Literal

import pymysql
from pydantic import BaseModel, Field, ValidationError

from app import db

log = logging.getLogger(__name__)

EstadoOrden = Literal["planeada", "en_proceso", "terminada", "retenida"]

# Transiciones permitidas. "terminada" es final. Liberar una orden retenida (-> en_proceso)
# se puede proponer, pero según el PR-07 requiere investigación: por eso pasa por una persona.
TRANSICIONES: dict[str, set[str]] = {
    "planeada": {"en_proceso"},
    "en_proceso": {"retenida", "terminada"},
    "retenida": {"en_proceso"},
    "terminada": set(),
}


# Verbos que expresan una petición explícita de cambio ("retenla", "márcala en proceso", "libera la orden").
# Se comparan sin acentos y con límite de palabra: "retenida" o "terminada" (adjetivos) NO cuentan.
_PIDE_CAMBIO = re.compile(
    r"\b(reten(la|lo|las|los|er|erla|ga|gan|gamos|emos)?|libera(la|r|rla)?|liberen?|libere"
    r"|marca(la|r|rla)?|marquen?|cambia(la|r|rla)?|cambien?|pon(la|er|erla)?|ponga"
    r"|termina(la|r|rla)?|terminen?|inicia(la|r|rla)?|inicien?|arranca(la|r|rla)?|arrancamos|arranquen?"
    r"|pasala|pasarla|pasar a|hold|release|mark|change|set|put|start|finish)\b")


def pide_cambio(texto: str | None) -> bool:
    """True si el usuario pidió explícitamente cambiar algo.

    Capa determinística antes de la herramienta: las evals mostraron que qwen2.5:7b, ante
    "¿Qué hago con la orden retenida?", proponía liberarla sin que nadie lo pidiera. La regla del
    prompt no bastó; esta revisión no depende del modelo.
    """
    t = unicodedata.normalize("NFKD", (texto or "").lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return bool(_PIDE_CAMBIO.search(t))


class AccionInvalida(Exception):
    """La propuesta del modelo no pasa la validación: no se registra nada."""


class PropuestaCambio(BaseModel):
    orden_id: int = Field(..., gt=0)
    estado_nuevo: EstadoOrden
    motivo: str = Field(..., min_length=10, max_length=300)


def validar_propuesta(orden_id, estado_nuevo, motivo) -> PropuestaCambio:
    """Valida la salida del modelo antes de tocar la base."""
    try:
        return PropuestaCambio(orden_id=orden_id, estado_nuevo=estado_nuevo, motivo=str(motivo).strip())
    except ValidationError as e:
        campos = "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors())
        raise AccionInvalida(f"Propuesta inválida ({campos}).") from e


def validar_transicion(actual: str, nuevo: str) -> None:
    if actual == nuevo:
        raise AccionInvalida(f"La orden ya está en estado '{actual}'.")
    permitidos = TRANSICIONES.get(actual, set())
    if nuevo not in permitidos:
        opciones = ", ".join(sorted(permitidos)) or "ninguno (estado final)"
        raise AccionInvalida(f"No se permite pasar de '{actual}' a '{nuevo}'. Desde '{actual}' solo: {opciones}.")


def _estado_actual(orden_id: int) -> str:
    filas = db.run_query("SELECT estado FROM ordenes_produccion WHERE id = %s", (orden_id,))
    if not filas:
        raise AccionInvalida(f"No existe la orden {orden_id}.")
    return filas[0]["estado"]


def proponer(orden_id, estado_nuevo, motivo, origen: str = "agente", pregunta: str | None = None,
             notificar: bool = True) -> dict:
    """Registra una solicitud pendiente. Lanza AccionInvalida si no pasa las reglas."""
    p = validar_propuesta(orden_id, estado_nuevo, motivo)
    actual = _estado_actual(p.orden_id)
    validar_transicion(actual, p.estado_nuevo)

    with db.get_actions_connection() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                "INSERT INTO acciones_pendientes (orden_id, estado_anterior, estado_nuevo, motivo, origen, pregunta_origen)"
                " VALUES (%s, %s, %s, %s, %s, %s)",
                (p.orden_id, actual, p.estado_nuevo, p.motivo, origen, pregunta),
            )
            conn.commit()
            accion_id, nueva = cur.lastrowid, True
        except pymysql.err.IntegrityError:
            # Ya hay una solicitud pendiente igual (el modelo la propuso dos veces, doble clic, reintento...)
            conn.rollback()
            cur.execute("SELECT id FROM acciones_pendientes WHERE llave_pendiente = %s",
                        (f"{p.orden_id}:{p.estado_nuevo}",))
            accion_id, nueva = cur.fetchone()["id"], False

    accion = obtener(accion_id)
    if nueva and notificar:
        from app import slack  # import tardío: evita ciclo slack -> acciones

        slack.notificar_accion(accion)  # best effort: si Slack falla, la solicitud sigue en /v1/acciones
    return {**accion, "nueva": nueva}


def obtener(accion_id: int) -> dict:
    filas = db.run_query(
        "SELECT id, orden_id, estado_anterior, estado_nuevo, motivo, origen, estado, creada_en, resuelta_por,"
        " resuelta_en, comentario FROM acciones_pendientes WHERE id = %s", (accion_id,))
    if not filas:
        raise KeyError(accion_id)
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in filas[0].items()}


def listar(estado: str | None = "pendiente", limite: int = 50) -> list[dict]:
    sql = ("SELECT id, orden_id, estado_anterior, estado_nuevo, motivo, origen, estado, creada_en, resuelta_por"
           " FROM acciones_pendientes")
    params: tuple = ()
    if estado:
        sql += " WHERE estado = %s"
        params = (estado,)
    sql += " ORDER BY id DESC LIMIT %s"
    filas = db.run_query(sql, params + (limite,))
    return [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in f.items()} for f in filas]


def resolver(accion_id: int, aprobar: bool, por: str, comentario: str | None = None) -> dict:
    """Aprueba o rechaza. Idempotente: resolver dos veces la misma solicitud no hace nada la segunda vez."""
    with db.get_actions_connection() as conn, conn.cursor() as cur:
        # FOR UPDATE: si dos personas dan clic al mismo tiempo, la segunda espera y ve que ya se resolvió
        cur.execute("SELECT * FROM acciones_pendientes WHERE id = %s FOR UPDATE", (accion_id,))
        accion = cur.fetchone()
        if accion is None:
            conn.rollback()
            raise KeyError(accion_id)
        if accion["estado"] != "pendiente":
            conn.rollback()
            return {**obtener(accion_id), "ya_resuelta": True}

        estado_final, nota = "rechazada", comentario
        if aprobar:
            # Concurrencia optimista: solo cambia si la orden sigue como estaba al proponerse
            cur.execute(
                "UPDATE ordenes_produccion SET estado = %s,"
                " fecha_fin = IF(%s = 'terminada', CURDATE(), fecha_fin)"
                " WHERE id = %s AND estado = %s",
                (accion["estado_nuevo"], accion["estado_nuevo"], accion["orden_id"], accion["estado_anterior"]),
            )
            if cur.rowcount == 1:
                estado_final = "aprobada"
            else:
                estado_final = "fallida"
                nota = "La orden cambió de estado después de proponerse; no se aplicó. Vuelve a proponerla."

        cur.execute(
            "UPDATE acciones_pendientes SET estado = %s, resuelta_por = %s, resuelta_en = NOW(), comentario = %s"
            " WHERE id = %s",
            (estado_final, por[:80], (nota or "")[:300] or None, accion_id),
        )
        conn.commit()
    log.info("accion %s %s por %s", accion_id, estado_final, por)
    return {**obtener(accion_id), "ya_resuelta": False}
