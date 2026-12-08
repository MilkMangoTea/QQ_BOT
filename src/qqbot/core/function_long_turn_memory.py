import os
import re
import threading
from copy import deepcopy
from typing import Dict, Optional

from src.qqbot.config import config
from src.qqbot.utils.console import out


class LocalDictStore:
    """Mem0 的同步适配层。"""

    def __init__(self, *args, **kwargs):
        self.m = None
        self._init_lock = threading.Lock()
        self._enabled = config.ENABLE_LONG_TERM_MEMORY

    @property
    def enabled(self):
        return self._enabled and (self.m is None or not self.m.vector_store.client.quota_exhausted)

    def _get_client(self):
        """返回已初始化的 Mem0 客户端；初始化失败时允许下次请求重试。"""
        if not self.enabled:
            return None

        if self.m is not None:
            return self.m

        with self._init_lock:
            if self.m is None:
                try:
                    if not config.CLOUDFLARE_ACCOUNT_ID or not config.CLOUDFLARE_API_TOKEN:
                        raise RuntimeError(
                            "Set CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN to enable long-term memory"
                        )

                    os.environ["MEM0_TELEMETRY"] = "false"
                    from mem0 import Memory
                    from mem0.utils.factory import VectorStoreFactory

                    from src.qqbot.core.cloudflare_vector_store import CloudflareIndexClient

                    VectorStoreFactory.provider_to_class["langchain"] = (
                        "src.qqbot.core.cloudflare_vector_store.CloudflareVectorStore"
                    )
                    cloudflare_client = CloudflareIndexClient(
                        account_id=config.CLOUDFLARE_ACCOUNT_ID,
                        api_token=config.CLOUDFLARE_API_TOKEN,
                        index_name=config.CLOUDFLARE_VECTORIZE_INDEX,
                        dimensions=config.MEM0_CONFIG["embedder"]["config"]["embedding_dims"],
                    )
                    mem0_config = deepcopy(config.MEM0_CONFIG)
                    mem0_config["vector_store"]["config"]["client"] = cloudflare_client
                    self.m = Memory.from_config(mem0_config)
                    out("✅ Mem0 客户端已就绪")
                except Exception as e:
                    out("⚠️ Mem0 初始化失败", e)
                    raise

        return self.m

    def get(self, user_id: str, query: Optional[str] = None, limit: int = 3) -> Dict[str, str]:
        """按查询文本检索用户记忆。空查询不读取长期记忆。"""
        if not self.enabled:
            return {}

        user_id = str(user_id)
        if not query or not query.strip():
            return {}

        memory = self._get_client()
        if memory is None:
            return {}

        try:
            res = memory.search(query, filters={"user_id": user_id}, top_k=limit)
        except Exception as error:
            if not self._quota_exhausted(memory, error):
                raise
            return {}

        items = res.get("results", []) if isinstance(res, dict) else (res or [])
        dic: Dict[str, str] = {}
        for i, it in enumerate(items, start=1):
            text = it.get("memory")
            if text:
                dic[f"mem_{i}"] = text
        return dic

    def add_turn(self, user_id: str, user_text: str, assistant_text: str):
        """将一轮对话交给 Mem0 提取并保存记忆。"""
        if not self.enabled:
            return

        user_id = str(user_id)
        user_text = re.sub(r"^[^:：]{1,30}\s*[:：]\s*", "", user_text).strip()
        if not user_text or not assistant_text:
            return

        memory = self._get_client()
        if memory is None:
            return

        messages = [
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": assistant_text},
        ]
        try:
            memory.add(messages, user_id=user_id)
        except Exception as error:
            if not self._quota_exhausted(memory, error):
                raise

    @staticmethod
    def _quota_exhausted(memory, error):
        client = memory.vector_store.client
        if config.CLOUDFLARE_USE_WORKERS_AI:
            while error is not None:
                if getattr(error, "status_code", None) == 429:
                    body = getattr(error, "body", None)
                    if isinstance(body, dict):
                        errors = [body, body.get("error"), *(body.get("errors") or [])]
                        if any(isinstance(item, dict) and str(item.get("code")) == "3036" for item in errors):
                            client.disable_for_quota()
                            break
                error = error.__cause__ or error.__context__
        return client.quota_exhausted


# 将字典转化为序列
def dic_to_prompt_list(dic):
    text = ""
    if dic is None:
        return []
    for key, value in dic.items():
        text += f"{key}: {value}\n"
    messages = [{"role": "system", "content": [{"type": "text", "text": text}]}]
    return messages
