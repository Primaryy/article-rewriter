import httpx
import json
from typing import List, Dict, Any, Optional, Tuple
from ..config import load_config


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
