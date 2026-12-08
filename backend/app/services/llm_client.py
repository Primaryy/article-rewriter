import httpx
import json
import re
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from ..config import load_config


REASONING_MODEL_PATTERNS = (
    "reasoner",
    "deepseek-r1",
    "deepseek-v4",
    "deepseek-v3.2",
    "qwen3",
    "/r1",
    "-r1",
    "qwq",
    "thinking",
    "o1-",
    "o3-",
    "o4-",
)

NO_TEMP_REASONING_PATTERNS = ("reasoner", "deepseek-r1", "/r1", "-r1", "o1-", "o3-", "o4-")

_RUNTIME_REASONING_MODELS: set[str] = set()

THINK_TAG_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("<think>", "</think>"),
    ("<thinking>", "</thinking>"),
    ("<thought>", "</thought>"),
    ("<｜思考｜>", "</｜思考｜>"),
    ("<|思考|>", "</|思考|>"),
)


def register_runtime_reasoning_model(model_name: str) -> None:
    m = (model_name or "").strip().lower()
    if m:
        _RUNTIME_REASONING_MODELS.add(m)


def is_native_reasoning_model(model_name: str) -> bool:
    """判断模型标识是否为原生输出思考链（reasoning_content）的推理模型。"""
    m = (model_name or "").strip().lower()
    if not m:
        return False
    if m in ("o1", "o3", "o4", "r1") or m in _RUNTIME_REASONING_MODELS:
        return True
    return any(tok in m for tok in REASONING_MODEL_PATTERNS)


def _is_strict_no_temp_model(model_name: str) -> bool:
    m = (model_name or "").strip().lower()
    return m in ("o1", "o3", "o4", "r1") or any(tok in m for tok in NO_TEMP_REASONING_PATTERNS)


class ThinkStreamParser:
    """流式解析 `<think>` / `<｜思考｜>` / `<thinking>` 等思考标签（含反引号包裹），零泄漏切分 reasoning 与 content。"""

    def __init__(self) -> None:
        self._buf: str = ""
        self._in_think: bool = False
        self._active_close: str = "</think>"
        self._strip_leading_nl: bool = False
        # 预计算全量开标签候选（长匹配优先）及对应的核心闭标签
        self._open_variants: List[Tuple[str, str]] = []
        for o_tag, c_tag in THINK_TAG_PAIRS:
            self._open_variants.append((f"`{o_tag}`", c_tag))
            self._open_variants.append((f"`{o_tag}", c_tag))
            self._open_variants.append((f"{o_tag}`", c_tag))
            self._open_variants.append((o_tag, c_tag))

    def _close_variants(self) -> List[str]:
        c = self._active_close
        return [f"`{c}`", f"`{c}", f"{c}`", c]

    def _find_earliest_marker(self) -> int:
        idx_lt = self._buf.find("<")
        idx_bt = self._buf.find("`")
        if idx_lt == -1:
            return idx_bt
        if idx_bt == -1:
            return idx_lt
        return min(idx_lt, idx_bt)

    def feed(self, chunk: str) -> List[Dict[str, str]]:
        if not chunk:
            return []
        self._buf += chunk
        events: List[Dict[str, str]] = []

        while self._buf:
            if self._strip_leading_nl:
                self._buf = self._buf.lstrip("\r\n")
                if not self._buf:
                    break
                self._strip_leading_nl = False

            ev_type = "reasoning" if self._in_think else "content"
            pos = self._find_earliest_marker()
            if pos == -1:
                events.append({"type": ev_type, "delta": self._buf})
                self._buf = ""
                break

            if pos > 0:
                events.append({"type": ev_type, "delta": self._buf[:pos]})
                self._buf = self._buf[pos:]

            rem_lower = self._buf.lower()
            candidates = (
                [(cv, None) for cv in self._close_variants()]
                if self._in_think
                else self._open_variants
            )

            matched = False
            pending_prefix = False
            for tok, next_close in candidates:
                if rem_lower.startswith(tok):
                    self._buf = self._buf[len(tok):]
                    if self._in_think:
                        self._in_think = False
                    else:
                        self._in_think = True
                        self._active_close = next_close or "</think>"
                    self._strip_leading_nl = True
                    matched = True
                    break
                if len(self._buf) < len(tok) and tok.startswith(rem_lower):
                    pending_prefix = True

            if matched:
                continue
            if pending_prefix:
                break

            # 普通 '<' 或 '`' 字符
            events.append({"type": ev_type, "delta": self._buf[0]})
            self._buf = self._buf[1:]

        return events

    def flush(self) -> List[Dict[str, str]]:
        if not self._buf:
            return []
        ev_type = "reasoning" if self._in_think else "content"
        out = [{"type": ev_type, "delta": self._buf}]
        self._buf = ""
        return out


