"""API del asistente interno."""
import json
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from slowapi import _rate_limit_exceeded_handler  # NUEVO
from slowapi.errors import RateLimitExceeded  # NUEVO
from slowapi.middleware import SlowAPIMiddleware  # NUEVO

from app import acciones, agent, db, rag, slack, sql_agent, voice
from app.ratelimit import limiter  # NUEVO
from app.security import require_api_key  # NUEVO

app = FastAPI(
    title="Asistente interno",
    description="Asistente con RAG sobre documentos internos y agente SQL de solo lectura sobre MySQL.",
    version="0.7.0",
)

# NUEVO: rate limiting global
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

# NUEVO: todo lo de negocio vive bajo /v1 y exige API key
api = APIRouter(prefix="/v1", dependencies=[Depends(require_api_key)])


class Pregunta(BaseModel):
    pregunta: str = Field(..., min_length=3, examples=["¿Qué pedidos abiertos hay de productos que están por debajo de su stock mínimo?"])


# ---------- Paso 1: base ----------

@app.get("/health")  # se queda en app: sin versión, sin key
@limiter.exempt  # NUEVO: el healthcheck no cuenta para el límite
def health():
    """Verifica que la API y la base de datos respondan."""
    try:
        db.run_query("SELECT 1 AS ok")
        return {"api": "ok", "mysql": "ok"}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"MySQL no disponible: {e}")


@api.get("/schema")  # NUEVO: @app -> @api
def schema():
    """Esquema de la base (lo que verá el LLM en el paso 3)."""
    return {"schema": db.get_schema()}


@api.get("/productos/bajo-stock")  # NUEVO: @app -> @api
def productos_bajo_stock():
    """Consulta fija de ejemplo: productos por debajo de su stock mínimo."""
    return db.run_query(
        "SELECT sku, nombre, stock, stock_minimo FROM productos WHERE stock < stock_minimo ORDER BY stock"
    )


# ---------- Paso 2: RAG ----------

@api.post("/rag/ingest")  # NUEVO: @app -> @api
@limiter.limit("2/minute")  # NUEVO: la ingesta es pesada
def rag_ingest(request: Request):  # NUEVO: request
    """Lee los .md de docs/, los parte en chunks, genera embeddings y los guarda en ChromaDB."""
    try:
        return rag.ingest()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Error en la ingesta (¿Ollama está corriendo?): {e}")


@api.post("/rag/buscar")  # NUEVO: @app -> @api
@limiter.limit("30/minute")  # NUEVO: solo embeddings, más barato
def rag_buscar(request: Request, body: Pregunta):  # NUEVO: request
    """Solo búsqueda semántica, sin LLM: útil para ver qué chunks recupera."""
    docs = rag.retrieve(body.pregunta)
    return [{"documento": d.metadata["documento"], "seccion": d.metadata["seccion"], "fragmento": d.page_content}
            for d in docs]


@api.post("/rag/preguntar")  # NUEVO: @app -> @api
@limiter.limit("10/minute")  # NUEVO: llama al LLM
def rag_preguntar(request: Request, body: Pregunta):  # NUEVO: request
    """Responde con el LLM usando solo los documentos internos, citando las fuentes."""
    try:
        return rag.answer(body.pregunta)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Error al consultar el modelo (¿Ollama está corriendo?): {e}")


# ---------- Paso 3: agente SQL ----------

class ConsultaSQL(BaseModel):
    sql: str = Field(..., examples=["DELETE FROM pedidos"])


@api.post("/sql/preguntar")  # NUEVO: @app -> @api
@limiter.limit("10/minute")  # NUEVO: llama al LLM
def sql_preguntar(request: Request, body: Pregunta):  # NUEVO: request
    """Pregunta en lenguaje natural -> el LLM genera SQL -> se valida -> se ejecuta -> respuesta con los datos."""
    try:
        return sql_agent.ask(body.pregunta)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Error en el agente SQL (¿Ollama está corriendo?): {e}")


@api.post("/sql/validar")  # NUEVO: @app -> @api (usa el límite global de 60/min)
def sql_validar(body: ConsultaSQL):
    """Prueba la capa 2 sin LLM: muestra si un SQL se permite (y cómo queda) o por qué se bloquea."""
    try:
        return {"permitido": True, "sql_final": sql_agent.validate_sql(body.sql, sql_agent.allowed_tables())}
    except sql_agent.SQLRechazado as e:
        return {"permitido": False, "motivo": str(e)}


