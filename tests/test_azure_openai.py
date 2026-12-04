"""Proveedor Azure OpenAI: configuración y tool calling de punta a punta con respuestas HTTP simuladas."""
import json

import httpx
import pytest
from langchain_openai import AzureChatOpenAI

from app import acciones, agent, rag
from app.config import settings


@pytest.fixture
def azure(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "azure_openai")
    monkeypatch.setattr(settings, "azure_openai_endpoint", "https://mi-recurso.openai.azure.com/")
    monkeypatch.setattr(settings, "azure_openai_deployment", "gpt-4o-mini")
    monkeypatch.setattr(settings, "azure_openai_api_key", "llave-falsa")


def test_get_llm_con_api_key(azure):
    llm = rag.get_llm()
    assert isinstance(llm, AzureChatOpenAI)
    assert llm.deployment_name == "gpt-4o-mini" and llm.max_retries == settings.llm_max_retries
    assert rag.modelo_activo() == "azure-gpt-4o-mini"


def test_get_llm_sin_key_usa_entra_id(azure, monkeypatch):
    monkeypatch.setattr(settings, "azure_openai_api_key", "")
    llm = rag.get_llm()
    assert llm.azure_ad_token_provider is not None  # token de Entra ID en lugar de api-key


def test_falta_configuracion(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "azure_openai")
    monkeypatch.setattr(settings, "azure_openai_endpoint", "")
    with pytest.raises(RuntimeError, match="AZURE_OPENAI_ENDPOINT"):
        rag.get_llm()


def respuesta_openai(message: dict) -> httpx.Response:
    return httpx.Response(200, json={
        "id": "x", "object": "chat.completion", "created": 0, "model": "gpt-4o-mini",
        "choices": [{"index": 0, "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
                     "message": {"role": "assistant", **message}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


def test_tool_calling_de_gpt_llega_al_agente(azure, monkeypatch):
    """GPT pide proponer_cambio_estado_orden -> el agente la ejecuta -> GPT responde con el resultado."""
    peticiones = []
    respuestas = [
        respuesta_openai({"content": None, "tool_calls": [{
            "id": "call_1", "type": "function", "function": {
                "name": "proponer_cambio_estado_orden",
                "arguments": json.dumps({"orden_id": 2, "estado_nuevo": "retenida",
                                         "motivo": "defecto crítico en la inspección de hoy"})}}]}),
        respuesta_openai({"content": "Quedó la solicitud #9 pendiente de aprobación."}),
    ]

    def handler(request):
        peticiones.append(json.loads(request.content))
        return respuestas.pop(0)

    monkeypatch.setattr(acciones, "proponer", lambda *a, **k: {
        "id": 9, "orden_id": 2, "estado_anterior": "en_proceso", "estado_nuevo": "retenida", "nueva": True})
    llm = AzureChatOpenAI(azure_endpoint=settings.azure_openai_endpoint, azure_deployment="gpt-4o-mini",
                          api_version="2024-10-21", api_key="llave-falsa", temperature=0,
                          http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    tools = agent.build_tools()
    r = agent._run("Retén la orden 2", llm=llm.bind_tools(tools))

    assert [t["function"]["name"] for t in peticiones[0]["tools"]] == [
        "buscar_documentos", "consultar_base_datos", "proponer_cambio_estado_orden"]
    assert r["pasos"][0]["argumentos"]["orden_id"] == 2
    # el resultado de la herramienta regresó a GPT como mensaje "tool" con el mismo id
    tool_msg = [m for m in peticiones[1]["messages"] if m["role"] == "tool"][0]
    assert tool_msg["tool_call_id"] == "call_1" and "PENDIENTE" in tool_msg["content"]
    assert r["respuesta"].startswith("Quedó la solicitud #9")
