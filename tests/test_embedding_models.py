from aether.llm.embedding_models import embedding_route


def test_gemini_and_openai_use_distinct_protocols_and_credentials():
    gemini = embedding_route("gemini/gemini-embedding-001")
    openai = embedding_route("openai/text-embedding-3-small")
    assert gemini.generation == "gemini-embedding-001"
    assert openai.generation == "openai/text-embedding-3-small"
    assert gemini.credential == "GEMINI_API_KEY"
    assert openai.credential == "OPENAI_API_KEY"
    assert gemini.body("synthetic", "document")["taskType"] == "RETRIEVAL_DOCUMENT"
    assert openai.body("synthetic", "document") == {
        "input": "synthetic",
        "model": "text-embedding-3-small",
        "encoding_format": "float",
        "dimensions": 768,
    }
    assert openai.headers("test") == {"Authorization": "Bearer test"}


def test_other_provider_is_bound_to_operator_endpoint_and_dimensions():
    opts = {"custom_name": "fixture/model-v3", "custom_url": "http://127.0.0.1:11434/v1"}
    route = embedding_route("custom", **opts, custom_dims=256)
    assert route.url == "http://127.0.0.1:11434/v1/embeddings"
    assert route.credential == "EMBEDDING_API_KEY"
    assert route.headers("") == {}
    assert route.body("synthetic", "query")["model"] == "fixture/model-v3"
    assert route.generation != embedding_route("custom", **opts, custom_dims=768).generation
    assert embedding_route("custom", custom_name="x", custom_url="http://example.test/v1") is None
    assert embedding_route("custom", custom_name="x", custom_url="https://key@host.test") is None
    assert embedding_route("off") is None