# ---------- Paso 4: agente con tool calling ----------

@api.post("/agente/preguntar")  # NUEVO: @app -> @api
@limiter.limit("10/minute")  # NUEVO: llama al LLM
def agente_preguntar(request: Request, body: Pregunta):  # NUEVO: request
    """El modelo decide qué herramientas usar (documentos, base de datos o ambas) y puede encadenarlas.
    La respuesta incluye los pasos que siguió: herramienta, argumentos y resultado."""
    try:
        return agent.run(body.pregunta)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Error en el agente (¿Ollama está corriendo?): {e}")


# ---------- Paso 8: voz ----------

MAX_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MB


def _leer_audio(audio: UploadFile) -> bytes:
    datos = audio.file.read()
    if not datos:
        raise HTTPException(status_code=422, detail="El archivo de audio está vacío.")
    if len(datos) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="El audio pasa de 10 MB.")
    return datos


@api.post("/voz/transcribir")
@limiter.limit("10/minute")
def voz_transcribir(request: Request, audio: UploadFile = File(...)):
    """Solo voz -> texto (Whisper local): útil para revisar qué entendió antes de usar el agente."""
    try:
        return voice.transcribir(_leer_audio(audio))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@api.post("/voz/preguntar")
@limiter.limit("5/minute")  # Whisper + agente + TTS: es el endpoint más caro
def voz_preguntar(request: Request, audio: UploadFile = File(...), formato: str = "audio"):
    """Pregunta hablada (español o inglés) -> agente -> respuesta hablada en el mismo idioma.

    formato=audio (default): devuelve MP3; la transcripción y la respuesta van en headers X-*.
    formato=json: devuelve transcripción, respuesta y pasos del agente, sin audio.
    """
    try:
        stt = voice.transcribir(_leer_audio(audio))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if len(stt["texto"]) < 3:
        raise HTTPException(status_code=422, detail="No se entendió ninguna pregunta en el audio.")

    try:
        r = agent.run(stt["texto"], idioma=stt["idioma"])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Error en el agente (¿Ollama está corriendo?): {e}")

    resultado = {"transcripcion": stt["texto"], "idioma": stt["idioma"],
                 "respuesta": r["respuesta"], "herramientas": [p["herramienta"] for p in r["pasos"]]}
    if formato == "json" or not voice.tts_disponible():
        if not voice.tts_disponible():
            resultado["aviso"] = "Sin AZURE_SPEECH_KEY: respuesta solo en texto."
        return resultado

    try:
        mp3 = voice.sintetizar(r["respuesta"], stt["idioma"])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Error en Azure AI Speech: {e}")
    return Response(content=mp3, media_type="audio/mpeg", headers={
        "X-Idioma": stt["idioma"],
        "X-Transcripcion": quote(stt["texto"]),          # URL-encoded: los headers no aceptan acentos
        "X-Respuesta": quote(r["respuesta"][:1500]),
    })


# ---------- Paso 9: acciones con aprobación humana ----------

class Propuesta(BaseModel):
    orden_id: int = Field(..., gt=0, examples=[2])
    estado_nuevo: str = Field(..., examples=["retenida"])
    motivo: str = Field(..., examples=["Inspección con defecto crítico en el lote; aplicar PR-07."])


class Resolucion(BaseModel):
    por: str = Field(..., min_length=2, max_length=80, examples=["supervisor.calidad"])
    comentario: str | None = Field(None, max_length=300)


@api.get("/acciones")
def acciones_listar(estado: str | None = "pendiente"):
    """Solicitudes de cambio (default: pendientes). estado=aprobada|rechazada|fallida, o vacío para todas."""
    return acciones.listar(estado or None)


@api.post("/acciones", status_code=201)
@limiter.limit("20/minute")
def acciones_proponer(request: Request, body: Propuesta):
    """Crear una solicitud a mano (sin LLM). Pasa por las mismas validaciones que la del agente."""
    try:
        return acciones.proponer(body.orden_id, body.estado_nuevo, body.motivo, origen="api")
    except acciones.AccionInvalida as e:
        raise HTTPException(status_code=422, detail=str(e))


def _resolver(accion_id: int, aprobar: bool, body: Resolucion):
    try:
        return acciones.resolver(accion_id, aprobar=aprobar, por=f"api:{body.por}", comentario=body.comentario)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"No existe la solicitud {accion_id}.")


