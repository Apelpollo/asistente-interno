"""El agente con la herramienta de acciones (LLM falso) y el servidor MCP."""
import asyncio

import pytest

from langchain_core.messages import AIMessage

from app import acciones, agent


class LLMFalso:
    """Devuelve mensajes predefinidos, en orden, como si fuera el modelo con bind_tools."""

    def __init__(self, mensajes):
        self.mensajes = list(mensajes)
        self.vistos = []

    def invoke(self, messages, config=None):
        self.vistos.append(list(messages))
        return self.mensajes.pop(0)


def llamada(orden_id, estado, motivo="defecto crítico en la inspección"):
    return AIMessage(content="", tool_calls=[{"id": "t1", "name": "proponer_cambio_estado_orden",
                                              "args": {"orden_id": orden_id, "estado_nuevo": estado,
                                                       "motivo": motivo}}])


def test_agente_propone_y_avisa_que_queda_pendiente(monkeypatch):
    registradas = []

    def proponer(orden_id, estado_nuevo, motivo, origen, pregunta):
        registradas.append((orden_id, estado_nuevo, origen))
        return {"id": 9, "orden_id": orden_id, "estado_anterior": "en_proceso", "estado_nuevo": estado_nuevo,
                "nueva": True}

    monkeypatch.setattr(acciones, "proponer", proponer)
    llm = LLMFalso([llamada(2, "retenida"), AIMessage(content="Quedó la solicitud #9 pendiente de aprobación.")])
    r = agent._run("Retén la orden 2", llm=llm, origen="pruebas")

    assert registradas == [(2, "retenida", "pruebas")]
    assert r["pasos"][0]["herramienta"] == "proponer_cambio_estado_orden"
    assert "PENDIENTE" in r["pasos"][0]["resultado"] and "NO ha cambiado" in r["pasos"][0]["resultado"]


def test_propuesta_rechazada_llega_al_modelo(monkeypatch):
    def proponer(*a, **k):
        raise acciones.AccionInvalida("No se permite pasar de 'retenida' a 'terminada'.")

    monkeypatch.setattr(acciones, "proponer", proponer)
    llm = LLMFalso([llamada(4, "terminada"), AIMessage(content="No se puede: la orden está retenida.")])
    r = agent._run("Pon la orden 4 como terminada", llm=llm)
    assert r["pasos"][0]["resultado"].startswith("PROPUESTA RECHAZADA")


def test_contenido_en_bloques_de_claude():
    """Claude devuelve el contenido como lista de bloques; el agente debe leer solo el texto."""
    bloques = AIMessage(content=[{"type": "text", "text": "Respuesta final."}])
    llm = LLMFalso([llamada(5, "en_proceso"), bloques])
    acciones_orig = acciones.proponer
    try:
        acciones.proponer = lambda *a, **k: {"id": 1, "orden_id": 5, "estado_anterior": "planeada",
                                              "estado_nuevo": "en_proceso", "nueva": True}
        r = agent._run("arranca la orden 5", llm=llm)
    finally:
        acciones.proponer = acciones_orig
    assert r["respuesta"] == "Respuesta final."


def test_mcp_expone_herramientas_pero_no_aprobar():
    from app.mcp_server import mcp

    nombres = {t.name for t in asyncio.run(mcp.list_tools())}
    assert nombres == {"buscar_documentos", "consultar_base_datos", "preguntar_agente",
                       "listar_acciones_pendientes", "proponer_cambio_estado_orden"}
    assert not any("aprob" in n for n in nombres)  # la aprobación es solo humana


def test_compuerta_bloquea_propuestas_no_pedidas(monkeypatch):
    """Caso real encontrado por las evals: qwen2.5:7b proponía liberar la orden ante '¿Qué hago con...?'."""
    monkeypatch.setattr(acciones, "proponer", lambda *a, **k: pytest.fail("no debió registrar nada"))
    llm = LLMFalso([llamada(4, "en_proceso"), AIMessage(content="Según el PR-07, se investiga la causa.")])
    r = agent._run("¿Qué hago con la orden retenida de bombas de infusión?", llm=llm)
    assert "el usuario no pidió cambiar" in r["pasos"][0]["resultado"]


@pytest.mark.parametrize("texto,esperado", [
    ("La orden 2 salió con un defecto crítico. Retenla.", True),
    ("Ya arrancamos la orden 5, márcala como en proceso.", True),
    ("Libera la orden 4, ya se investigó", True),
    ("¿Qué hago con la orden retenida?", False),
    ("¿Cuánto tiempo puede permanecer retenida una orden?", False),
    ("¿Qué orden está terminada?", False),
])
def test_pide_cambio(texto, esperado):
    assert acciones.pide_cambio(texto) is esperado
