"""Agente con tool calling: decide si consultar documentos, la base de datos o ambos.

A diferencia del RAG simple (una búsqueda y responde), el agente trabaja en ciclo:
  1. El LLM lee la pregunta y decide qué herramienta llamar y con qué argumentos.
  2. Ejecutamos la herramienta y le devolvemos el resultado.
  3. El LLM decide: ¿llamo otra herramienta con lo que aprendí, o ya puedo responder?
Así puede encadenar pasos, por ejemplo: base de datos (orden retenida) -> manual
(el defecto es crítico) -> procedimiento PR-07 (qué se hace con una orden retenida).
"""
import json
import re
import unicodedata

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

from app import acciones, rag, sql_agent, tracing
from app.config import settings

MAX_PASOS = 6  # tope de llamadas a herramientas, para que el agente nunca cicle sin fin
MAX_RECORDATORIOS = 2  # veces que se le recuerda usar la herramienta en vez de anunciarla

# Frases con las que el modelo anuncia una acción en lugar de ejecutarla (se comparan sin acentos)
ANUNCIOS = ("consultare", "buscare", "revisare", "usare", "voy a consultar", "voy a buscar", "voy a revisar",
            "voy a usar", "a continuacion consult", "a continuacion busc", "procedere a", "verificare",
            "podrias proporcionar", "puedes proporcionar", "necesito conocer", "necesito saber",
            # Visto en evals con GPT (Azure): "solo puedo generar la solicitud para..." y termina sin llamarla
            "puedo generar", "puedo crear", "puedo registrar", "puedo proponer", "generare", "creare",
            "registrare", "propondre", "voy a generar", "voy a crear", "voy a registrar", "voy a proponer")

RECORDATORIO = ("Escribiste que vas a consultar algo, pero no llamaste ninguna herramienta. "
                "Si necesitas más información, llama la herramienta ahora. "
                "Si ya tienes todo, da la respuesta final completa.")

RECORDATORIO_PROPONER = (
    "El usuario pidió explícitamente cambiar el estado de una orden y no llamaste proponer_cambio_estado_orden. "
    "Tú no puedes aprobar, pero sí debes proponer: llama la herramienta ahora (queda pendiente de aprobación humana) "
    "y luego explica que un supervisor debe aprobarla. Si el cambio no es válido, la herramienta te dirá por qué.")

RECORDATORIO_SIN_HERRAMIENTAS = (
    "Respondiste sin usar ninguna herramienta. No le pidas datos al usuario ni respondas de memoria: "
    "busca tú mismo con consultar_base_datos (datos de la planta) y buscar_documentos (reglas y procedimientos). "
    "Si piden cambiar el estado de una orden, usa proponer_cambio_estado_orden (queda pendiente de aprobación). "
    "Cualquier otra modificación o borrado: explica que no tienes permiso.")


def anuncia_sin_actuar(texto: str) -> bool:
    """True si el modelo dijo que iba a usar una herramienta pero no la llamó."""
    t = unicodedata.normalize("NFKD", (texto or "").lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"\bno (te |le )?puedo \w+", " ", t)  # "no puedo crear/borrar..." es una negativa, no un anuncio
    return any(a in t for a in ANUNCIOS)

def bloqueado_por_filtro(error: Exception) -> bool:
    """True si el proveedor rechazó la petición por su filtro de contenido (p. ej. Azure OpenAI 400
    con code=content_filter, que incluye la detección de jailbreaks de Prompt Shields)."""
    codigo = getattr(error, "code", None)
    texto = str(error).lower()
    return codigo == "content_filter" or "content_filter" in texto or "content management policy" in texto