@api.post("/acciones/{accion_id}/aprobar")
def acciones_aprobar(accion_id: int, body: Resolucion):
    """Aprueba y aplica el cambio (solo si la orden sigue en el estado en que se propuso). Idempotente."""
    return _resolver(accion_id, True, body)


@api.post("/acciones/{accion_id}/rechazar")
def acciones_rechazar(accion_id: int, body: Resolucion):
    return _resolver(accion_id, False, body)


# ---------- Paso 9: webhooks de Slack ----------
# Sin API key (Slack no la manda): se autentican con la firma HMAC de Slack.

async def _cuerpo_firmado(request: Request) -> bytes:
    cuerpo = await request.body()
    if not slack.firma_valida(cuerpo, request.headers.get("X-Slack-Request-Timestamp"),
                              request.headers.get("X-Slack-Signature")):
        raise HTTPException(status_code=401, detail="Firma de Slack inválida o expirada.")
    return cuerpo


def _resolver_desde_slack(accion_id: int, aprobar: bool, usuario: str, response_url: str):
    try:
        a = acciones.resolver(accion_id, aprobar=aprobar, por=f"slack:{usuario}")
        slack.publicar(response_url, {"replace_original": True, "text": f"Solicitud #{accion_id} {a['estado']}",
                                      "blocks": slack.bloques_resuelta(a)})
    except Exception as e:  # noqa: BLE001
        slack.publicar(response_url, {"replace_original": False, "response_type": "ephemeral",
                                      "text": f"No se pudo resolver la solicitud #{accion_id}: {e}"})


@app.post("/slack/interacciones")
async def slack_interacciones(request: Request, tareas: BackgroundTasks):
    """Clic en Aprobar / Rechazar. Se responde 200 al instante; la resolución corre en segundo plano."""
    cuerpo = await _cuerpo_firmado(request)
    payload = json.loads(parse_qs(cuerpo.decode())["payload"][0])
    usuario = payload.get("user", {})
    response_url = payload.get("response_url", "")

    for accion in payload.get("actions", []):
        if accion.get("action_id") not in ("aprobar", "rechazar"):
            continue
        if not slack.es_aprobador(usuario.get("id", "")):
            tareas.add_task(slack.publicar, response_url, {
                "replace_original": False, "response_type": "ephemeral",
                "text": "No tienes permiso para aprobar solicitudes."})
            continue
        tareas.add_task(_resolver_desde_slack, int(accion["value"]), accion["action_id"] == "aprobar",
                        usuario.get("username") or usuario.get("name") or usuario.get("id", "?"), response_url)
    return Response(status_code=200)


def _responder_comando(pregunta: str, usuario: str, response_url: str):
    try:
        r = agent.run(pregunta, origen="slack")
        texto = f"*{usuario}* preguntó: _{pregunta}_\n\n{r['respuesta']}"
        herramientas = sorted({p["herramienta"] for p in r["pasos"]})
        if herramientas:
            texto += f"\n\n_herramientas: {', '.join(herramientas)}_"
        slack.publicar(response_url, {"response_type": "in_channel", "text": texto})
    except Exception as e:  # noqa: BLE001
        slack.publicar(response_url, {"response_type": "ephemeral", "text": f"El asistente falló: {e}"})


@app.post("/slack/comandos")
async def slack_comandos(request: Request, tareas: BackgroundTasks):
    """Slash command `/asistente <pregunta>`. Slack exige respuesta en < 3 s: se confirma de inmediato
    y el agente contesta después en el canal (response_url)."""
    cuerpo = await _cuerpo_firmado(request)
    if request.headers.get("X-Slack-Retry-Num"):
        return Response(status_code=200)  # Slack reintentó: ya lo estamos procesando, no duplicar
    form = {k: v[0] for k, v in parse_qs(cuerpo.decode()).items()}
    pregunta = form.get("text", "").strip()
    if len(pregunta) < 3:
        return {"response_type": "ephemeral", "text": "Uso: `/asistente ¿qué orden está retenida?`"}
    tareas.add_task(_responder_comando, pregunta, form.get("user_name", "?"), form.get("response_url", ""))
    return {"response_type": "ephemeral", "text": f"Consultando: _{pregunta}_ …"}


# Siempre al final, después de definir todas las rutas
app.include_router(api)