def split_think_tags(text: str) -> Tuple[str, str]:
    """将完整文本中的 `<think>` / `<｜思考｜>` 等抽离为 `(reasoning, clean_content)`。"""
    if not text:
        return "", ""
    parser = ThinkStreamParser()
    parts = parser.feed(text) + parser.flush()
    r_chunks = [p["delta"] for p in parts if p["type"] == "reasoning"]
    c_chunks = [p["delta"] for p in parts if p["type"] == "content"]
    reasoning = "".join(r_chunks).strip()
    content = re.sub(r"^\s+", "", "".join(c_chunks)) if r_chunks else "".join(c_chunks)
    return reasoning, content


def normalize_base_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if not url:
        return ""
    # 如果用户没有输入 /v1，自动为其追加 /v1，避免请求到中转站首页返回 HTML
    if not url.endswith("/v1") and not url.endswith("/v1/"):
        url = f"{url}/v1"
    return url.rstrip("/")


class LLMClient:
    def __init__(self):
        pass

    def get_headers(self, api_key: str) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }

    async def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: Optional[str] = None,
        temperature: float = 0.7,
        response_format: Optional[Dict[str, Any]] = None,
        timeout: float = 90.0
    ) -> str:
        """
        调用 OpenAI 兼容中转站的 /v1/chat/completions
        """
        cfg = load_config()
        base_url = normalize_base_url(cfg.base_url)
        api_key = cfg.api_key
        target_model = model or cfg.text_model

        if not api_key:
            raise Exception("尚未配置 API Key，请先在右上角【API/中转站配置】中填入您的 Key 与 Base URL。")

        endpoint = f"{base_url}/chat/completions"
        payload = {
            "model": target_model,
            "messages": messages,
            "temperature": temperature
        }

        if response_format:
            payload["response_format"] = response_format

        async with httpx.AsyncClient(timeout=timeout) as client:
            try:
                resp = await client.post(endpoint, headers=self.get_headers(api_key), json=payload)
                
                # 检查返回内容类型
                content_type = resp.headers.get("content-type", "")
                if "text/html" in content_type:
                    raise Exception(f"中转站接口返回了网页 HTML 而非标准 JSON（状态码 {resp.status_code}），请检查接口地址是否准确（已自动规范化为 {base_url}）。")

                if resp.status_code != 200:
                    err_msg = resp.text
                    try:
                        err_json = resp.json()
                        err_msg = err_json.get("error", {}).get("message", resp.text)
                    except Exception:
                        pass
                    raise Exception(f"大模型接口报错 ({resp.status_code}): {err_msg}")

                try:
                    data = resp.json()
                except Exception:
                    raise Exception(f"中转站返回格式无法解析为 JSON: {resp.text[:150]}")

                if "choices" in data and len(data["choices"]) > 0:
                    return data["choices"][0]["message"]["content"]
                elif "error" in data:
                    raise Exception(f"模型调用错误: {data['error'].get('message', str(data['error']))}")
                else:
                    raise Exception(f"模型返回数据缺失 choices 字段: {str(data)[:200]}")

            except httpx.ConnectError:
                raise Exception(f"无法连接到中转站地址: {base_url}，请检查网络连接或地址配置。")
            except httpx.TimeoutException:
                raise Exception("请求大模型接口超时，建议选用响应速度更快的模型或稍后重试。")

    async def stream_chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: Optional[str] = None,
        temperature: float = 0.6,
        reasoning_effort: Optional[str] = None,
        suppress_reasoning: bool = False,
        timeout: float = 120.0,
    ) -> AsyncIterator[Dict[str, str]]:
        """
        流式调用 OpenAI 兼容 `/v1/chat/completions`，统一输出：
        `{"type": "reasoning" | "content", "delta": str}`
        同时兼容原生 `delta.reasoning_content` 与 `<think>` / `<｜思考｜>` 等思维链标签。
        """
        cfg = load_config()
        base_url = normalize_base_url(cfg.base_url)
        api_key = cfg.api_key
        target_model = (model or cfg.text_model or "deepseek-chat").strip()

        if not api_key:
            raise Exception("尚未配置 API Key，请先在右上角或工作台【API 设置】中填入您的 Key 与 Base URL。")

        endpoint = f"{base_url}/chat/completions"
        base_payload: Dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "stream": True,
        }
        # DeepSeek-R1/o1 等硬性不接受 temperature 的模型不传，其余模型保留 temperature
        if not _is_strict_no_temp_model(target_model):
            base_payload["temperature"] = temperature

        use_effort = bool(reasoning_effort and is_native_reasoning_model(target_model))
        req_timeout = httpx.Timeout(connect=20.0, read=timeout, write=30.0, pool=20.0)

        for attempt in range(2):
            payload = dict(base_payload)
            if use_effort and attempt == 0:
                payload["reasoning_effort"] = reasoning_effort

            parser = ThinkStreamParser()
            try:
                async with httpx.AsyncClient(timeout=req_timeout) as client:
                    async with client.stream(
                        "POST",
                        endpoint,
                        headers=self.get_headers(api_key),
                        json=payload,
                    ) as resp:
                        content_type = resp.headers.get("content-type", "")
                        if "text/html" in content_type:
                            raise Exception(
                                f"中转站返回了网页 HTML 而非流式 JSON（状态码 {resp.status_code}），请核对接口地址：{base_url}"
                            )

                        if resp.status_code != 200:
                            err_bytes = await resp.aread()
                            err_raw = err_bytes.decode("utf-8", errors="replace")
                            err_msg = err_raw
                            try:
                                err_json = json.loads(err_raw)
                                err_msg = err_json.get("error", {}).get("message", err_raw)
                            except Exception:
                                pass
                            if (
                                attempt == 0
                                and use_effort
                                and resp.status_code == 400
                                and "reasoning_effort" in err_msg.lower()
                            ):
                                use_effort = False
                                continue
                            raise Exception(f"大模型流式接口报错 ({resp.status_code}): {err_msg}")

                        # 兼容部分不返回 SSE 而直接吐完整 JSON 的中转站
                        if "application/json" in content_type and "text/event-stream" not in content_type:
                            full_bytes = await resp.aread()
                            data = json.loads(full_bytes.decode("utf-8", errors="replace"))
                            msg_obj = ((data.get("choices") or [{}])[0]).get("message") or {}
                            native_r = msg_obj.get("reasoning_content") or msg_obj.get("reasoning") or ""
                            if native_r:
                                register_runtime_reasoning_model(target_model)
                                if not suppress_reasoning:
                                    yield {"type": "reasoning", "delta": str(native_r)}
                            r_parsed, c_parsed = split_think_tags(str(msg_obj.get("content") or ""))
                            if r_parsed and not suppress_reasoning:
                                yield {"type": "reasoning", "delta": r_parsed}
                            if c_parsed:
                                yield {"type": "content", "delta": c_parsed}
                            return

                        async for raw_line in resp.aiter_lines():
                            line = raw_line.strip()
                            if not line or line.startswith(":"):
                                continue
                            if line.startswith("data:"):
                                data_str = line[5:].strip()
                            else:
                                continue
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                            except Exception:
                                continue
                            if isinstance(chunk, dict) and chunk.get("error"):
                                err_obj = chunk["error"]
                                err_detail = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                                raise Exception(f"模型流中断错误: {err_detail}")

                            choices = chunk.get("choices") if isinstance(chunk, dict) else None
                            if not choices or not isinstance(choices[0], dict):
                                continue
                            choice0 = choices[0]
                            delta = choice0.get("delta")
                            if not isinstance(delta, dict):
                                delta = choice0.get("message") if isinstance(choice0.get("message"), dict) else {}

                            native_r = delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thought")
                            if native_r:
                                register_runtime_reasoning_model(target_model)
                                if not suppress_reasoning:
                                    yield {"type": "reasoning", "delta": str(native_r)}

                            c_delta = delta.get("content")
                            if c_delta:
                                for ev in parser.feed(str(c_delta)):
                                    if suppress_reasoning and ev["type"] == "reasoning":
                                        continue
                                    yield ev

                        for ev in parser.flush():
                            if suppress_reasoning and ev["type"] == "reasoning":
                                continue
                            yield ev
                        return
            except httpx.ConnectError:
                raise Exception(f"无法连接到中转站地址: {base_url}，请检查网络连接或地址配置。")
            except httpx.TimeoutException:
                raise Exception("请求大模型接口超时，建议切换响应更快模型或适当调低思考深度。")

    def _resolve_image_credentials(self, model: Optional[str] = None) -> Tuple[str, str, str, str]:
        """解析生图/图生图接口所需的 (raw_base, base_url, api_key, target_model)。"""
        cfg = load_config()
        if cfg.use_separate_image_config and cfg.image_api_key:
            raw_base = cfg.image_base_url or cfg.base_url
            api_key = cfg.image_api_key
        else:
            raw_base = cfg.base_url
            api_key = cfg.api_key
        base_url = normalize_base_url(raw_base)
        target_model = model or cfg.image_model or "dall-e-3"
        return raw_base, base_url, api_key, target_model

    @staticmethod
    def _extract_image_output(data: Dict[str, Any]) -> str:
        items = data.get("data") or []
        if not items or not isinstance(items[0], dict):
            raise Exception(f"生图返回格式不符合预期: {str(data)[:200]}")
        image_data = items[0]
        if image_data.get("url"):
            return image_data["url"]
        if image_data.get("b64_json"):
            return f"data:image/png;base64,{image_data['b64_json']}"
        raise Exception("生图返回数据既无 url 也无 b64_json。")

    @staticmethod
    def _parse_api_error(resp: httpx.Response, prefix: str) -> Exception:
        err_msg = resp.text
        try:
            err_json = resp.json()
            err_msg = err_json.get("error", {}).get("message", resp.text)
        except Exception:
            pass
        return Exception(f"{prefix} ({resp.status_code}): {err_msg}")

    async def generate_image(
        self,
        prompt: str,
        model: Optional[str] = None,
        size: str = "1024x1024",
        timeout: float = 60.0
    ) -> str:
        """
        调用 OpenAI 兼容中转站的 /v1/images/generations，返回图片 URL 或 Base64
        """
        _, base_url, api_key, target_model = self._resolve_image_credentials(model)

        if not api_key:
            raise Exception("尚未配置生图 API Key，请先在设置中配置主 Key 或生图独立 Key。")

        endpoint = f"{base_url}/images/generations"
        payload = {
            "model": target_model,
            "prompt": prompt,
            "n": 1,
            "size": size,
            "response_format": "url"
        }

        async with httpx.AsyncClient(timeout=timeout) as client:
            try:
                resp = await client.post(endpoint, headers=self.get_headers(api_key), json=payload)
                if resp.status_code != 200:
                    raise self._parse_api_error(resp, "生图接口返回错误")
                return self._extract_image_output(resp.json())
            except Exception as e:
                print(f"Image generation failed: {e}")
                raise e

    async def edit_image(
        self,
        image_bytes: bytes,
        prompt: str,
        mime_type: str = "image/jpeg",
        filename: str = "source.jpg",
        model: Optional[str] = None,
        size: str = "1024x1024",
        timeout: float = 75.0,
    ) -> str:
        """
        调用 OpenAI 兼容中转站的 /v1/images/edits（multipart/form-data 图生图/风格迁移）
        """
        _, base_url, api_key, target_model = self._resolve_image_credentials(model)

        if not api_key:
            raise Exception("尚未配置生图 API Key，请先在设置中配置主 Key 或生图独立 Key。")

        endpoint = f"{base_url}/images/edits"
        headers = {"Authorization": f"Bearer {api_key}"}
        files = {"image": (filename, image_bytes, mime_type or "image/jpeg")}
        form_data = {
            "model": target_model,
            "prompt": prompt,
            "n": "1",
            "size": size,
        }

        async with httpx.AsyncClient(timeout=timeout) as client:
            try:
                resp = await client.post(endpoint, headers=headers, data=form_data, files=files)
                if resp.status_code != 200:
                    raise self._parse_api_error(resp, "图生图接口返回错误")
                return self._extract_image_output(resp.json())
            except Exception as e:
                print(f"Image editing failed: {e}")
                raise e

    async def test_image_connection(self) -> Dict[str, Any]:
        """测试当前配置的生图中转站与 Key 是否有效"""
        raw_base, base_url, api_key, target_model = self._resolve_image_credentials()

        if not api_key:
            return {"success": False, "error": "尚未配置生图 API Key，请先填入生图专属 Key 或主 API Key。"}

        endpoint = f"{base_url}/images/generations"
        payload = {
            "model": target_model,
            "prompt": "a quick test ping, high quality realistic photo",
            "n": 1,
            "size": "1024x1024"
        }

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(endpoint, headers=self.get_headers(api_key), json=payload)
                if resp.status_code == 200:
                    return {
                        "success": True,
                        "message": f"✅ 生图连接成功！中转站成功响应，模型【{target_model}】可用。",
                        "endpoint": endpoint
                    }
                elif resp.status_code == 405:
                    return {
                        "success": False,
                        "error": f"❌ 地址返回 HTTP 405 (Not Allowed)：您填写的 Base URL ({raw_base}) 可能是网页控制台前端地址而非 API 接口地址。请检查是否应改为标准 API 接口（如 https://api.xxx.com/v1）。",
                        "endpoint": endpoint
                    }
                elif resp.status_code == 403:
                    err_txt = resp.text
                    try:
                        err_txt = resp.json().get("error", {}).get("message", resp.text)
                    except Exception:
                        pass
                    return {
                        "success": False,
                        "error": f"❌ 中转站权限拒绝 HTTP 403: {err_txt}。提示：当前 API Key 所在的分组未开启生图模型权限，请在中转站控制台开启生图权限，或选用有生图权限的专属 Key。",
                        "endpoint": endpoint
                    }
                elif resp.status_code == 401:
                    return {
                        "success": False,
                        "error": "❌ 鉴权失败 HTTP 401 (Unauthorized)：生图 API Key 无效或已过期，请核对 Key 是否正确。",
                        "endpoint": endpoint
                    }
                else:
                    return {
                        "success": False,
                        "error": f"❌ 中转站返回 HTTP {resp.status_code}: {resp.text[:200]}",
                        "endpoint": endpoint
                    }
        except httpx.ConnectError:
            return {"success": False, "error": f"无法连接到生图服务器: {base_url}，请检查网络或代理。"}
        except httpx.TimeoutException:
            return {"success": False, "error": f"连接生图服务器超时 (20s)，中转站可能负载过高或响应延迟。"}
        except Exception as e:
            return {"success": False, "error": f"测试异常: {e}"}
