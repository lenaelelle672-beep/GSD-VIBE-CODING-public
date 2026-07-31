import tiktoken
import requests
import subprocess
import asyncio
import logging
import os
import time
import fcntl
from contextlib import contextmanager
import hashlib
import hmac
import base64
import re
import json
from typing import List, Tuple, Optional

# [P0-1.1] 从 .env 文件加载环境变量（安全密钥外部化）
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), '../../.env'))
except ImportError:
    pass

class LLMRouter:
    """
    [V82 GSD × 智谱 GLM Coding Plan 路由引擎]
    全量使用智谱 Coding Plan 模型，云端稳定可靠。
    - 按 Agent 角色智能路由至最优 GLM 模型
    - 5 次重试机制应对高峰期波动
    - 熔断器模式 + 成本追踪
    """

    AGENT_MODEL_MAP = {
        "planner": "glm-5.1",
        "builder": "glm-5.1",
        "evaluator": "glm-5-turbo",
        "localizer": "local-lm",
        "test_writer": "glm-5-turbo",
        "investigator": "glm-5.1",
        "swarm": "glm-5-turbo",
        "orchestrator": "glm-5-turbo",
        "context_optimizer": "glm-5-turbo",
        "format_reshape": "glm-z1-airx",
        "final_reviewer": "glm-5.1",
    }

    FALLBACK_MODELS = ["glm-5-turbo", "glm-4.7", "glm-4.5-air"]
    ZAI_CODING_PLAN_BASE = "https://api.z.ai/api/coding/paas/v4"
    GENERAL_API_BASE = "https://open.bigmodel.cn/api/coding/paas/v4"
    _GLOBAL_PROVIDER_CIRCUIT_BREAKER = {}
    _GLOBAL_PROVIDER_CIRCUIT_LOCK = __import__('threading').Lock()
    _GLOBAL_PROVIDER_LOCKS_BASE = '/tmp/gsd_provider_locks'
    _GLOBAL_PROVIDER_RATE_LIMIT = {}

    @contextmanager
    def _provider_lock(self, provider: str):
        thread_lock = self._provider_request_lock(provider)
        lock_file = None
        safe_provider = re.sub(r"[^A-Za-z0-9_.-]", "_", provider or "unknown")
        with thread_lock:
            os.makedirs(self.__class__._GLOBAL_PROVIDER_LOCKS_BASE, exist_ok=True)
            path = os.path.join(self.__class__._GLOBAL_PROVIDER_LOCKS_BASE, f"{safe_provider}.lock")
            lock_file = open(path, "a+")
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)
                finally:
                    lock_file.close()
    _GLOBAL_PROVIDER_REQUEST_LOCKS = {}
    _GLOBAL_PROVIDER_REQUEST_LOCKS_LOCK = __import__('threading').Lock()

    def __init__(self,
                 base_urls=None,
                 models=None,
                 api_keys=None):
        self.general_api_base = os.environ.get(
            "LLM_API_BASE", self.__class__.GENERAL_API_BASE
        ).rstrip("/")
        self.base_urls = base_urls or [
            self.__class__.ZAI_CODING_PLAN_BASE,
            self.general_api_base,
        ]

        self.primary_model = os.environ.get("LLM_MODEL", "glm-5.1")
        self.kimi_model = os.environ.get("KIMI_MODEL", "kimi-k2.6")
        # [P0-1.1] 密钥纯环境变量读取，不再硬编码默认值
        self.api_keys = api_keys or {
            "zai-coding-plan": os.environ.get("ZAI_CODING_PLAN_API_KEY", "") or os.environ.get("LLM_CODING_PLAN_KEY", ""),
            "minimax": os.environ.get("MINIMAX_API_KEY", ""),
            "moonshot": os.environ.get("KIMI_API_KEY", ""),
            "bigmodel.cn": os.environ.get("LLM_API_KEY", ""),
            "openrouter.ai": os.environ.get("OPENROUTER_API_KEY", "")
        }
        if not any(self.api_keys.values()):
            logging.getLogger("VibeClient").warning("⚠️ 未配置任何 API 密钥！请检查 .env 文件。")

        self._current_role = None

        self.logger = logging.getLogger("VibeClient")

        # Preload the tokenizer used for usage estimates.
        try:
            self.tokenizer = tiktoken.get_encoding("cl100k_base")
        except (ImportError, Exception) as _e:
            self.logger.debug(f"tiktoken 初始化跳过: {_e}")
            self.tokenizer = None

        self.tpm_limit = 30000
        self.cloud_verify_attempts = int(os.environ.get("GSD_CLOUD_VERIFY_ATTEMPTS", "1"))
        self.cloud_generate_attempts = int(os.environ.get("GSD_CLOUD_GENERATE_ATTEMPTS", "1"))
        self.cloud_min_interval_seconds = float(os.environ.get("GSD_CLOUD_MIN_INTERVAL_SECONDS", "6"))
        self.default_cloud_rpm = int(os.environ.get("GSD_DEFAULT_CLOUD_RPM", "6"))

        # [P3-4.3] 成本追踪器
        self.session_usage = {
            "total_prompt_tokens": 0, "total_completion_tokens": 0,
            "total_tokens": 0, "api_calls": 0, "api_errors": 0,
            "models_used": {}
        }
        # [P4-5.1] 熔断器状态表
        self._circuit_breaker = {}
        # Provider-level breaker is shared by every router instance in this process.
        self._provider_circuit_breaker = self.__class__._GLOBAL_PROVIDER_CIRCUIT_BREAKER
        # [P1-5] 全局熔断计数器：连续 N 次云端失败后直接降级到本地
        self._global_consecutive_failures = 0
        self._GLOBAL_CIRCUIT_THRESHOLD = 5

    def set_role(self, role: str):
        self._current_role = role

    def get_model_for_role(self, role: str = None) -> str:
        role = role or self._current_role or "orchestrator"
        model = self.AGENT_MODEL_MAP.get(role, self.primary_model)
        self.logger.info(f"🎯 [角色路由] {role} → {model}")
        return model

    def _generate_jwt_token(self) -> str:
        """为智谱 API 生成 JWT 签名 Token。"""
        kid, secret = self.api_keys["bigmodel.cn"].split(".")

        def b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b'=').decode()

        header = json.dumps({"alg": "HS256", "sign_type": "SIGN"}, separators=(',', ':')).encode()
        now_ms = int(round(time.time() * 1000))
        payload = json.dumps({
            "api_key": kid,
            "exp": now_ms + 3600000,
            "timestamp": now_ms
        }, separators=(',', ':')).encode()

        h = b64url(header)
        p = b64url(payload)
        sig = hmac.new(secret.encode('utf-8'), f"{h}.{p}".encode(), hashlib.sha256).digest()
        return f"{h}.{p}.{b64url(sig)}"

    def _get_auth_and_base(self, model: str) -> Tuple[str, dict]:
        # 本地 LM Studio 兜底路由（云端全线崩溃时降级）
        if model == "local-lm" or model.startswith("local"):
            base_url = "http://127.0.0.1:1234/v1"
            headers = {"Content-Type": "application/json"}
            return f"{base_url}/chat/completions", headers

        if "glm" in model.lower() or "z1" in model.lower():
            zai_key = self.api_keys.get("zai-coding-plan", "")
            if zai_key:
                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {zai_key}"
                }
                return f"{self.__class__.ZAI_CODING_PLAN_BASE}/chat/completions", headers
            base_url = self.general_api_base
            token = self._generate_jwt_token()
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}"
            }
            return f"{base_url}/chat/completions", headers

        # MiniMax OpenAI-compatible endpoint. Custom endpoints require an
        # explicit environment override so prompts are never routed through an
        # undisclosed intermediary by default.
        if "MiniMax" in model or "minimax" in model.lower():
            base_url = os.environ.get("MINIMAX_API_BASE", "https://api.minimax.io/v1").rstrip("/")
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_keys.get('minimax', '')}"
            }
            return f"{base_url}/chat/completions", headers

        if model == self.kimi_model or "kimi" in model.lower() or "moonshot" in model.lower():
            base_url = os.environ.get("KIMI_API_BASE", "https://api.moonshot.cn/v1")
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_keys.get('moonshot', '')}"
            }
            return f"{base_url}/chat/completions", headers

        # [V73] 路由优先级调整：任何带有 / 或者是 :free 的模型，优先判定为 OpenRouter 的全网资源
        if "/" in model or "free" in model.lower():
            base_url = "https://openrouter.ai/api/v1"
            headers = {
                "Authorization": f"Bearer {self.api_keys['openrouter.ai']}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/lenaelelle672-beep/GSD-VIBE-CODING-public",
                "X-Title": "GSD Vibe Coding"
            }
            return f"{base_url}/chat/completions", headers

        base_url = self.base_urls[0]
        token = self._generate_jwt_token() if "bigmodel.cn" in base_url else self.api_keys.get("bigmodel.cn")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}"
        }
        return f"{base_url}/chat/completions", headers

    def _call_api(self, url: str, headers: dict, payload: dict, timeout: int = 300) -> dict:
        payload["stream"] = True
        connect_timeout, read_timeout = 10, max(timeout, 120)
        resp = requests.post(url, headers=headers, json=payload, timeout=(connect_timeout, read_timeout), proxies={"http": None, "https": None}, stream=True)
        if resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After")
            raise requests.exceptions.HTTPError(f"429 Too Many Requests | Retry-After: {retry_after}", response=resp)
        if resp.status_code != 200:
            resp.raise_for_status()
        content_chunks = []
        reasoning_chunks = []
        tool_calls_map = {}
        usage_info = {}
        model_name = ""
        finish_reason = ""
        last_activity = __import__('time').time()
        import json as _json
        for line in resp.iter_lines(decode_unicode=True):
            if not line:
                continue
            if line.startswith("data: "):
                data_str = line[6:]
                if data_str.strip() == "[DONE]":
                    break
                try:
                    chunk = _json.loads(data_str)
                    if not model_name and chunk.get("model"):
                        model_name = chunk["model"]
                    choice = chunk.get("choices", [{}])[0]
                    delta = choice.get("delta", {})
                    fr = choice.get("finish_reason")
                    if fr:
                        finish_reason = fr
                    if delta.get("content"):
                        content_chunks.append(delta["content"])
                        last_activity = __import__('time').time()
                    if delta.get("reasoning_content"):
                        reasoning_chunks.append(delta["reasoning_content"])
                        last_activity = __import__('time').time()
                    for tc in delta.get("tool_calls", []):
                        idx = tc.get("index", 0)
                        if idx not in tool_calls_map:
                            tool_calls_map[idx] = {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                        if tc.get("id"):
                            tool_calls_map[idx]["id"] = tc["id"]
                        if tc.get("type"):
                            tool_calls_map[idx]["type"] = tc["type"]
                        fn = tc.get("function", {})
                        if fn.get("name"):
                            tool_calls_map[idx]["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            tool_calls_map[idx]["function"]["arguments"] += fn["arguments"]
                        last_activity = __import__('time').time()
                    chunk_usage = chunk.get("usage", {})
                    if chunk_usage:
                        usage_info = chunk_usage
                except Exception:
                    continue
            if __import__('time').time() - last_activity > timeout:
                raise TimeoutError(f"Stream inactive for {timeout}s")
        full_content = "".join(content_chunks)
        full_reasoning = "".join(reasoning_chunks)
        message = {"content": full_content, "role": "assistant", "reasoning_content": full_reasoning}
        if tool_calls_map:
            message["tool_calls"] = [tool_calls_map[i] for i in sorted(tool_calls_map.keys())]
        return {
            "choices": [{"message": message, "finish_reason": finish_reason or "stop"}],
            "model": model_name,
            "usage": usage_info,
        }

    def _get_fallback_pool(self) -> list:
        """智谱 Coding Plan 备用模型梯队"""
        pool = [m for m in self.FALLBACK_MODELS if m != self.primary_model]
        self.logger.info(f"📡 智谱 Coding Plan 备用梯队: {pool}")
        return pool

    def _estimate_tokens(self, messages: list) -> int:
        if not self.tokenizer: return len(str(messages)) // 4
        num_tokens = 0
        for message in messages:
            num_tokens += 4
            for key, value in message.items():
                num_tokens += len(self.tokenizer.encode(str(value)))
        return num_tokens

    def _prune_messages(self, messages: list, limit: int) -> list:
        current_tokens = self._estimate_tokens(messages)
        if current_tokens <= limit: return messages
        if len(messages) <= 2: return messages
        system_msg, user_msg = messages[0], messages[-1]
        mid_history = messages[1:-1]
        while self._estimate_tokens([system_msg] + mid_history + [user_msg]) > limit and mid_history:
            mid_history = mid_history[1:]
        return [system_msg] + mid_history + [user_msg]

    def _build_messages(self, prompt: str, system_prompt: str, enable_reasoning: bool) -> list:
        if enable_reasoning:
            system_prompt = "<|think|>\n【SYSTEM INSTRUCTION: DEEP REASONING VERIFICATION MANDATED】\n" + (system_prompt or "")
        messages = []
        if system_prompt: messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        return messages

    def _extract_content(self, result: dict) -> str:
        message = result.get('choices', [{}])[0].get('message', {})

        # ── Layer 1: Tool Calling 结构化提取（100% 精确） ──
        tool_calls = message.get('tool_calls', [])
        if tool_calls and len(tool_calls) > 0:
            tool_args = tool_calls[0].get('function', {}).get('arguments')
            if tool_args:
                usage = result.get('usage', {})
                if usage: self.logger.info(f"📊 [Layer1 Tool Call ✓]: {usage.get('total_tokens', 0)} tokens")
                return tool_args

        content = message.get('content', '') or message.get('reasoning_content', '')
        usage = result.get('usage', {})
        if usage:
            self.logger.info(f"📊 Token: prompt={usage.get('prompt_tokens', 0)}, total={usage.get('total_tokens', 0)}")

        # ── Layer 2: 本地模型 JSON 提取/修复 ──
        if content and self._looks_like_structured(content):
            repaired = self._local_json_extract(content)
            if repaired:
                self.logger.info(f"🛡️ [Layer2 本地JSON修复 ✓]: {len(repaired)} chars")
                return repaired

        # ── Layer 3: 正则兜底（确定性保底） ──
        if content:
            regex_result = self._regex_json_extract(content)
            if regex_result:
                self.logger.info(f"🔧 [Layer3 正则兜底 ✓]: {len(regex_result)} chars")
                return regex_result

        return content

    def _looks_like_structured(self, text: str) -> bool:
        indicators = ['{', '[', '"files"', '"path"', '"file_path"', '```json', '```']
        hits = sum(1 for ind in indicators if ind in text)
        return hits >= 2

    def _local_json_extract(self, raw_text: str) -> Optional[str]:
        try:
            local_url = "http://127.0.0.1:1234/v1/chat/completions"
            extract_prompt = (
                "从以下文本中提取结构化 JSON 数据。\n"
                "规则：\n"
                "1. 只返回纯 JSON，不要任何解释、标注或 markdown\n"
                "2. 如果文本包含文件路径列表，输出 {\"files\": [\"...\"]}\n"
                "3. 如果文本包含键值对，保持原有结构\n"
                "4. 如果无法提取有效 JSON，返回空字符串\n\n"
                f"【原始文本】\n{raw_text[:4000]}"
            )
            payload = {
                "model": self.LOCAL_MODEL_PRIORITY[0],
                "messages": [
                    {"role": "system", "content": "你是 JSON 提取器。只输出纯 JSON，不输出任何其他内容。"},
                    {"role": "user", "content": extract_prompt}
                ],
                "stream": False,
                "temperature": 0.05,
                "max_tokens": 4096,
            }
            acquired = self._local_lm_lock.acquire(timeout=60)
            if not acquired:
                return None
            try:
                resp = requests.post(
                    local_url, headers={"Content-Type": "application/json"},
                    json=payload, timeout=60, proxies={"http": None, "https": None}
                )
            finally:
                self._local_lm_lock.release()
            resp.raise_for_status()
            candidate = resp.json().get('choices', [{}])[0].get('message', {}).get('content', '').strip()
            if not candidate:
                return None
            if candidate.startswith("```"):
                candidate = re.sub(r'^```(?:json)?\s*\n?', '', candidate)
                candidate = re.sub(r'\n?```\s*$', '', candidate)
                candidate = candidate.strip()
            json.loads(candidate)
            self.logger.info(f"📝 [Layer2] 本地 JSON 提取成功 ({len(candidate)} chars)")
            return candidate
        except (json.JSONDecodeError, ValueError):
            self.logger.debug(f"⚠️ [Layer2] 本地提取结果不是有效 JSON，跳过")
            return None
        except Exception as e:
            self.logger.debug(f"⚠️ [Layer2] 本地 JSON 提取失败: {str(e)[:80]}")
            return None

    def _regex_json_extract(self, text: str) -> Optional[str]:
        try:
            fence_match = re.search(r'```(?:json)?\s*\n([\s\S]+?)\n```', text)
            if fence_match:
                candidate = fence_match.group(1).strip()
                json.loads(candidate)
                return candidate

            brace_match = re.search(r'\{[\s\S]*\}', text)
            if brace_match:
                candidate = brace_match.group(0).strip()
                json.loads(candidate)
                return candidate

            bracket_match = re.search(r'\[[\s\S]*\]', text)
            if bracket_match:
                candidate = bracket_match.group(0).strip()
                json.loads(candidate)
                return candidate
        except (json.JSONDecodeError, ValueError):
            pass
        return None

    # ──────────────────────────────────────────────
    # [P4-5.1] 熔断器 (Circuit Breaker) 健康管理
    # ──────────────────────────────────────────────
    def _provider_for_model(self, model: str) -> str:
        model_lower = (model or "").lower()
        if model_lower == "local-lm" or model_lower.startswith("local"):
            return "local"
        if "glm" in model_lower or "z1" in model_lower:
            return "zai-coding-plan" if self.api_keys.get("zai-coding-plan") else "bigmodel.cn"
        if "kimi" in model_lower or "moonshot" in model_lower:
            return "moonshot"
        if "minimax" in model_lower:
            return "minimax"
        if "/" in (model or "") or "free" in model_lower:
            return "openrouter.ai"
        return model or "unknown"

    def _retry_after_seconds(self, exc: Exception) -> int:
        response = getattr(exc, "response", None)
        retry_after = None
        if response is not None:
            retry_after = getattr(response, "headers", {}).get("Retry-After")
        if retry_after is None:
            match = re.search(r"Retry-After:\s*(\d+)", str(exc))
            retry_after = match.group(1) if match else None
        try:
            return max(1, int(retry_after)) if retry_after is not None else 0
        except (TypeError, ValueError):
            return 0

    def _is_provider_healthy(self, model: str) -> bool:
        provider = self._provider_for_model(model)
        if provider == "local":
            return True
        with self.__class__._GLOBAL_PROVIDER_CIRCUIT_LOCK:
            cb = self.__class__._GLOBAL_PROVIDER_CIRCUIT_BREAKER.get(provider, {})
            until = cb.get("until", 0)
            if until > time.time():
                self.logger.info(f"⚡ [Provider熔断器] {provider} 处于熔断状态 (剩余 {int(until-time.time())}s)，跳过 {model}")
                return False
            if cb:
                self.__class__._GLOBAL_PROVIDER_CIRCUIT_BREAKER.pop(provider, None)
        return True

    def _provider_request_lock(self, provider: str):
        with self.__class__._GLOBAL_PROVIDER_REQUEST_LOCKS_LOCK:
            lock = self.__class__._GLOBAL_PROVIDER_REQUEST_LOCKS.get(provider)
            if lock is None:
                lock = __import__('threading').Lock()
                self.__class__._GLOBAL_PROVIDER_REQUEST_LOCKS[provider] = lock
            return lock

    def _provider_rpm_limit(self, provider: str) -> int:
        if provider == "zai-coding-plan":
            return int(os.environ.get("GSD_ZAI_CODING_PLAN_RPM", "8"))
        if provider == "bigmodel.cn":
            return int(os.environ.get("GSD_BIGMODEL_RPM", "3"))
        return self.default_cloud_rpm

    def _wait_for_provider_rate_limit(self, provider: str):
        rpm = max(1, self._provider_rpm_limit(provider))
        min_interval = max(0.0, self.cloud_min_interval_seconds)
        now = time.time()
        state = self.__class__._GLOBAL_PROVIDER_RATE_LIMIT.setdefault(provider, {"last": 0.0, "events": []})
        events = [ts for ts in state.get("events", []) if now - ts < 60]
        wait_for_interval = max(0.0, min_interval - (now - float(state.get("last", 0.0))))
        wait_for_window = 0.0
        if len(events) >= rpm:
            wait_for_window = max(0.0, 60 - (now - events[0]))
        wait_for = max(wait_for_interval, wait_for_window)
        if wait_for > 0:
            self.logger.info(f"⏳ [Provider限速] {provider} 等待 {wait_for:.1f}s (rpm={rpm}, min_interval={min_interval:.1f}s)")
            time.sleep(wait_for)
            now = time.time()
            events = [ts for ts in events if now - ts < 60]
        events.append(now)
        state["events"] = events
        state["last"] = now

    def _call_api_with_provider_guard(self, model: str, url: str, headers: dict, payload: dict, timeout: int = 300):
        provider = self._provider_for_model(model)
        if provider == "local":
            return self._call_api(url=url, headers=headers, payload=payload, timeout=timeout)
        with self._provider_lock(provider):
            if not self._is_provider_healthy(model):
                return None
            self._wait_for_provider_rate_limit(provider)
            try:
                return self._call_api(url=url, headers=headers, payload=payload, timeout=timeout)
            except Exception as exc:
                if "429" in str(exc):
                    self._trip_provider_circuit(model, exc)
                raise

    def _is_model_healthy(self, model: str) -> bool:
        """检查模型是否处于熔断状态。连续 5 次失败且在 10 分钟内 → 熔断。"""
        cb = self._circuit_breaker.get(model, {})
        if cb.get("failures", 0) >= 5:
            elapsed = time.time() - cb.get("last_fail", 0)
            if elapsed < 600:
                self.logger.info(f"⚡ [熔断器] {model} 处于熔断状态 (剩余 {int(600-elapsed)}s)，跳过")
                return False
            else:
                self._circuit_breaker[model] = {"failures": 0, "last_fail": 0}
        return True

    def _record_failure(self, model: str):
        """记录模型失败，更新熔断器状态。"""
        cb = self._circuit_breaker.get(model, {"failures": 0, "last_fail": 0})
        cb["failures"] = cb.get("failures", 0) + 1
        cb["last_fail"] = time.time()
        self._circuit_breaker[model] = cb
        self.session_usage["api_errors"] += 1

    def _record_success(self, model: str, usage: dict):
        """记录成功调用，更新成本追踪和熔断器。"""
        self._circuit_breaker[model] = {"failures": 0, "last_fail": 0}
        with self.__class__._GLOBAL_PROVIDER_CIRCUIT_LOCK:
            self.__class__._GLOBAL_PROVIDER_CIRCUIT_BREAKER.pop(self._provider_for_model(model), None)
        pt = usage.get("prompt_tokens", 0)
        ct = usage.get("completion_tokens", 0)
        tt = usage.get("total_tokens", 0)
        self.session_usage["total_prompt_tokens"] += pt
        self.session_usage["total_completion_tokens"] += ct
        self.session_usage["total_tokens"] += tt
        self.session_usage["api_calls"] += 1
        if model not in self.session_usage["models_used"]:
            self.session_usage["models_used"][model] = {"calls": 0, "tokens": 0}
        self.session_usage["models_used"][model]["calls"] += 1
        self.session_usage["models_used"][model]["tokens"] += tt

    def _trip_circuit(self, model: str):
        """Open the circuit immediately after rate-limit/auth style failures."""
        self._circuit_breaker[model] = {
            "failures": self._GLOBAL_CIRCUIT_THRESHOLD,
            "last_fail": time.time(),
        }

    def _trip_provider_circuit(self, model: str, exc: Exception = None, default_cooldown: int = 600):
        """Open the provider circuit so one GLM 429 does not scan every GLM model."""
        provider = self._provider_for_model(model)
        if provider == "local":
            return
        retry_after = self._retry_after_seconds(exc) if exc else 0
        cooldown = retry_after or default_cooldown
        with self.__class__._GLOBAL_PROVIDER_CIRCUIT_LOCK:
            self.__class__._GLOBAL_PROVIDER_CIRCUIT_BREAKER[provider] = {
                "until": time.time() + cooldown,
                "last_model": model,
                "reason": "rate-limit",
            }
        self.logger.warning(
            f"🚦 [Provider熔断器] {provider} 因 {model} 限流进入冷却 {cooldown}s，"
            "本轮停止同供应商模型 fallback"
        )

    def get_usage_report(self) -> dict:
        """获取本次会话的 LLM 使用报告。"""
        return dict(self.session_usage)

    MINIONS_ROLES = {"builder", "test_writer", "investigator", "orchestrator"}

    _local_lm_lock = __import__('threading').Lock()

    def _smart_compact_prompt(self, prompt: str, budget: int = 3000) -> str:
        if len(prompt) <= budget:
            return prompt
        head_budget = budget // 3
        tail_budget = budget // 3
        head = prompt[:head_budget]
        tail = prompt[-tail_budget:]
        body = prompt[head_budget:-tail_budget]
        sections = re.split(r'\n#{1,3}\s+|\n---\n|\n##\s+', body)
        important = []
        for sec in sections:
            if any(kw in sec[:80] for kw in ['spec', 'Spec', 'SPEC', '目标', '需求', '文件', 'File', 'Controller', 'Service', '接口', 'API']):
                important.append(sec[:200])
            if len(important) >= 3:
                break
        mid = "\n...[COMPACT 核心片段]...\n" + "\n---\n".join(important) if important else ""
        result = head + mid + "\n...[COMPACT]...\n" + tail
        return result[:budget]

    def _local_draft(self, prompt: str, system_prompt: str = "") -> Optional[str]:
        try:
            local_url = "http://127.0.0.1:1234/v1/chat/completions"
            draft_prompt = self._smart_compact_prompt(prompt, budget=60000)
            draft_system = (
                "你是代码生成助手。必须输出且仅输出一个XML工具调用：\n"
                "<read_file path=\"...\" /> 或 <write_file path=\"...\">content</write_file> "
                "或 <replace><file>path</file><old>...</old><new>...</new></replace> "
                "或 <run_cmd cmd=\"...\" /> 或 <grep pattern=\"...\" path=\"...\" /> "
                "或 <done>summary</done>。\n"
                "禁止输出解释文字，直接输出XML。"
            )
            if system_prompt and len(system_prompt) < 800:
                draft_system = system_prompt + "\n\n" + draft_system
            messages = [
                {"role": "system", "content": draft_system},
                {"role": "user", "content": draft_prompt},
            ]
            payload = {
                "model": "gemma-4-26b-a4b-it-claude-opus-distill-v2",
                "messages": messages,
                "stream": False,
                "temperature": 0.3,
                "max_tokens": 16384,
            }
            acquired = self._local_lm_lock.acquire(timeout=90)
            if not acquired:
                self.logger.warning("⚠️ [MINIONS Draft] 本地模型排队超时(90s)，降级纯云端")
                return None
            try:
                resp = requests.post(local_url, headers={"Content-Type": "application/json"},
                                     json=payload, timeout=180, proxies={"http": None, "https": None})
            finally:
                self._local_lm_lock.release()
            resp.raise_for_status()
            content = resp.json().get('choices', [{}])[0].get('message', {}).get('content', '')
            if content and len(content) > 50:
                self.logger.info(f"📝 [MINIONS Draft] 本地草稿生成成功 ({len(content)} chars, prompt压缩 {len(prompt)}→{len(draft_prompt)})")
                return content
            self.logger.warning(f"⚠️ [MINIONS Draft] 本地草稿内容过短 ({len(content)} chars)，跳过")
        except Exception as e:
            self.logger.warning(f"⚠️ [MINIONS Draft] 本地草稿失败: {str(e)[:80]}")
        return None

    def _cloud_verify(self, prompt: str, draft: str, system_prompt: str = "",
                      enable_reasoning: bool = True, tools: list = None, tool_choice: str = None) -> str:
        verify_prompt = (
            "以下是本地模型生成的初版方案/代码。请仔细检查、修正错误、补充遗漏细节后输出最终版本。\n"
            "如果初版已经正确，直接输出即可。不要删除正确的部分，只做必要的修正。\n\n"
            f"【原始任务】\n{prompt}\n\n"
            f"【本地模型初版】\n{draft}"
        )
        messages = self._build_messages(verify_prompt, system_prompt, enable_reasoning)
        messages = self._prune_messages(messages, self.tpm_limit)

        dynamic_pool = self._get_fallback_pool()
        role_model = self.AGENT_MODEL_MAP.get(self._current_role or "builder", self.primary_model)
        verify_models = [role_model, self.primary_model] + dynamic_pool
        model_queue = []
        for m in verify_models:
            if m and m != "local-lm" and m not in model_queue:
                model_queue.append(m)

        for current_model in model_queue:
            if not self._is_model_healthy(current_model) or not self._is_provider_healthy(current_model):
                continue
            max_attempts = max(1, self.cloud_verify_attempts)
            for attempt in range(max_attempts):
                try:
                    url, headers = self._get_auth_and_base(current_model)
                    self.logger.info(f"🔍 [MINIONS Verify] 云端验证 [{current_model}] (Attempt {attempt+1}/{max_attempts})")
                    payload = {"model": current_model, "messages": messages, "stream": True, "temperature": 0.2}
                    if tools:
                        payload["tools"] = tools
                    if tool_choice:
                        payload["tool_choice"] = tool_choice
                    result = self._call_api_with_provider_guard(current_model, url=url, headers=headers, payload=payload, timeout=300)
                    content = self._extract_content(result)
                    if content:
                        self._record_success(current_model, result.get("usage", {}))
                        self._global_consecutive_failures = 0
                        self.logger.info(f"✅ [MINIONS Verify] 云端验证完成 ({len(content)} chars)")
                        return content
                    self.logger.warning(f"⚠️ [MINIONS Verify] {current_model} 返回空内容，快速切换")
                    self._record_failure(current_model)
                    break
                except Exception as e:
                    self.logger.error(f"⚠️ [MINIONS Verify] {current_model} 失败: {str(e)[:80]}")
                    self._record_failure(current_model)
                    self._global_consecutive_failures += 1
                    e_str = str(e)
                    if "429" in e_str:
                        self._trip_circuit(current_model)
                        self._trip_provider_circuit(current_model, e)
                        return None
                    if "401" in e_str or "403" in e_str:
                        self._trip_circuit(current_model)
                    break
        return None

    _FAST_TRACK_PATTERNS = (
        '.test.', '.spec.', 'Test.', 'Spec.',
        '.module.css', '.css',
        'routes.ts', 'router.ts', 'index.ts',
        'conftest.py',
        'read_file', 'read_outline', '<grep', '<find', '<ls',
        'DTO.java', 'dto/', 'config/', 'constant/',
        '.properties', '.yml', '.yaml', '.json', '.xml',
    )

    _FORCE_CLOUD_PATTERNS = (
    )

    def _minions_generate(self, prompt: str, system_prompt: str = "",
                          enable_reasoning: bool = True, tools: list = None, tool_choice: str = None) -> Optional[str]:
        role = self._current_role or ""
        if role not in self.MINIONS_ROLES:
            return None

        fast_track = any(pat in prompt for pat in self._FAST_TRACK_PATTERNS) and role != "builder"
        force_cloud = any(pat in prompt for pat in self._FORCE_CLOUD_PATTERNS)
        if fast_track and not force_cloud:
            self.logger.info(f"⚡ [MINIONS 快速通道] 检测到简单文件，跳过云端Verify")
        else:
            self.logger.info(f"🔄 [MINIONS] 启动双推理: 本地Draft → 云端Verify (role={role})")

        draft = self._local_draft(prompt, system_prompt)
        if not draft:
            self.logger.info(f"📝 [MINIONS] 本地草稿为空，降级到纯云端")
            return None
        if fast_track:
            self.logger.info(f"⚡ [MINIONS 快速通道] 本地草稿直接输出 ({len(draft)} chars)，省去云端等待")
            return draft
        verified = self._cloud_verify(prompt, draft, system_prompt, enable_reasoning, tools, tool_choice)
        if not verified:
            self.logger.info(f"📝 [MINIONS] 云端验证失败，使用本地草稿作为输出")
            return draft
        return verified

    def _sync_generate(self, prompt: str, system_prompt: str = "", enable_reasoning: bool = True, tools: list = None, tool_choice: str = None) -> str:
        minions_result = self._minions_generate(prompt, system_prompt, enable_reasoning, tools, tool_choice)
        if minions_result:
            return minions_result

        messages = self._build_messages(prompt, system_prompt, enable_reasoning)
        estimated = self._estimate_tokens(messages)
        self.logger.info(f"📏 Token 预估: {estimated} tokens (裁剪上限: {self.tpm_limit})")
        messages = self._prune_messages(messages, self.tpm_limit)
        pruned = self._estimate_tokens(messages)
        if pruned < estimated:
            self.logger.info(f"✂️ 裁剪生效: {estimated} → {pruned} tokens")

        dynamic_pool = self._get_fallback_pool()
        role_model = self.get_model_for_role() if self._current_role else None
        model_queue = []
        if role_model:
            model_queue.append(role_model)
        model_queue.extend(dynamic_pool)
        model_queue.append(self.primary_model)
        seen = set()
        deduped = []
        for m in model_queue:
            if m not in seen:
                seen.add(m)
                deduped.append(m)
        model_queue = deduped
        for current_model in model_queue:
            if not self._is_model_healthy(current_model) or not self._is_provider_healthy(current_model):
                continue
            max_attempts = max(1, self.cloud_generate_attempts)
            for attempt in range(max_attempts):
                try:
                    url, headers = self._get_auth_and_base(current_model)
                    self.logger.info(f"⚡ VibeDrive: 发射至 [{current_model}] (Attempt {attempt+1}/{max_attempts})")
                    payload = {"model": current_model, "messages": messages, "stream": True, "temperature": 0.3}
                    if tools: payload["tools"] = tools
                    if tool_choice: payload["tool_choice"] = tool_choice

                    api_timeout = 600 if "5.1" in current_model else 300
                    result = self._call_api_with_provider_guard(current_model, url=url, headers=headers, payload=payload, timeout=api_timeout)
                    content = self._extract_content(result)
                    if content:
                        # [P3-4.3] 记录成功调用的 token 消耗
                        self._record_success(current_model, result.get("usage", {}))
                        # [P1-5] 成功时重置全局熔断
                        self._global_consecutive_failures = 0
                        return content
                    self.logger.warning(f"⚠️ 模型 [{current_model}] 返回空内容，快速切换下一个模型")
                    self._record_failure(current_model)
                    break
                except Exception as e:
                    self.logger.error(f"⚠️ 模型 [{current_model}] 拦截: {e}")
                    e_str = str(e)
                    if "429" in e_str or "529" in e_str or "500" in e_str or "502" in e_str or "SSLError" in e_str or "HTTPSConnectionPool" in e_str:
                        self._record_failure(current_model)
                        # [P1-5] 全局熔断计数：如果全网大崩盘，直接中断本次请求以触发 Orchestrator L2 自愈休眠
                        self._global_consecutive_failures += 1
                        if self._global_consecutive_failures >= self._GLOBAL_CIRCUIT_THRESHOLD:
                            self.logger.warning(f"🚨 [全局熔断] 连续 {self._global_consecutive_failures} 次云端打满，放弃本次漂移，强制进入 L2 引擎自愈休眠。")
                            return None
                        if "429" in e_str:
                            self._trip_circuit(current_model)
                            self._trip_provider_circuit(current_model, e)
                            self.logger.info(f"⏳ 拥塞: {e_str[:60]}... 停止同供应商模型 fallback")
                            return None
                        else:
                            self.logger.info(f"⏳ 模型异常: {e_str[:60]}... 快速切换下一个模型")
                        break
                    if "401" in str(e):
                        self.logger.warning(f"🔑 [{current_model}] 鉴权失效，跳过")
                        self._record_failure(current_model)
                        break
            self.logger.warning(f"🛑 模型 [{current_model}] 失效，启动全网模型漂移...")
        return "ERROR: 智谱 Coding Plan 全线无响应，请检查网络或套餐额度。"

    async def condense_text(self, text: str, max_words: int = 300) -> str:
        if not text or len(text) < 1000: return text
        system_instr = "You are a Context Condenser. Summarize project progress log concisely."
        try:
            condensed = await self.generate(f"Condense this log:\n\n{text}", system_prompt=system_instr, enable_reasoning=False)
            return condensed
        except: return text

    async def generate(self, prompt: str, system_prompt: str = "", enable_reasoning: bool = True, tools: list = None, tool_choice: str = None) -> str:
        return await asyncio.to_thread(self._sync_generate, prompt, system_prompt, enable_reasoning, tools, tool_choice)

    # ============================================================
    # [L3] 格式守门员 — 智谱云端优先 + 本地 LM Studio 兜底
    # ============================================================
    def _local_format_reshape(self, raw_output: str, target_file: str, json_schema: dict) -> str:
        reshape_model = self.AGENT_MODEL_MAP.get("format_reshape", "glm-z1-airx")

        reshape_prompt = (
            f"你是一个代码格式转换器。请将以下代码编辑意图转换为指定的 JSON 格式。\n"
            f"目标文件: {target_file}\n\n"
            f"原始编辑意图:\n{raw_output[:8000]}\n\n"
            f"请提取其中的代码内容，填入 JSON 的 new_code 字段。file_path 设为 '{target_file}'。"
        )

        payload = {
            "model": reshape_model,
            "messages": [
                {"role": "system", "content": "你是 JSON 格式整形器。只返回 JSON，不要任何其他内容。"},
                {"role": "user", "content": reshape_prompt}
            ],
            "stream": False,
            "temperature": 0.1,
            "max_tokens": 16000,
        }

        try:
            url, headers = self._get_auth_and_base(reshape_model)
            resp = self._call_api_with_provider_guard(reshape_model, url, headers, payload, timeout=120)
            if resp is None:
                raise RuntimeError(f"provider circuit open for {reshape_model}")
            resp.raise_for_status()
            result = resp.json()
            content = result.get('choices', [{}])[0].get('message', {}).get('content', '')
            if content:
                json.loads(content)
                self.logger.info(f"🛡️ [L3 云端整形] {reshape_model} 成功输出合规 JSON")
                return content
        except Exception as e:
            self.logger.warning(f"⚠️ [L3 云端整形失败] {str(e)[:80]}，降级到本地模型...")

        local_url = "http://127.0.0.1:1234/v1/chat/completions"
        local_payload = {
            "model": "local-lm",
            "messages": [
                {"role": "system", "content": "你是 JSON 格式整形器。只返回 JSON，不要任何其他内容。"},
                {"role": "user", "content": reshape_prompt}
            ],
            "stream": False,
            "temperature": 0.1,
            "max_tokens": 16000,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "code_edit",
                    "strict": True,
                    "schema": json_schema
                }
            }
        }
        try:
            resp = requests.post(local_url, headers={"Content-Type": "application/json"}, json=local_payload, timeout=120, proxies={"http": None, "https": None})
            resp.raise_for_status()
            result = resp.json()
            content = result.get('choices', [{}])[0].get('message', {}).get('content', '')
            if content:
                json.loads(content)
                self.logger.info(f"🛡️ [L3 本地整形兜底] Constrained Decoding 成功输出合规 JSON")
                return content
        except Exception as e:
            self.logger.warning(f"⚠️ [L3] 本地整形也失败: {str(e)[:80]}")

        return ""

    async def local_structured_generate(self, raw_output: str, target_file: str, json_schema: dict) -> str:
        """异步包装本地格式整形"""
        return await asyncio.to_thread(self._local_format_reshape, raw_output, target_file, json_schema)


# [P2-3.2] 向后兼容别名 — 所有引用 OllamaClient 的代码无需修改
OllamaClient = LLMRouter
