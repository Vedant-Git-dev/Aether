"""Provider-independent embedding selection and OpenAI/Gemini HTTP contracts."""

import re
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import urlsplit

EMBEDDING_MODELS = (
    "gemini/gemini-embedding-001",
    "gemini/gemini-embedding-2",
    "openai/text-embedding-3-small",
    "openai/text-embedding-3-large",
)
DEFAULT_EMBEDDING_MODEL = EMBEDDING_MODELS[0]
DEFAULT_EMBEDDING_DIMENSIONS = 768
CUSTOM_EMBEDDING_KEY = "EMBEDDING_API_KEY"


def embedding_model(value: str | None) -> str:
    name = (value or "").strip()
    if name == "custom":
        return name
    for choice in EMBEDDING_MODELS:
        provider, model = choice.split("/", 1)
        if name in {choice, model}:
            return model if provider == "gemini" else choice
    return ""


def valid_custom_embedding_model(value: str) -> bool:
    return bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,159}", value))


@dataclass(frozen=True)
class EmbeddingRoute:
    provider: str
    model: str
    generation: str
    url: str
    credential: str
    dims: int = DEFAULT_EMBEDDING_DIMENSIONS

    def headers(self, key: str) -> dict[str, str]:
        if not key:
            return {}
        if self.provider == "gemini":
            return {"x-goog-api-key": key}
        return {"Authorization": f"Bearer {key}"}

    def body(self, text: str, task: str) -> dict:
        if self.provider != "gemini":
            body = {"input": text, "model": self.model, "encoding_format": "float"}
            if self.provider == "openai":
                body["dimensions"] = self.dims
            return body
        options = {"outputDimensionality": self.dims}
        if self.model == "gemini-embedding-2":
            text = (
                "task: search result | query: " if task == "query" else "title: none | text: "
            ) + text
        else:
            options["taskType"] = "RETRIEVAL_QUERY" if task == "query" else "RETRIEVAL_DOCUMENT"
        return {"content": {"parts": [{"text": text}]}, **options}

    def values(self, payload: dict) -> list:
        return (
            payload["embedding"]["values"]
            if self.provider == "gemini"
            else payload["data"][0]["embedding"]
        )


def custom_embedding_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return ""
    if (
        not host
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or any(char.isspace() for char in value)
        or "\\" in value
        or (port is not None and not 0 < port < 65536)
    ):
        return ""
    if parts.scheme != "https" and not (
        parts.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}
    ):
        return ""
    return value.rstrip("/")


def embedding_route(
    value: str | None,
    *,
    custom_name: str = "",
    custom_url: str = "",
    custom_dims: int = DEFAULT_EMBEDDING_DIMENSIONS,
) -> EmbeddingRoute | None:
    choice = embedding_model(value)
    if not choice:
        return None
    if choice == "custom":
        url = custom_embedding_url(custom_url)
        if not url or not valid_custom_embedding_model(custom_name):
            return None
        endpoint = url if url.endswith("/embeddings") else f"{url}/embeddings"
        profile = f"{endpoint}\n{custom_name}\n{custom_dims}"
        model_key = "custom/" + sha256(profile.encode()).hexdigest()
        return EmbeddingRoute(
            "custom", custom_name, model_key, endpoint, CUSTOM_EMBEDDING_KEY, custom_dims
        )
    if choice.startswith("openai/"):
        return EmbeddingRoute(
            "openai",
            choice.removeprefix("openai/"),
            choice,
            "https://api.openai.com/v1/embeddings",
            "OPENAI_API_KEY",
        )
    return EmbeddingRoute(
        "gemini",
        choice,
        choice,
        f"https://generativelanguage.googleapis.com/v1beta/models/{choice}:embedContent",
        "GEMINI_API_KEY",
    )
