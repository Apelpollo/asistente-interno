"""Webhooks de Slack: firma, reintentos y endpoints. Sin red: httpx.MockTransport y dobles."""
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import httpx
import pytest
from fastapi.testclient import TestClient

from app import slack

SECRETO = "secreto-de-prueba"


def firmar(cuerpo: bytes, ts: int | None = None, secreto: str = SECRETO) -> dict:
    ts = str(ts or int(time.time()))
    firma = "v0=" + hmac.new(secreto.encode(), f"v0:{ts}:".encode() + cuerpo, hashlib.sha256).hexdigest()
    return {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": firma,
            "Content-Type": "application/x-www-form-urlencoded"}


# ---------- Firma ----------

def test_firma_valida():
    cuerpo = b"text=hola"
    h = firmar(cuerpo)
    assert slack.firma_valida(cuerpo, h["X-Slack-Request-Timestamp"], h["X-Slack-Signature"], SECRETO)


def test_firma_con_cuerpo_alterado():
    h = firmar(b"text=hola")
    assert not slack.firma_valida(b"text=adios", h["X-Slack-Request-Timestamp"], h["X-Slack-Signature"], SECRETO)


def test_firma_vieja_se_rechaza():  # replay de hace 10 minutos
    viejo = int(time.time()) - 600
    h = firmar(b"text=hola", ts=viejo)
    assert not slack.firma_valida(b"text=hola", h["X-Slack-Request-Timestamp"], h["X-Slack-Signature"], SECRETO)


def test_sin_secreto_configurado_nada_pasa():
    h = firmar(b"x")
    assert not slack.firma_valida(b"x", h["X-Slack-Request-Timestamp"], h["X-Slack-Signature"], "")


# ---------- Reintentos ----------

def cliente_con(respuestas: list):
    llamadas = []

    def handler(request):
        llamadas.append(request)
        r = respuestas.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    return httpx.Client(transport=httpx.MockTransport(handler)), llamadas


def test_reintenta_5xx_y_429_respetando_retry_after():
    esperas = []
    cliente, llamadas = cliente_con([httpx.Response(500), httpx.Response(429, headers={"Retry-After": "7"}),
                                     httpx.Response(200)])
    assert slack.publicar("https://hooks.slack.test/x", {"text": "hola"}, cliente=cliente, dormir=esperas.append)
    assert len(llamadas) == 3
    assert esperas == [1, 7.0]  # backoff 2^0, luego lo que pidió Slack


def test_reintenta_errores_de_red():
    cliente, llamadas = cliente_con([httpx.ConnectError("sin red"), httpx.Response(200)])
    assert slack.publicar("https://hooks.slack.test/x", {}, cliente=cliente, dormir=lambda s: None)
    assert len(llamadas) == 2


def test_no_reintenta_4xx():
    cliente, llamadas = cliente_con([httpx.Response(404, text="no_service")])
    assert not slack.publicar("https://hooks.slack.test/x", {}, cliente=cliente, dormir=lambda s: None)
    assert len(llamadas) == 1


def test_se_rinde_despues_de_3_intentos():
    cliente, llamadas = cliente_con([httpx.Response(503)] * 3)
    assert not slack.publicar("https://hooks.slack.test/x", {}, cliente=cliente, dormir=lambda s: None)
    assert len(llamadas) == 3


def test_bloques_tienen_botones_con_el_id():
    bloques = slack.bloques_accion({"id": 12, "orden_id": 2, "estado_anterior": "en_proceso",
                                    "estado_nuevo": "retenida", "motivo": "defecto crítico"})
    botones = bloques[1]["elements"]
    assert [b["action_id"] for b in botones] == ["aprobar", "rechazar"]
    assert all(b["value"] == "12" for b in botones)


# ---------- Endpoints ----------

@pytest.fixture
def cliente_api(monkeypatch):
    from app import main

    monkeypatch.setattr(slack.settings, "slack_signing_secret", SECRETO)
    monkeypatch.setattr(slack.settings, "slack_aprobadores", "")
    enviados = []
    monkeypatch.setattr(slack, "publicar", lambda url, payload, **kw: enviados.append((url, payload)) or True)
    return TestClient(main.app), enviados, main


def test_comando_sin_firma_es_401(cliente_api):
    c, _, _ = cliente_api
    r = c.post("/slack/comandos", content=b"text=hola", headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 401


def test_comando_responde_rapido_y_contesta_despues(cliente_api, monkeypatch):
    c, enviados, main = cliente_api
    monkeypatch.setattr(main.agent, "run", lambda pregunta, **kw: {
        "respuesta": "La orden 4 está retenida.", "pasos": [{"herramienta": "consultar_base_datos"}]})
    cuerpo = urlencode({"text": "¿qué orden está retenida?", "user_name": "paul",
                        "response_url": "https://hooks.slack.test/resp"}).encode()
    r = c.post("/slack/comandos", content=cuerpo, headers=firmar(cuerpo))
    assert r.status_code == 200 and r.json()["response_type"] == "ephemeral"
    # TestClient corre las background tasks al terminar la petición
    assert enviados[0][0] == "https://hooks.slack.test/resp"
    assert "retenida" in enviados[0][1]["text"] and enviados[0][1]["response_type"] == "in_channel"


def test_comando_reintento_de_slack_no_duplica(cliente_api, monkeypatch):
    c, enviados, main = cliente_api
    monkeypatch.setattr(main.agent, "run", lambda *a, **k: pytest.fail("no debió correr el agente"))
    cuerpo = urlencode({"text": "hola de nuevo", "response_url": "https://x"}).encode()
    r = c.post("/slack/comandos", content=cuerpo, headers={**firmar(cuerpo), "X-Slack-Retry-Num": "1"})
    assert r.status_code == 200 and enviados == []


def test_boton_aprobar_resuelve_y_actualiza_mensaje(cliente_api, monkeypatch):
    c, enviados, main = cliente_api
    llamadas = []

    def resolver(accion_id, aprobar, por, comentario=None):
        llamadas.append((accion_id, aprobar, por))
        return {"id": accion_id, "orden_id": 2, "estado_anterior": "en_proceso", "estado_nuevo": "retenida",
                "estado": "aprobada", "resuelta_por": por, "comentario": None}

    monkeypatch.setattr(main.acciones, "resolver", resolver)
    payload = {"type": "block_actions", "user": {"id": "U1", "username": "supervisor"},
               "response_url": "https://hooks.slack.test/resp",
               "actions": [{"action_id": "aprobar", "value": "12"}]}
    cuerpo = urlencode({"payload": json.dumps(payload)}).encode()
    r = c.post("/slack/interacciones", content=cuerpo, headers=firmar(cuerpo))
    assert r.status_code == 200
    assert llamadas == [(12, True, "slack:supervisor")]
    assert enviados[0][1]["replace_original"] is True


def test_boton_de_usuario_no_autorizado(cliente_api, monkeypatch):
    c, enviados, main = cliente_api
    monkeypatch.setattr(slack.settings, "slack_aprobadores", "U_JEFE")
    monkeypatch.setattr(main.acciones, "resolver", lambda *a, **k: pytest.fail("no debió aprobar"))
    payload = {"user": {"id": "U_OTRO"}, "response_url": "https://x",
               "actions": [{"action_id": "aprobar", "value": "12"}]}
    cuerpo = urlencode({"payload": json.dumps(payload)}).encode()
    assert c.post("/slack/interacciones", content=cuerpo, headers=firmar(cuerpo)).status_code == 200
    assert "permiso" in enviados[0][1]["text"]
