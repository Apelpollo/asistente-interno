"""Integración con Slack por webhooks.

Saliente (nosotros -> Slack):
  - Al crear una solicitud de acción, se publica un mensaje con botones Aprobar / Rechazar
    en un Incoming Webhook. Reintentos con backoff ante 429 / 5xx / errores de red,
    respetando el header Retry-After. Si Slack sigue fallando, la solicitud no se pierde:
    queda en GET /v1/acciones.

Entrantes (Slack -> nosotros):
  - POST /slack/interacciones: clic en Aprobar / Rechazar.
  - POST /slack/comandos: slash command `/asistente <pregunta>`.
  Ambos verifican la firma HMAC-SHA256 de Slack (X-Slack-Signature) con el signing secret y rechazan
  timestamps de más de 5 minutos (evita replay). Slack exige respuesta en menos de 3 s: se responde
  de inmediato y el trabajo lento (agente, LLM) corre en segundo plano, contestando al `response_url`.
"""
import hashlib
import hmac
import logging
import time

import httpx

from app.config import settings

log = logging.getLogger(__name__)

MAX_ANTIGUEDAD_S = 60 * 5
REINTENTOS = 3


# ---------- Verificación de firma (webhooks entrantes) ----------

def firma_valida(cuerpo: bytes, timestamp: str | None, firma: str | None,
                 secreto: str | None = None, ahora: float | None = None) -> bool:
    """https://api.slack.com/authentication/verifying-requests-from-slack"""
    secreto = secreto if secreto is not None else settings.slack_signing_secret
    if not (secreto and timestamp and firma):
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs((ahora or time.time()) - ts) > MAX_ANTIGUEDAD_S:
        return False  # petición vieja: posible replay
    base = b"v0:" + timestamp.encode() + b":" + cuerpo
    esperada = "v0=" + hmac.new(secreto.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperada, firma)


def es_aprobador(user_id: str) -> bool:
    """Si SLACK_APROBADORES está vacío, cualquiera del canal puede aprobar (modo demo)."""
    permitidos = {u.strip() for u in settings.slack_aprobadores.split(",") if u.strip()}
    return not permitidos or user_id in permitidos


# ---------- Envío con reintentos (webhook saliente y response_url) ----------

def publicar(url: str, payload: dict, cliente: httpx.Client | None = None,
             dormir=time.sleep) -> bool:
    """POST JSON a Slack con reintentos. Devuelve True si Slack lo aceptó."""
    if not url:
        return False
    cliente = cliente or httpx.Client(timeout=5)
    for intento in range(1, REINTENTOS + 1):
        try:
            r = cliente.post(url, json=payload)
            if r.status_code < 300:
                return True
            if r.status_code != 429 and r.status_code < 500:
                # 4xx (URL inválida, payload mal formado): reintentar no lo arregla
                log.error("Slack rechazó el mensaje (%s): %s", r.status_code, r.text[:200])
                return False
            espera = float(r.headers.get("Retry-After", 2 ** (intento - 1)))
            log.warning("Slack respondió %s, reintento %s/%s en %ss", r.status_code, intento, REINTENTOS, espera)
        except httpx.HTTPError as e:
            espera = 2 ** (intento - 1)
            log.warning("Error de red con Slack (%s), reintento %s/%s en %ss", e, intento, REINTENTOS, espera)
        if intento < REINTENTOS:
            dormir(min(espera, 30))
    log.error("Slack no aceptó el mensaje después de %s intentos", REINTENTOS)
    return False


# ---------- Mensajes ----------

def bloques_accion(accion: dict) -> list[dict]:
    texto = (f"*Solicitud #{accion['id']}* · orden *{accion['orden_id']}*: "
             f"`{accion['estado_anterior']}` → `{accion['estado_nuevo']}`\n"
             f">{accion['motivo']}\n_origen: {accion.get('origen', 'agente')}_")
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": texto}},
        {"type": "actions", "block_id": f"accion_{accion['id']}", "elements": [
            {"type": "button", "action_id": "aprobar", "style": "primary", "value": str(accion["id"]),
             "text": {"type": "plain_text", "text": "Aprobar"},
             "confirm": {"title": {"type": "plain_text", "text": "¿Aprobar el cambio?"},
                         "text": {"type": "mrkdwn", "text": f"La orden {accion['orden_id']} pasará a "
                                                           f"`{accion['estado_nuevo']}`."},
                         "confirm": {"type": "plain_text", "text": "Aprobar"},
                         "deny": {"type": "plain_text", "text": "Cancelar"}}},
            {"type": "button", "action_id": "rechazar", "style": "danger", "value": str(accion["id"]),
             "text": {"type": "plain_text", "text": "Rechazar"}},
        ]},
    ]


def bloques_resuelta(accion: dict) -> list[dict]:
    iconos = {"aprobada": "✅", "rechazada": "❌", "fallida": "⚠️"}
    texto = (f"{iconos.get(accion['estado'], '')} *Solicitud #{accion['id']} {accion['estado']}* "
             f"por {accion.get('resuelta_por') or '?'} · orden {accion['orden_id']}: "
             f"`{accion['estado_anterior']}` → `{accion['estado_nuevo']}`")
    if accion.get("comentario"):
        texto += f"\n_{accion['comentario']}_"
    return [{"type": "section", "text": {"type": "mrkdwn", "text": texto}}]


def notificar_accion(accion: dict) -> bool:
    return publicar(settings.slack_webhook_url, {
        "text": f"Solicitud #{accion['id']} pendiente de aprobación",  # texto de la notificación
        "blocks": bloques_accion(accion),
    })
