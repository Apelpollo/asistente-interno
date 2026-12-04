"""RAG sobre documentos internos.

Flujo:
  ingesta:  .md  ->  chunks por sección  ->  embeddings (Ollama)  ->  ChromaDB
  consulta: pregunta -> embedding -> top-k chunks similares -> LLM responde citando [n]
"""
from pathlib import Path

from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.prompts import ChatPromptTemplate
from langchain_ollama import ChatOllama, OllamaEmbeddings
from langchain_text_splitters import MarkdownHeaderTextSplitter, RecursiveCharacterTextSplitter

from app.config import settings


# ---------- Modelos ----------

class PrefixedEmbeddings(Embeddings):
    """nomic-embed-text fue entrenado con prefijos de tarea.

    Los documentos deben ir con "search_document: " y las preguntas con "search_query: ".
    Sin ellos, el modelo mezcla ambos tipos de texto y la búsqueda pierde precisión.
    """

    def __init__(self, base: Embeddings):
        self.base = base

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self.base.embed_documents([f"search_document: {t}" for t in texts])

    def embed_query(self, text: str) -> list[float]:
        return self.base.embed_query(f"search_query: {text}")


def get_embeddings() -> Embeddings:
    base = OllamaEmbeddings(model=settings.embed_model, base_url=settings.ollama_base_url)
    return PrefixedEmbeddings(base) if "nomic" in settings.embed_model else base


def get_llm() -> BaseChatModel:
    """LLM según LLM_PROVIDER. temperature=0: respuestas fieles al documento, no creativas.

    Con "anthropic" se usa Claude por API (tool use nativo). max_retries reintenta con backoff
    los errores transitorios (429 rate limit, 529 overloaded, 5xx, timeouts); los errores de
    request (400, 401) no se reintentan porque fallarían igual.
    """
    if settings.llm_provider == "azure_openai":
        return _azure_openai()
    if settings.llm_provider == "anthropic":
        from langchain_anthropic import ChatAnthropic  # solo se importa si se usa

        return ChatAnthropic(model=settings.anthropic_model, temperature=0, max_tokens=2048,
                             max_retries=settings.llm_max_retries, timeout=settings.llm_timeout_s)
    return ChatOllama(model=settings.llm_model, base_url=settings.ollama_base_url, temperature=0)


def _azure_openai() -> BaseChatModel:
    """GPT en Azure OpenAI. Dos formas de autenticarse:
    - AZURE_OPENAI_API_KEY si el recurso tiene las keys activas.
    - Sin key: Entra ID con DefaultAzureCredential (variables AZURE_CLIENT_ID / AZURE_TENANT_ID /
      AZURE_CLIENT_SECRET de un service principal, o Managed Identity cuando corre en Azure).
      Es lo que se usa cuando el recurso tiene disableLocalAuth=true.
    """
    from langchain_openai import AzureChatOpenAI

    if not (settings.azure_openai_endpoint and settings.azure_openai_deployment):
        raise RuntimeError("Faltan AZURE_OPENAI_ENDPOINT y/o AZURE_OPENAI_DEPLOYMENT en el .env")
    comunes = dict(azure_endpoint=settings.azure_openai_endpoint,
                   azure_deployment=settings.azure_openai_deployment,
                   api_version=settings.azure_openai_api_version, temperature=0,
                   max_retries=settings.llm_max_retries, timeout=settings.llm_timeout_s)
    if settings.azure_openai_api_key:
        return AzureChatOpenAI(api_key=settings.azure_openai_api_key, **comunes)

    from azure.identity import DefaultAzureCredential, get_bearer_token_provider

    token = get_bearer_token_provider(DefaultAzureCredential(), "https://cognitiveservices.azure.com/.default")
    return AzureChatOpenAI(azure_ad_token_provider=token, **comunes)


def modelo_activo() -> str:
    """Nombre del modelo en uso, para trazas, evals y resultados."""
    if settings.llm_provider == "anthropic":
        return settings.anthropic_model
    if settings.llm_provider == "azure_openai":
        return f"azure-{settings.azure_openai_deployment}"
    return settings.llm_model


def get_store(embeddings: Embeddings | None = None) -> Chroma:
    return Chroma(
        collection_name=settings.chroma_collection,
        embedding_function=embeddings or get_embeddings(),
        persist_directory=settings.chroma_dir,
    )


# ---------- Ingesta ----------

