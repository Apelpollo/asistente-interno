"""Configuración leída de variables de entorno (.env)."""
import os


class Settings:
    # MySQL — el agente SIEMPRE se conecta con el usuario de solo lectura
    mysql_host: str = os.getenv("MYSQL_HOST", "localhost")
    mysql_port: int = int(os.getenv("MYSQL_PORT", "3306"))
    mysql_database: str = os.getenv("MYSQL_DATABASE", "planta")
    mysql_user: str = os.getenv("MYSQL_READONLY_USER", "agente_lectura")
    mysql_password: str = os.getenv("MYSQL_READONLY_PASSWORD", "lectura_segura_123")

    # Ollama (corre en tu máquina, fuera de Docker)
    ollama_base_url: str = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    llm_model: str = os.getenv("LLM_MODEL", "qwen2.5:7b")
    embed_model: str = os.getenv("EMBED_MODEL", "nomic-embed-text")

    # Proveedor del LLM del agente: "ollama" (local, default), "anthropic" (Claude por API)
    # o "azure_openai" (GPT desplegado en tu recurso de Azure OpenAI).
    # Los embeddings siempre son locales (nomic-embed-text): el índice de ChromaDB no cambia.
    llm_provider: str = os.getenv("LLM_PROVIDER", "ollama").lower()
    anthropic_model: str = os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5")
    azure_openai_endpoint: str = os.getenv("AZURE_OPENAI_ENDPOINT", "")
    azure_openai_deployment: str = os.getenv("AZURE_OPENAI_DEPLOYMENT", "")  # nombre del deployment, no del modelo
    azure_openai_api_version: str = os.getenv("AZURE_OPENAI_API_VERSION", "2024-10-21")
    azure_openai_api_key: str = os.getenv("AZURE_OPENAI_API_KEY", "")  # vacío = Entra ID (sin keys)
    llm_max_retries: int = int(os.getenv("LLM_MAX_RETRIES", "3"))  # 429/5xx/timeouts con backoff exponencial
    llm_timeout_s: float = float(os.getenv("LLM_TIMEOUT_S", "60"))

    # Acciones con aprobación humana: usuario de MySQL con permisos mínimos (ver db/init/03_acciones.sql)
    mysql_actions_user: str = os.getenv("MYSQL_ACTIONS_USER", "agente_acciones")
    mysql_actions_password: str = os.getenv("MYSQL_ACTIONS_PASSWORD", "acciones_segura_123")

    # Slack (opcional): aviso con botones al crear una acción y slash command /asistente
    slack_webhook_url: str = os.getenv("SLACK_WEBHOOK_URL", "")
    slack_signing_secret: str = os.getenv("SLACK_SIGNING_SECRET", "")
    slack_aprobadores: str = os.getenv("SLACK_APROBADORES", "")  # IDs de usuario de Slack separados por coma

    # RAG
    docs_dir: str = os.getenv("DOCS_DIR", "docs")
    chroma_dir: str = os.getenv("CHROMA_DIR", "chroma_data")
    chroma_collection: str = "documentos_internos"
    chunk_size: int = int(os.getenv("CHUNK_SIZE", "800"))
    chunk_overlap: int = int(os.getenv("CHUNK_OVERLAP", "100"))
    top_k: int = int(os.getenv("TOP_K", "6"))

    # Voz: Whisper local para voz -> texto, Azure AI Speech para texto -> voz
    whisper_model: str = os.getenv("WHISPER_MODEL", "small")
    azure_speech_key: str = os.getenv("AZURE_SPEECH_KEY", "")
    azure_speech_region: str = os.getenv("AZURE_SPEECH_REGION", "")


settings = Settings()
