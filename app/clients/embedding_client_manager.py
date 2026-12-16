"""
Embedding 客户端管理器

负责按配置初始化 Embedding 服务客户端，并为字段、指标、术语和用户问题的向量化
提供统一访问入口。同时兼容三种模式：
- provider="fastembed"：本地 ONNX 轻量向量模型（默认 BAAI/bge-small-zh-v1.5，512 维，免额外 API Key）
- provider="openai"：OpenAI 兼容远程 Embedding 接口（如硅基流动 BAAI/bge-large-zh-v1.5）
- provider="tei"：本地 HuggingFace TEI 容器（http://host:port/embed）
"""

import asyncio
from typing import Optional

from huggingface_hub import AsyncInferenceClient, InferenceClient
from langchain_core.embeddings import Embeddings
from langchain_huggingface import HuggingFaceEndpointEmbeddings
from langchain_openai import OpenAIEmbeddings

from app.conf.app_config import EmbeddingConfig, app_config


class FastEmbedEmbeddings(Embeddings):
    """基于 fastembed ONNX 的本地 LangChain Embeddings 适配器"""

    def __init__(self, model_name: str):
        from fastembed import TextEmbedding

        self._model = TextEmbedding(model_name=model_name)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        return [vec.tolist() for vec in self._model.embed(texts)]

    def embed_query(self, text: str) -> list[float]:
        return next(iter(self._model.embed([text]))).tolist()

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return await asyncio.to_thread(self.embed_documents, texts)

    async def aembed_query(self, text: str) -> list[float]:
        return await asyncio.to_thread(self.embed_query, text)


class EmbeddingClientManager:
    """管理 Embedding 服务客户端的初始化与复用"""

    def __init__(self, config: EmbeddingConfig):
        self.client: Optional[Embeddings] = None
        self.config = config

    def _get_url(self) -> str:
        """拼接本地 TEI Embedding 服务地址"""
        return f"http://{self.config.host}:{self.config.port}"

    def init(self):
        """显式初始化客户端，避免模块导入时立即建立外部连接"""
        if self.config.provider == "fastembed":
            self.client = FastEmbedEmbeddings(model_name=self.config.model)
            return

        if self.config.provider == "openai":
            self.client = OpenAIEmbeddings(
                model=self.config.model,
                base_url=self.config.base_url or None,
                api_key=self.config.api_key or None,
                check_embedding_ctx_length=False,
            )
            return

        # LangChain 的 model 参数使用模型 ID，本地 TEI 地址交给底层推理客户端。
        tei_client = HuggingFaceEndpointEmbeddings(model=self.config.model)
        endpoint_url = f"{self._get_url()}/embed"
        tei_client.client = InferenceClient(model=endpoint_url)
        tei_client.async_client = AsyncInferenceClient(model=endpoint_url)
        self.client = tei_client


# 模块级单例，供整个项目复用同一套 Embedding 客户端管理器
embedding_client_manager = EmbeddingClientManager(app_config.embedding)


if __name__ == "__main__":
    embedding_client_manager.init()
    client = embedding_client_manager.client

    async def test():
        """执行一次最小化向量化调用，验证服务是否可用"""
        assert client is not None
        text = "跨境电商毛利率与 ACoS 分析"
        query_result = await client.aembed_query(text)
        print(f"dim={len(query_result)}, sample={query_result[:3]}")

    asyncio.run(test())