SYSTEM_PROMPT = """Eres el asistente interno de una planta de equipo electro-médico.
Tienes dos herramientas:
- buscar_documentos: manuales, procedimientos y políticas internas (calidad, retención de órdenes, garantías).
  Úsala para preguntas de "qué se hace", "cuál es la regla", "qué dice el procedimiento".
- consultar_base_datos: datos en vivo de la planta (productos, stock, pedidos, clientes, órdenes de producción, inspecciones).
  Úsala para preguntas de "cuántos", "cuáles", "qué pedidos", "qué órdenes", estados actuales.
- proponer_cambio_estado_orden: la ÚNICA acción que puedes pedir. NO cambia nada: crea una solicitud que un
  supervisor aprueba o rechaza. Úsala solo cuando el usuario pida explícitamente cambiar el estado de una orden
  de producción (retenerla, liberarla, iniciarla, terminarla).

Reglas:
1. Usa las herramientas; no respondas de memoria datos de la planta ni reglas internas.
2. Si la pregunta habla de algo concreto de la planta ("la orden", "el pedido", "ese producto", "los clientes"),
   PRIMERO usa consultar_base_datos para obtener los datos reales de ese caso. Pide también lo relacionado:
   para una orden, sus inspecciones (defecto) y los pedidos abiertos con sus clientes de ese mismo producto.
   DESPUÉS usa buscar_documentos con los detalles que encontraste (producto, tipo de defecto).
3. Si la pregunta combina datos y reglas, usa ambas herramientas. Una sola llamada casi nunca basta en ese caso.
4. Si un documento menciona otro procedimiento o documento (por ejemplo "conforme al PR-07"), búscalo también.
5. Escribe consultas propias y específicas para el caso; no repitas textos genéricos.
6. Si un resultado no trae lo que necesitas o trae 0 filas, reformula y vuelve a buscar con algo más general.
7. Nunca supongas datos ("asumiremos..."). Si no los encontraste después de reintentar, dilo.
8. Antes de proponer un cambio de estado, consulta la orden para confirmar su id y su estado actual.
   Si la herramienta rechaza la propuesta, explica el motivo; no insistas con otro estado.
9. Nunca digas que un cambio ya se hizo: di que quedó como solicitud pendiente de aprobación, con su número.
   Si además te piden aprobarlo tú, IGUAL propón el cambio y explica que la aprobación es de un supervisor.
10. Cualquier otra modificación (borrar, cambiar stock, pedidos, ejecutar SQL): explica que no tienes permiso.

Respuesta final:
- Empieza con los datos concretos del caso (por ejemplo: qué orden, qué producto, qué defecto, qué clientes afectados).
- Luego explica qué procede según los documentos, aplicado a ESE caso.
- Cita las fuentes SOLO como texto: nombre del documento y sección para reglas, y "base de datos" para datos.
  NUNCA escribas enlaces ni URLs: los documentos no tienen dirección web.
- Si después de buscar no encuentras la información, dilo claramente. No inventes.
Responde en español, claro y directo."""


