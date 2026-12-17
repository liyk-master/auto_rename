import logging
import requests
import json
import random
import re
from ipaddress import ip_address
from typing import List, Union, Optional, Dict, Any
from urllib.parse import urlparse
from dataclasses import dataclass, field
from enum import Enum

logger = logging.getLogger(__name__)

# 明确禁止的云元数据/链路本地地址，防止通过可配置的 api_url 读取云凭据。
_BLOCKED_PROVIDER_HOSTS = {
    "100.100.100.200",
    "100.100.200.200",
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.tencentyun.com",
    "fd00:ec2::254",
}


def is_safe_provider_url(url: str) -> bool:
    """校验 LLM Provider URL，阻止明显的 SSRF 目标（只允许 http/https）。"""
    try:
        parsed = urlparse(str(url).strip())
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower().strip("[]")
        if not host or host in _BLOCKED_PROVIDER_HOSTS:
            return False
        if host.endswith(".metadata.google.internal"):
            return False
        try:
            ip = ip_address(host)
            if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
                return False
            if ip.version == 6 and ip.is_reserved:
                return False
        except ValueError:
            # 域名（包括局域网网关域名）允许；但禁止直接以 localhost 访问元数据
            pass
        return True
    except Exception:
        return False


class LoadBalanceStrategy(Enum):
    """负载均衡策略"""

    ROUND_ROBIN = "round_robin"
    RANDOM = "random"
    FAILOVER = "failover"
    WEIGHTED = "weighted"


@dataclass
class LLMProvider:
    """LLM Provider配置"""

    name: str
    api_key: str
    api_url: str
    model: str
    weight: int = 1
    response_format: str = "openai"
    response_path: str = "choices[0].message.content"
    enabled: bool = True
    timeout: int = 30
    max_retries: int = 2
    # 单次请求允许的最大输出 token（推理模型需预留 reasoning 预算）
    max_tokens: int = 4096
    # 响应被截断（finish_reason=length）时，max_tokens 自动翻倍的上限
    max_tokens_cap: int = 16384
    # content 为空时的回退路径（适用于带 reasoning_content 的推理模型）
    reasoning_content_path: str = "choices[0].message.reasoning_content"

    def __post_init__(self):
        # ⚙ api_key 可空：内网/网关类 Provider（如 139 云盘）常不校验 token，
        # 空 key 时 `_call_api` 会自动省略 Authorization 头。此前强制
        # enabled=False 会让空 token 的 Provider 永远无法加载（LLM 兜底失效）。
        if not self.api_key:
            logger.debug(
                f"LLMProvider '{self.name}': api_key 为空，调用时不发送 Authorization 头"
            )


class ResponseParser:
    """响应解析器，支持多种API格式"""

    @staticmethod
    def parse(json_response: dict, path: str) -> Optional[str]:
        """
        使用路径从JSON响应中提取内容

        Args:
            json_response: API返回的JSON响应
            path: JSONPath风格的路径，如 "choices[0].message.content"

        Returns:
            提取的内容字符串，失败返回None
        """
        try:
            # 将路径转换为键列表
            # "choices[0].message.content" -> ["choices", "0", "message", "content"]
            keys = []
            # 先按.分割
            parts = path.split(".")
            for part in parts:
                # 处理数组索引
                if "[" in part:
                    # "choices[0]" -> "choices", "0"
                    match = re.match(r"(\w+)\[(\d+)\]", part)
                    if match:
                        keys.append(match.group(1))
                        keys.append(match.group(2))
                    else:
                        keys.append(part)
                else:
                    keys.append(part)

            # 遍历路径提取值
            result = json_response
            for key in keys:
                if key.isdigit():
                    result = result[int(key)]
                elif isinstance(result, dict):
                    result = result.get(key)
                else:
                    return None
                if result is None:
                    return None

            return str(result).strip() if result else None
        except Exception as e:
            logger.error(f"ResponseParser: Failed to parse path '{path}': {e}")
            return None