def load_and_split(
    docs_dir: str | None = None,
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
    por_secciones: bool = True,
) -> list[Document]:
    """Parte cada documento en chunks, conservando de qué documento y sección viene.

    1. MarkdownHeaderTextSplitter corta por títulos (#, ##), así cada chunk sabe su sección.
    2. RecursiveCharacterTextSplitter corta secciones largas en pedazos de ~chunk_size
       caracteres con traslape, para no perder contexto en los cortes.

    Los parámetros permiten probar otras configuraciones (ver evals/tune_retrieval.py);
    sin ellos se usa lo del .env. Con por_secciones=False se omite el paso 1 (solo tamaño).
    """
    header_splitter = MarkdownHeaderTextSplitter(
        headers_to_split_on=[("#", "documento"), ("##", "seccion")],
        strip_headers=False,
    )
    size_splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size or settings.chunk_size,
        chunk_overlap=settings.chunk_overlap if chunk_overlap is None else chunk_overlap,
    )

    chunks: list[Document] = []
    for path in sorted(Path(docs_dir or settings.docs_dir).glob("*.md")):
        text = path.read_text(encoding="utf-8")
        if por_secciones:
            sections = header_splitter.split_text(text)
        else:
            sections = [Document(page_content=text, metadata={"documento": path.stem})]
        for doc in size_splitter.split_documents(sections):
            doc.metadata["archivo"] = path.name
            doc.metadata.setdefault("documento", path.stem)
            doc.metadata.setdefault("seccion", "General")
            chunks.append(doc)
    return chunks


def ingest(embeddings: Embeddings | None = None, docs_dir: str | None = None) -> dict:
    """Reconstruye la colección desde cero (borra y vuelve a cargar)."""
    store = get_store(embeddings)
    store.reset_collection()
    chunks = load_and_split(docs_dir)
    ids = [f'{c.metadata["archivo"]}::{i}' for i, c in enumerate(chunks)]
    store.add_documents(chunks, ids=ids)
    archivos = sorted({c.metadata["archivo"] for c in chunks})
    return {"documentos": len(archivos), "chunks": len(chunks), "archivos": archivos}


# ---------- Consulta ----------

PROMPT = ChatPromptTemplate.from_messages([
    ("system",
     "Eres el asistente interno de una planta de equipo electro-médico.\n"
     "Reglas:\n"
     "1. Responde SOLO con la información de los fragmentos de contexto. No inventes ni supongas.\n"
     "2. Si el contexto menciona el caso de la pregunta como ejemplo de una categoría "
     "(por ejemplo, un tipo de defecto), usa EXACTAMENTE esa categoría. No la reinterpretes.\n"
     "3. Si una regla lleva a otro procedimiento (por ejemplo, retener una orden), menciónalo.\n"
     "4. Cita cada dato con el número del fragmento entre corchetes, por ejemplo [1] o [2][3].\n"
     "5. Si el contexto no contiene la respuesta, di exactamente: "
     "\"No encontré esa información en los documentos internos.\"\n\n"
     "Formato de respuesta (en español):\n"
     "Evidencia: copia TEXTUALMENTE la línea COMPLETA del contexto que menciona el caso de la pregunta, "
     "desde su inicio (incluida la etiqueta o categoría con la que empieza, por ejemplo \"Crítico:\"), "
     "sin recortarla ni cambiar palabras, cada una con su [n].\n"
     "Respuesta: conclusión breve que se apoye ÚNICAMENTE en la evidencia anterior."),
    ("human", "Contexto:\n{contexto}\n\nPregunta: {pregunta}"),
])


def retrieve(pregunta: str, k: int | None = None, embeddings: Embeddings | None = None) -> list[Document]:
    return get_store(embeddings).similarity_search(pregunta, k=k or settings.top_k)


def format_context(docs: list[Document]) -> str:
    return "\n\n".join(
        f'[{i}] ({d.metadata["documento"]} — {d.metadata["seccion"]})\n{d.page_content}'
        for i, d in enumerate(docs, start=1)
    )


def answer(pregunta: str, llm: BaseChatModel | None = None, embeddings: Embeddings | None = None) -> dict:
    docs = retrieve(pregunta, embeddings=embeddings)
    if not docs:
        return {"respuesta": "No hay documentos cargados. Ejecuta primero /rag/ingest.", "fuentes": []}

    chain = PROMPT | (llm or get_llm())
    result = chain.invoke({"contexto": format_context(docs), "pregunta": pregunta})

    fuentes = [
        {
            "n": i,
            "documento": d.metadata["documento"],
            "seccion": d.metadata["seccion"],
            "archivo": d.metadata["archivo"],
            "fragmento": d.page_content[:300],
        }
        for i, d in enumerate(docs, start=1)
    ]
    return {"respuesta": result.text, "fuentes": fuentes}