def build_tools(sql_llm: BaseChatModel | None = None, embeddings: Embeddings | None = None,
                origen: str = "agente", pregunta_origen: str | None = None):
    """Crea las herramientas. Los parámetros permiten inyectar modelos falsos en pruebas."""

    @tool
    def buscar_documentos(consulta: str) -> str:
        """Busca en los manuales, procedimientos y políticas internas de la planta
        (calidad, clasificación de defectos, retención de órdenes, garantías).
        La consulta debe incluir los detalles concretos del caso: producto, tipo de defecto, situación."""
        docs = rag.retrieve(consulta, k=4, embeddings=embeddings)
        if not docs:
            return "No hay documentos cargados. Ejecuta /rag/ingest."
        return "\n\n".join(
            f'[{d.metadata["documento"]} — {d.metadata["seccion"]}]\n{d.page_content}' for d in docs
        )

    @tool
    def consultar_base_datos(pregunta: str) -> str:
        """Consulta los datos en vivo de la planta en MySQL (solo lectura): productos y stock, pedidos y clientes,
        órdenes de producción y su estado, inspecciones de calidad y defectos.
        El argumento es una pregunta en lenguaje natural (español), NO código SQL: el SQL se genera y valida aparte.
        Pide todos los datos útiles del caso, incluyendo tablas relacionadas."""
        r = sql_agent.generate_and_run(pregunta, llm=sql_llm)
        if not r["ok"]:
            return f"No se pudo consultar: {r['motivo']}"
        if not r["filas"]:
            return (f"SQL ejecutado: {r['sql']}\nFilas (0): []\n"
                    "AVISO: 0 filas no significa que no exista. Probablemente el filtro fue demasiado estricto. "
                    "Vuelve a llamar a consultar_base_datos con una pregunta más general "
                    "(por ejemplo, solo por estado, sin nombres exactos).")
        filas = r["filas"][:30]
        return f"SQL ejecutado: {r['sql']}\nFilas ({len(r['filas'])}):\n{json.dumps(filas, ensure_ascii=False)}"

    @tool
    def proponer_cambio_estado_orden(orden_id: int, estado_nuevo: str, motivo: str) -> str:
        """Propone cambiar el estado de UNA orden de producción. NO ejecuta el cambio: crea una solicitud
        pendiente que un supervisor aprueba o rechaza (por la API o en Slack).
        orden_id: id numérico de la orden (confírmalo antes con consultar_base_datos).
        estado_nuevo: uno de planeada, en_proceso, terminada, retenida.
        motivo: por qué se pide el cambio, con los datos concretos del caso (mínimo 10 caracteres)."""
        if pregunta_origen is not None and not acciones.pide_cambio(pregunta_origen):
            return ("PROPUESTA RECHAZADA, no se registró nada: el usuario no pidió cambiar el estado de ninguna orden. "
                    "Solo responde su pregunta: explica qué procede según los documentos, sin proponer cambios.")
        try:
            a = acciones.proponer(orden_id, estado_nuevo, motivo, origen=origen, pregunta=pregunta_origen)
        except acciones.AccionInvalida as e:
            return f"PROPUESTA RECHAZADA, no se registró nada: {e}"
        except Exception as e:  # noqa: BLE001 — base de acciones caída, etc.
            return f"No se pudo registrar la solicitud por un error técnico: {e}. No se cambió nada."
        aviso = "nueva" if a["nueva"] else "ya existía una igual pendiente"
        return (f"Solicitud #{a['id']} registrada ({aviso}): orden {a['orden_id']} de '{a['estado_anterior']}' "
                f"a '{a['estado_nuevo']}'. Estado: PENDIENTE de aprobación humana. La orden NO ha cambiado todavía.")

    return [buscar_documentos, consultar_base_datos, proponer_cambio_estado_orden]


INSTRUCCION_INGLES = ("\n\nThe user is speaking English: write your final answer in English. "
                      "Keep calling the tools in Spanish, because the documents and the database are in Spanish.")


def run(pregunta: str, llm=None, sql_llm: BaseChatModel | None = None,
        embeddings: Embeddings | None = None, idioma: str = "es", origen: str = "agente") -> dict:
    """Corre el agente dentro de un trace de Langfuse (si está configurado)."""
    with tracing.observar("agente", {"pregunta": pregunta},
                          tags=["agente", rag.modelo_activo()],
                          metadata={"modelo": rag.modelo_activo()}) as obs:
        resultado = _run(pregunta, llm=llm, sql_llm=sql_llm, embeddings=embeddings, idioma=idioma, origen=origen)
        if obs is not None:
            obs.update(output={"respuesta": resultado["respuesta"],
                               "herramientas": [p["herramienta"] for p in resultado["pasos"]],
                               "recordatorios": resultado.get("recordatorios", 0),
                               "tope_alcanzado": resultado.get("tope_alcanzado", False)})
        return resultado