class LLMTranslator:
    """
    多Provider LLM翻译器
    支持负载均衡和故障转移
    """

    # 预定义的响应格式模板
    RESPONSE_TEMPLATES = {
        "openai": "choices[0].message.content",
        "ollama": "message.content",
        "anthropic": "content[0].text",
        "deepseek": "choices[0].message.content",
        "zhipu": "choices[0].message.content",
    }

    def __init__(
        self,
        api_key: str = "",
        api_url: str = "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        model: str = "GLM-4.5-Flash",
        providers: Optional[List[Dict[str, Any]]] = None,
        strategy: str = "round_robin",
        config: Optional[Dict] = None,
    ):
        """
        初始化LLM翻译器

        Args:
            api_key: 单Provider时的API密钥（兼容旧配置）
            api_url: 单Provider时的API URL
            model: 单Provider时的模型名称
            providers: 多Provider配置列表
            strategy: 负载均衡策略 (round_robin/random/failover/weighted)
            config: 完整配置对象（用于提取providers配置）
        """
        self.providers: List[LLMProvider] = []
        self.strategy = LoadBalanceStrategy(strategy)
        self._current_index = 0  # 用于round_robin
        self._enabled = False

        # 优先使用providers配置
        if providers:
            self._init_providers(providers)
        elif config and isinstance(config, dict):
            # 从config中提取providers配置
            llm_config = config.get("llm_translation", {})
            provider_configs = llm_config.get("providers", [])
            if provider_configs:
                self._init_providers(provider_configs)
                strategy_config = llm_config.get("strategy", "round_robin")
                self.strategy = LoadBalanceStrategy(strategy_config)
            elif llm_config.get("api_key") or api_key:
                # 兼容旧的单Provider配置
                self._init_single_provider(
                    api_key or llm_config.get("api_key", ""),
                    api_url or llm_config.get("api_url", api_url),
                    model or llm_config.get("model", model),
                )
        elif api_key:
            # 兼容旧的单Provider初始化方式
            self._init_single_provider(api_key, api_url, model)

        # 检查是否有可用的Provider
        self._enabled = any(p.enabled for p in self.providers)

        if self._enabled:
            logger.info(
                f"LLMTranslator: 已初始化 {len(self.providers)} 个Provider, 策略={self.strategy.value}"
            )
        else:
            logger.warning("LLMTranslator: 没有可用的Provider")

    def _init_providers(self, provider_configs: List[Dict[str, Any]]):
        """初始化多个Provider"""
        for i, cfg in enumerate(provider_configs):
            # 处理response_format，自动填充response_path
            response_format = cfg.get("response_format", "openai")
            response_path = cfg.get("response_path")

            if not response_path and response_format in self.RESPONSE_TEMPLATES:
                response_path = self.RESPONSE_TEMPLATES[response_format]
            elif not response_path:
                response_path = "choices[0].message.content"

            provider = LLMProvider(
                name=cfg.get("name", f"provider_{i}"),
                api_key=cfg.get("api_key", ""),
                api_url=cfg.get("api_url", ""),
                model=cfg.get("model", ""),
                weight=cfg.get("weight", 1),
                response_format=response_format,
                response_path=response_path,
                enabled=cfg.get("enabled", True),
                timeout=cfg.get("timeout", 30),
                max_retries=cfg.get("max_retries", 2),
                max_tokens=cfg.get("max_tokens", 4096),
                max_tokens_cap=cfg.get("max_tokens_cap", 16384),
                reasoning_content_path=cfg.get(
                    "reasoning_content_path", "choices[0].message.reasoning_content"
                ),
            )

            # ⚙ api_key 可空：内网/网关类 Provider（如 139 云盘）常不校验
            # token，空 key 时 `_call_api` 会自动省略 Authorization 头。
            # 此前要求 api_key 非空才加载，空 token 的 Provider 会被静默过滤
            # （`_enabled=False`），LLM 兜底完全不工作。
            if provider.enabled and provider.api_url:
                self.providers.append(provider)
                logger.debug(
                    f"LLMTranslator: 添加Provider '{provider.name}' (model={provider.model})"
                )
            else:
                logger.debug(
                    f"LLMTranslator: 跳过Provider '{provider.name}' (enabled={provider.enabled})"
                )

    def _init_single_provider(self, api_key: str, api_url: str, model: str):
        """初始化单个Provider（兼容旧配置）"""
        provider = LLMProvider(
            name="default",
            api_key=api_key,
            api_url=api_url,
            model=model,
            max_tokens=4096,
            max_tokens_cap=16384,
        )
        self.providers.append(provider)
        logger.info(f"LLMTranslator: 使用单Provider配置 (model={model})")

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _select_provider(self) -> Optional[LLMProvider]:
        """根据负载均衡策略选择Provider"""
        available_providers = [p for p in self.providers if p.enabled]
        if not available_providers:
            return None

        if self.strategy == LoadBalanceStrategy.ROUND_ROBIN:
            provider = available_providers[
                self._current_index % len(available_providers)
            ]
            self._current_index += 1
            return provider

        elif self.strategy == LoadBalanceStrategy.RANDOM:
            return random.choice(available_providers)

        elif self.strategy == LoadBalanceStrategy.FAILOVER:
            # 总是返回第一个可用的Provider，失败时调用_next_provider
            return available_providers[0]

        elif self.strategy == LoadBalanceStrategy.WEIGHTED:
            # 根据权重随机选择
            total_weight = sum(p.weight for p in available_providers)
            r = random.uniform(0, total_weight)
            cumulative = 0
            for provider in available_providers:
                cumulative += provider.weight
                if r <= cumulative:
                    return provider
            return available_providers[-1]

        return available_providers[0]

    def _call_api(
        self,
        provider: LLMProvider,
        messages: List[Dict],
        temperature: float = 0.6,
        top_p: float = 0.95,
    ) -> Optional[str]:
        """
        调用单个Provider的API

        Args:
            provider: Provider配置
            messages: 消息列表
            temperature: 温度参数
            top_p: top_p参数

        Returns:
            API响应内容，失败返回None
        """
        headers = {
            "Content-Type": "application/json",
        }
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"

        # 推理模型（带 reasoning_content）需要更大的 token 预算，
        # 否则会先耗尽在「思考」阶段，导致 content 为空（finish_reason=length）。
        current_max_tokens = provider.max_tokens
        # 普通请求失败（超时/HTTP错误/格式异常）按 max_retries 重试；
        # 截断（finish_reason=length）走独立的 max_tokens 升级，不消耗重试次数。
        normal_failures = 0
        attempt = 0

        if not is_safe_provider_url(provider.api_url):
            logger.warning(
                f"LLMTranslator: Provider '{provider.name}' 的 API URL 被安全策略拒绝"
            )
            return None

        while normal_failures < provider.max_retries:
            attempt += 1
            payload = {
                "model": provider.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": current_max_tokens,
                "stream": False,
            }

            if top_p is not None:
                payload["top_p"] = top_p

            # 对于低温度参数的调用（通常是 JSON 解析），启用 response_format
            if temperature <= 0.3:
                payload["response_format"] = {"type": "json_object"}

            try:
                logger.debug(
                    f"LLMTranslator: 调用Provider '{provider.name}' "
                    f"(attempt={attempt}, max_tokens={current_max_tokens})"
                )
                response = requests.post(
                    provider.api_url,
                    headers=headers,
                    json=payload,
                    timeout=provider.timeout,
                    allow_redirects=False,
                )
                status_code = getattr(response, "status_code", 200)
                if isinstance(status_code, int) and status_code >= 300:
                    raise requests.exceptions.RequestException(
                        f"Provider 返回异常状态码 {status_code}（不跟随重定向）"
                    )
                response.raise_for_status()

                result = response.json()
                logger.debug(f"LLMTranslator: result '{result}'")

                # 提取 finish_reason，用于区分「截断」与「格式异常」
                finish_reason = None
                choices = result.get("choices") if isinstance(result, dict) else None
                if isinstance(choices, list) and choices:
                    finish_reason = choices[0].get("finish_reason")

                content = ResponseParser.parse(result, provider.response_path)

                if content:
                    logger.debug(f"LLMTranslator: Provider '{provider.name}' 返回成功")
                    return content

                # content 为空：先判断是否为 token 截断导致
                if finish_reason == "length":
                    logger.warning(
                        f"LLMTranslator: Provider '{provider.name}' 响应被截断 "
                        f"(finish_reason=length, max_tokens={current_max_tokens})，"
                        f"尝试增大 max_tokens 重试"
                    )
                    next_max = min(current_max_tokens * 2, provider.max_tokens_cap)
                    if next_max > current_max_tokens:
                        current_max_tokens = next_max
                        continue
                    logger.warning(
                        f"LLMTranslator: Provider '{provider.name}' 已达到 max_tokens 上限 "
                        f"({provider.max_tokens_cap})，无法继续重试"
                    )
                    return None

                # content 为空但存在 reasoning_content（推理模型），尝试回退
                fallback = ResponseParser.parse(result, provider.reasoning_content_path)
                if fallback:
                    logger.debug(
                        f"LLMTranslator: Provider '{provider.name}' "
                        f"从 reasoning_content 回退取内容"
                    )
                    return fallback

                logger.warning(
                    f"LLMTranslator: Provider '{provider.name}' 返回格式异常: {result}"
                )
                normal_failures += 1

            except requests.exceptions.Timeout:
                logger.warning(
                    f"LLMTranslator: Provider '{provider.name}' 超时 (attempt={attempt})"
                )
                normal_failures += 1
            except requests.exceptions.RequestException as e:
                logger.warning(
                    f"LLMTranslator: Provider '{provider.name}' 请求失败: {e}"
                )
                normal_failures += 1
            except Exception as e:
                logger.error(f"LLMTranslator: Provider '{provider.name}' 未知错误: {e}")
                normal_failures += 1

        return None

    def _call_with_failover(
        self,
        messages: List[Dict],
        temperature: float = 0.6,
        top_p: float = 0.95,
    ) -> Optional[str]:
        """
        根据策略调用API

        - round_robin/random/weighted：负载均衡模式，只尝试一个 provider
        - failover：故障转移模式，第一个失败才尝试下一个
        """
        # 负载均衡模式：只尝试一个 provider
        if self.strategy != LoadBalanceStrategy.FAILOVER:
            provider = self._select_provider()
            if provider:
                content = self._call_api(provider, messages, temperature, top_p)
                if content:
                    return content
            logger.error("LLMTranslator: Provider 调用失败")
            return None

        # 故障转移模式：尝试所有 provider 直到成功
        tried_providers = set()

        for _ in range(len(self.providers)):
            provider = self._select_provider()
            if not provider or provider.name in tried_providers:
                continue

            tried_providers.add(provider.name)
            content = self._call_api(provider, messages, temperature, top_p)

            if content:
                return content

        logger.error("LLMTranslator: 所有Provider都失败")
        return None

    def ask(self, prompt: str, temperature: float = 0.3) -> Optional[str]:
        """通用单轮对话（复用负载均衡/故障转移），返回原始文本。

        供规则学习等非 JSON 场景使用；调用方自行解析/验证返回内容。
        """
        if not self._enabled:
            return None
        messages = [{"role": "user", "content": prompt}]
        return self._call_with_failover(messages, temperature=temperature)

    def translate_video_name(
        self, text: Union[str, List[str]], target_language: str = "Chinese"
    ) -> Union[str, List[str], None]:
        """
        翻译视频名称

        Args:
            text: 单个视频名或视频名列表（最多3个）
            target_language: 目标语言 (Chinese, English)

        Returns:
            翻译后的字符串或列表，失败返回None
        """
        if not self._enabled:
            return None

        texts = [text] if isinstance(text, str) else text
        if not texts:
            return None

        if len(texts) > 3:
            logger.warning("LLMTranslator: 批量翻译超过3个，截断")
            texts = texts[:3]

        target_lang_str = (
            "中文名" if target_language.lower() in ["chinese", "zh", "cn"] else "英文名"
        )
        content = "\n".join(
            [f"{t}（这是一个视频名，请直接翻译成{target_lang_str}返回）" for t in texts]
        )

        messages = [
            {"role": "system", "content": "你是一个视频名翻译专家。"},
            {"role": "user", "content": content},
        ]

        logger.info(f"LLMTranslator: 翻译 {len(texts)} 个视频名...")
        translated_content = self._call_with_failover(
            messages, temperature=0.6, top_p=0.95
        )

        if not translated_content:
            return None

        translated_lines = [
            line.strip() for line in translated_content.split("\n") if line.strip()
        ]

        if isinstance(text, str):
            return translated_lines[0] if translated_lines else translated_content
        return translated_lines

    def _extract_json(self, content: str) -> Optional[str]:
        """
        从响应内容中提取 JSON 字符串

        支持多种格式：
        1. 纯 JSON 对象
        2. markdown 代码块包裹的 JSON
        3. 包含额外文字的 JSON
        """
        if not content:
            return None

        content = content.strip()

        # 1. 尝试直接解析（纯 JSON）
        if content.startswith("{") and content.endswith("}"):
            return content

        # 2. 提取 markdown 代码块中的内容
        json_block_match = re.search(r"```(?:json)?\s*\n?([\s\S]*?)\n?```", content)
        if json_block_match:
            return json_block_match.group(1).strip()

        # 3. 清理 markdown 标记后查找 JSON 对象
        cleaned = content.replace("```json", "").replace("```", "").strip()
        if cleaned.startswith("{") and cleaned.endswith("}"):
            return cleaned

        # 4. 从内容中提取第一个完整的 JSON 对象
        json_start = content.find("{")
        json_end = content.rfind("}")
        if json_start != -1 and json_end != -1 and json_end > json_start:
            return content[json_start : json_end + 1]

        return None

    def parse_filename(self, filename: str) -> Optional[dict]:
        """
        使用LLM解析视频文件名，提取元数据

        Args:
            filename: 视频文件名

        Returns:
            包含元数据的字典，失败返回None
        """
        if not self._enabled:
            return None

        prompt = f"""分析文件名并提取元数据，仅返回 JSON，不要任何 markdown 格式或解释文字。

文件名: {filename}

返回格式示例:
// TV 示例
{{"show_name":"剧名","tmdb_corrected_title":null,"season":1,"episode":2,"year":2023,"release_group":"发布组","media_type":"tv","original_language":"en"}}
// Movie 示例
{{"show_name":"电影名","tmdb_corrected_title":null,"season":null,"episode":null,"year":2023,"release_group":"发布组","media_type":"movie","original_language":"en"}}

提取规则:
- show_name: 纯剧名，不含 S/E、年份、分辨率、发布组
  * 注意：剧名可能使用特殊字符防和谐，如"追·恶""追•恶"应识别为"追恶"
  * 常见防和谐字符：· • _ - 空格等，需还原为正常剧名
- tmdb_corrected_title: 如果文件名中的剧名与 TheMovieDB 官方收录名不一致，返回 TMDB 官方名；一致则返回 null
  * 例如：文件名"香港奇案之银行大劫案" → TMDB 官名为"香港奇案之表行大劫案"
  * 不知道 TMDB 官方名时返回 null，不要随意猜测
- season/episode: 数字或 null
- year: 四位年份数字或 null
- release_group: 发布组名或 null
- media_type: tv/movie
- original_language: 语言代码或 null

仅返回 JSON 对象，无其他内容。"""

        messages = [{"role": "user", "content": prompt}]

        logger.info(f"LLMTranslator: 解析文件名: {filename}")
        content = self._call_with_failover(messages, temperature=0.3)

        if not content:
            return None

        # 提取 JSON 字符串
        json_str = self._extract_json(content)
        if not json_str:
            logger.error(f"LLMTranslator: 无法从响应中提取 JSON")
            logger.debug(f"原始响应: {content}")
            return None

        try:
            metadata = json.loads(json_str)

            # 确保所有字段存在
            required_fields = [
                "show_name",
                "season",
                "episode",
                "year",
                "release_group",
                "media_type",
                "original_language",
            ]
            for field in required_fields:
                if field not in metadata:
                    metadata[field] = None

            logger.info(
                f"LLMTranslator: 解析成功: show_name={metadata.get('show_name')}, episode={metadata.get('episode')}"
            )
            return metadata

        except json.JSONDecodeError as e:
            logger.error(f"LLMTranslator: JSON解析失败: {e}")
            logger.debug(f"提取的 JSON: {json_str}")
            return None