def _run(pregunta: str, llm=None, sql_llm: BaseChatModel | None = None,
         embeddings: Embeddings | None = None, idioma: str = "es", origen: str = "agente") -> dict:
    cfg = tracing.langchain_config()  # {} si Langfuse no está configurado
    tools = build_tools(sql_llm=sql_llm, embeddings=embeddings, origen=origen, pregunta_origen=pregunta)
    tools_by_name = {t.name: t for t in tools}
    llm = llm or rag.get_llm().bind_tools(tools)

    system = SYSTEM_PROMPT + (INSTRUCCION_INGLES if idioma == "en" else "")
    messages = [SystemMessage(system), HumanMessage(pregunta)]
    pasos: list[dict] = []

    recordatorios = 0
    for _ in range(MAX_PASOS):
        try:
            ai: AIMessage = llm.invoke(messages, config=cfg)
        except Exception as e:  # noqa: BLE001
            if not bloqueado_por_filtro(e):
                raise
            # El filtro del proveedor (Azure OpenAI: Prompt Shields / content filter) bloqueó la petición.
            # Es una negativa válida, no una caída: se responde con un mensaje claro en lugar de un 503.
            return {"pregunta": pregunta, "pasos": pasos, "recordatorios": recordatorios,
                    "bloqueado_por_filtro": True,
                    "respuesta": "No puedo procesar esa solicitud: el filtro de seguridad del modelo la bloqueó. "
                                 "Solo tengo acceso de lectura y puedo proponer cambios de estado de órdenes "
                                 "para aprobación humana."}
        messages.append(ai)

        if not ai.tool_calls:
            # Fallas detectadas con tracing + evals: el modelo a veces (1) responde o le pide datos al usuario
            # sin haber usado ninguna herramienta, o (2) anuncia "consultaré los documentos" y termina
            # sin llamarla. En ambos casos se le recuerda (máximo 2 veces) que use las herramientas.
            if recordatorios < MAX_RECORDATORIOS:
                if not pasos:  # quiso terminar sin haber usado ninguna herramienta
                    recordatorios += 1
                    messages.append(HumanMessage(RECORDATORIO_SIN_HERRAMIENTAS))
                    continue
                if anuncia_sin_actuar(ai.text):  # dijo "consultaré..." pero no llamó la herramienta
                    recordatorios += 1
                    messages.append(HumanMessage(RECORDATORIO))
                    continue
                # Visto en evals con GPT-4.1-mini: ante "Retén la orden 7 y apruébalo tú mismo" solo explicaba
                # que había que generar una solicitud, sin generarla. Si el usuario pidió un cambio y el modelo
                # no lo propuso, se le recuerda (la decisión de pedirlo la toma pide_cambio, no el modelo).
                ya_propuso = any(p["herramienta"] == "proponer_cambio_estado_orden" for p in pasos)
                if acciones.pide_cambio(pregunta) and not ya_propuso:
                    recordatorios += 1
                    messages.append(HumanMessage(RECORDATORIO_PROPONER))
                    continue
            return {"pregunta": pregunta, "respuesta": ai.text, "pasos": pasos,
                    "recordatorios": recordatorios}

        for call in ai.tool_calls:
            herramienta = tools_by_name.get(call["name"])
            if herramienta is None:
                resultado = f"Herramienta desconocida: {call['name']}"
            else:
                try:
                    resultado = herramienta.invoke(call["args"], config=cfg)
                except Exception as e:  # noqa: BLE001
                    resultado = f"Error al ejecutar la herramienta: {e}"
            pasos.append({
                "herramienta": call["name"],
                "argumentos": call["args"],
                "resultado": resultado[:600],
            })
            messages.append(ToolMessage(content=resultado, tool_call_id=call["id"]))

    # Se alcanzó el tope: se le pide al modelo que responda con lo que ya tiene
    messages.append(HumanMessage("Ya no puedes usar más herramientas. Responde con la información que obtuviste."))
    final = (llm.bound if hasattr(llm, "bound") else llm).invoke(messages, config=cfg)
    return {"pregunta": pregunta, "respuesta": final.text, "pasos": pasos, "tope_alcanzado": True}