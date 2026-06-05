# 技术设计：Agnes Video V2.0 集成

## 1. 架构概览

### 1.1 目标
将 Agnes Video V2.0 作为新的视频提供商集成到 Pixelle-Video 现有的多提供商媒体生成系统中，遵循 DashScope、Kling 和 Seedance 提供商所使用的既定模式。

### 1.2 Agnes 在现有系统中的定位

现有系统使用三层架构进行视频生成：

```
APIProviderMediaService (pixelle_video/services/api_media.py)
    |
    +-- _create_video_client() --> VideoClient (pixelle_video/services/api_services/video_client.py)
        |
        +-- 模型名称路由 --> AgnesVideoClient (新建: pixelle_video/services/api_services/video_agnes.py)
```

该设计保留了既定的契约：
- **`APIProviderMediaService`** 保持为顶层适配器；它在 `VIDEO_MODELS` 中获得一个新的 `"agnes"` 条目，在 `VIDEO_MODEL_CAPABILITIES` 中获得一个新的 `("agnes", "agnes-video-v2")` 条目。
- **`VideoClient`** 获得一个新的 `AgnesVideoClient` 实例和一个路由分支（模型名称包含 `"agnes"`）。
- **`AgnesVideoClient`**（新建）直接使用 `requests`（无 SDK 依赖）处理 Agnes V2.0 REST API，遵循 `KlingVideoClient` 和 `SeedanceVideoClient` 使用的相同异步任务模式。
- **配置** 在 `APIProvidersConfig` 中获得一个新的 `"agnes"` 部分（单个 `api_key` + 可选 `base_url` + `use_proxy`），并在 `_ConfigMeta` 中获得一个向后兼容的条目。

### 1.3 采用此方案的原因
- Agnes V2.0 使用简单的 REST API 和 Bearer token 认证，比 DashScope 的基于 SDK 的方式更简单。
- 提交任务 → 轮询 → 下载的模式已经在 Kling 和 Seedance 实现中得到验证。
- 不需要外部 SDK 依赖；`requests` 已经是项目的依赖项。

---

## 2. 数据流

### 2.1 序列图：创建 → 轮询 → 完成

```mermaid
sequenceDiagram
    participant UI as Frontend
    participant AMS as APIProviderMediaService
    participant VC as VideoClient
    participant AVC as AgnesVideoClient
    participant AGNES as AgnesAPI

    UI->>AMS: generate_video(prompt, image_path, duration, ...)
    AMS->>AMS: resolve_workflow("api/agnes/agnes-video-v2")
    AMS->>VC: _create_video_client()
    AMS->>VC: generate_video(..., model="agnes-video-v2", ...)
    VC->>AVC: _generate_agnes(...)
    
    AVC->>AGNES: POST /v1/videos (t2v/i2v payload + Bearer token)
    AGNES-->>AVC: {task_id, status}
    
    loop Poll (every 5s, max 240 polls)
        AVC->>AGNES: GET /v1/videos/{task_id}
        AGNES-->>AVC: {status: "RUNNING", ...}
        alt success
            AVC->>AGNES: GET /v1/videos/{task_id}
            AGNES-->>AVC: {status: "SUCCEED", video_url, duration}
        end
    end

    AVC->>AVC: Download video_url -> local file
    AVC-->>VC: video_url (remote)
    VC-->>AMS: video_url
    AMS-->>UI: MediaResult(media_type="video", url=local_path, duration=...)
```

### 2.2 输入模态流

```mermaid
graph LR
    A[prompt: string] --> D[AgnesVideoClient]
    B[image_path: string|None] --> D
    C[duration: int] --> D
    D --> E[POST /v1/videos]
    E --> F{image_path?}
    F -->|yes| G[i2v mode]
    F -->|no| H[t2v mode]
    G --> I[upload image as base64]
    H --> J[text only]
    I --> E
    J --> E
```

---

## 3. 组件与接口定义

### 3.1 新建文件：`pixelle_video/services/api_services/video_agnes.py`

这是独立的 Agnes V2.0 客户端，遵循 `KlingVideoClient` 模式。

```python
"""
Agnes Video V2.0 API client

Supports text-to-video (t2v) and image-to-video (i2v) via the Agnes V2.0
REST API. Follows the submit-task -> poll -> download async pattern.
"""

import os
import time
import logging
from typing import Optional

import requests

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://apihub.agnes-ai.com"


class AgnesVideoClient:
    """Agnes Video V2.0 API client."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        local_proxy: Optional[str] = None,
        poll_interval: int = 5,
        max_polls: int = 240,
    ) -> None:
        self.api_key = api_key or os.getenv("AGNES_API_KEY")
        self.base_url = (base_url or os.getenv("AGNES_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
        self.local_proxy = local_proxy
        self.poll_interval = poll_interval
        self.max_polls = max_polls

        if not self.api_key:
            logger.warning("AgnesVideoClient: AGNES_API_KEY not set")

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _proxies(self) -> Optional[dict]:
        if not self.local_proxy:
            return None
        return {"http": self.local_proxy, "https": self.local_proxy}

    def generate_video(
        self,
        prompt: str,
        image_path: Optional[str],
        save_path: str,
        model: str = "agnes-video-v2",
        duration: int = 5,
        video_ratio: str = "16:9",
        negative_prompt: Optional[str] = None,
        seed: Optional[int] = None,
    ) -> str:
        """
        Full video generation flow: submit -> poll -> download.

        Args:
            prompt: Video description prompt (Chinese or English).
            image_path: Optional local image path for i2v mode.
            save_path: Local file path to save the output video.
            model: Model name (must contain "agnes").
            duration: Duration in seconds. MUST be a multiple of 4 (at 30fps).
            video_ratio: Aspect ratio string, e.g. "16:9", "9:16", "1:1", "4:3", "3:4".
            negative_prompt: Optional negative prompt.
            seed: Optional random seed for reproducibility.

        Returns:
            Remote video URL from the Agnes API.
        """
        # 1. Submit task
        task_id = self._submit_task(
            prompt=prompt,
            image_path=image_path,
            duration=duration,
            video_ratio=video_ratio,
            negative_prompt=negative_prompt,
            seed=seed,
        )

        # 2. Poll until done
        video_url = self._poll_until_done(task_id)

        # 3. Download video
        self._download_video(video_url, save_path)

        return video_url

    def _submit_task(
        self,
        prompt: str,
        image_path: Optional[str],
        duration: int,
        video_ratio: str,
        negative_prompt: Optional[str],
        seed: Optional[int],
    ) -> str:
        """Submit a video generation task to Agnes API."""
        if image_path and not os.path.exists(image_path):
            raise FileNotFoundError(f"Input image not found: {image_path}")

        # Validate duration is a multiple of 4 (30fps => 4s per 12 frames)
        clamped_duration = self._clamp_duration(duration)

        # Build request payload
        if image_path:
            # Image-to-video mode
            image_data = self._encode_image(image_path)
            payload = {
                "mode": "i2v",
                "prompt": prompt,
                "image": image_data,
                "num_frames": clamped_duration * 30,
                "ratio": video_ratio,
            }
        else:
            # Text-to-video mode
            payload = {
                "mode": "t2v",
                "prompt": prompt,
                "num_frames": clamped_duration * 30,
                "ratio": video_ratio,
            }

        if negative_prompt:
            payload["negative_prompt"] = negative_prompt
        if seed is not None:
            payload["seed"] = seed

        url = f"{self.base_url}/v1/videos"
        logger.info(
            f"AgnesVideoClient: Submit task model={model}, mode={'i2v' if image_path else 't2v'}, "
            f"duration={clamped_duration}s, ratio={video_ratio}"
        )

        resp = requests.post(
            url,
            json=payload,
            headers=self._headers(),
            timeout=120,
            proxies=self._proxies(),
        )

        if not resp.ok:
            try:
                err_body = resp.json()
            except Exception:
                err_body = resp.text
            logger.error(f"AgnesVideoClient: HTTP {resp.status_code}, response: {err_body}")
            resp.raise_for_status()

        data = resp.json()
        task_id = data.get("data", {}).get("task_id") or data.get("task_id")
        if not task_id:
            raise RuntimeError(f"Agnes API did not return task_id: {data}")

        logger.info(f"AgnesVideoClient: Task submitted task_id={task_id}")
        return task_id

    def _poll_until_done(self, task_id: str, max_polls: Optional[int] = None, interval: Optional[int] = None) -> str:
        """Poll the Agnes API until the task completes or fails."""
        max_p = max_polls or self.max_polls
        interval_s = interval or self.poll_interval

        url = f"{self.base_url}/v1/videos/{task_id}"

        for attempt in range(max_p):
            resp = requests.get(
                url,
                headers=self._headers(),
                timeout=30,
                proxies=self._proxies(),
            )
            resp.raise_for_status()
            data = resp.json()

            # Handle both nested data and flat response patterns
            task_data = data.get("data", data)
            status = task_data.get("status", "")

            if status in ("SUCCEED", "SUCCESS", "succeed", "success", "done"):
                video_url = (
                    task_data.get("video_url")
                    or task_data.get("result", {}).get("video_url")
                    or task_data.get("output", {}).get("video_url")
                    or task_data.get("video_url")
                )
                if not video_url:
                    raise RuntimeError(f"Agnes task succeeded but no video_url: task_id={task_id}, data={task_data}")
                logger.info(f"AgnesVideoClient: Task completed task_id={task_id}")
                return video_url

            if status in ("FAILED", "FAIL", "failed", "fail", "error"):
                error_msg = (
                    task_data.get("error", {}).get("message")
                    or task_data.get("error_message")
                    or task_data.get("message", "Unknown error")
                )
                raise RuntimeError(f"Agnes video generation failed: {error_msg} (task_id={task_id})")

            logger.debug(
                f"AgnesVideoClient: Task in progress task_id={task_id}, "
                f"status={status}, poll={attempt + 1}/{max_p}"
            )
            time.sleep(interval_s)

        raise TimeoutError(
            f"Agnes video generation timeout (task_id={task_id}, waited {max_p * interval_s}s)"
        )

    def _download_video(self, url: str, save_path: str) -> None:
        """Download video from URL to local path."""
        save_dir = os.path.dirname(save_path)
        if save_dir:
            os.makedirs(save_dir, exist_ok=True)

        resp = requests.get(url, stream=True, timeout=600, proxies=self._proxies())
        resp.raise_for_status()

        with open(save_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)

        logger.info(f"AgnesVideoClient: Video saved: {save_path}")

    @staticmethod
    def _encode_image(image_path: str) -> str:
        """Encode a local image to base64 string (no data URI prefix)."""
        import base64

        with open(image_path, "rb") as f:
            return base64.b64encode(f.read()).decode("utf-8")

    @staticmethod
    def _clamp_duration(duration: int) -> int:
        """
        Clamp duration to nearest valid value.

        Agnes V2.0 requires num_frames to be a multiple of 12.
        At 30fps, that means duration must be a multiple of 4 seconds.
        """
        # Multiple of 4, minimum 4, maximum 30
        clamped = max(4, min(duration, 30))
        remainder = clamped % 4
        if remainder != 0:
            clamped = clamped - remainder + 4
        return clamped
```

### 3.2 修改文件：`pixelle_video/services/api_services/video_client.py`

添加一个新的实例变量和一个新的路由分支：

**在 `__init__` 中，在第 64 行之后（`seedance_client` 之后），添加：**

```python
        # Agnes Video client
        self.agnes_client = AgnesVideoClient(
            api_key=api_key or Config.AGNES_API_KEY or os.getenv("AGNES_API_KEY"),
            base_url=base_url or Config.AGNES_BASE_URL or os.getenv("AGNES_BASE_URL"),
            local_proxy=local_proxy,
        )
```

**在 `generate_video` 中，在 `seedance` 分支之后（第 175 行之后），添加：**

```python
        elif "agnes" in model_lower:
            return self._generate_agnes(
                prompt,
                image_path,
                save_path,
                model,
                duration,
                video_ratio,
                negative_prompt,
                seed,
            )
```

**在 `_generate_seedance` 之后添加新方法：**

```python
    def _generate_agnes(
        self,
        prompt: str,
        image_path: Optional[str],
        save_path: str,
        model: str,
        duration: int = 5,
        video_ratio: str = "16:9",
        negative_prompt: Optional[str] = None,
        seed: Optional[int] = None,
    ) -> str:
        """Generate video using Agnes Video V2.0 API."""
        logger.info(f"VideoClient: Route to Agnes model={model}")
        return self.agnes_client.generate_video(
            prompt=prompt,
            image_path=image_path,
            save_path=save_path,
            model=model,
            duration=duration,
            video_ratio=video_ratio,
            negative_prompt=negative_prompt,
            seed=seed,
        )
```

**在顶部添加 Agnes 导入（在 try/except 块中，第 13-20 行）：**

```python
    from .video_agnes import AgnesVideoClient
```

### 3.3 修改文件：`pixelle_video/services/api_media.py`

**将 `"agnes"` 添加到 `VIDEO_MODELS`（在第 61 行之后）：**

```python
        "agnes": [
            "agnes-video-v2",
        ],
```

**将能力条目添加到 `VIDEO_MODEL_CAPABILITIES`（在第 375 行之后）：**

```python
        ("agnes", "agnes-video-v2"): {
            "ability_type": "text_to_video",
            "ability_types": ["text_to_video", "image_to_video"],
            "adapter_ability_types": ["text_to_video", "first_frame_i2v"],
            "input_modalities": ["text", "image"],
            "adapter_input_modalities": ["text", "image"],
            "duration": {"min": 4, "max": 30, "integer": True, "verified": False},
            "resolutions": ["720P", "1080P"],
            "ratios": ["16:9", "9:16", "1:1", "4:3", "3:4"],
            "fps": 30,
            "format": "mp4",
            "api_contract_verified": False,
            "source_urls": [
                "https://apihub.agnes-ai.com",
            ],
            "contract_issues": [
                "Duration must be a multiple of 4 seconds (30fps, 12 frames per 4s).",
                "API response structure may vary; adapter handles both flat and nested data patterns.",
                "Keyframe control mode not yet exposed by the adapter.",
            ],
        },
```

**修改 `_video_duration`（在第 754 行之后，在 `elif provider == "seedance"` 分支区域），添加：**

```python
        if provider == "agnes":
            return min(max(duration, 4), 30)
```

**修改 `_video_options`（在第 812 行之后，在 `elif provider == "seedance"` 分支），添加：**

```python
        elif provider == "agnes":
            # No provider-specific extra options beyond standard ones
            pass
```

**修改 `_create_video_client`（在第 700 行之后），添加 Agnes 凭据：**

现有的 `_create_video_client` 使用命名参数构造 `VideoClient`。我们需要将 Agnes 凭据添加到 `VideoClient` 构造函数调用中：

```python
        return VideoClient(
            dashscope_api_key=...,
            # ... 现有参数 ...
            agnes_api_key=cfg.get("agnes", {}).get("api_key") or None,
            agnes_base_url=cfg.get("agnes", {}).get("base_url") or None,
            agnes_local_proxy=local_proxy if cfg.get("agnes", {}).get("use_proxy") else None,
        )
```

**同时修改 `VideoClient.__init__` 签名** 以接受 `agnes_api_key`、`agnes_base_url`、`agnes_local_proxy` 参数（见第 3.2 节）。

### 3.4 修改文件：`pixelle_video/services/api_services/config.py`

在 `_ConfigMeta.__getattr__` 映射中添加一个条目（在第 39 行之后）：

```python
            "AGNES_API_KEY": ("agnes", "api_key", ""),
            "AGNES_BASE_URL": ("agnes", "base_url", ""),
```

### 3.5 修改文件：`pixelle_video/config/schema.py`

在 `APIProvidersConfig` 中添加 `agnes` 字段（在第 58 行之后）：

```python
class APIProvidersConfig(BaseModel):
    """Direct model provider API configuration"""
    common: APIProviderCommonConfig = Field(default_factory=APIProviderCommonConfig)
    openai: APIKeyProviderConfig = Field(default_factory=APIKeyProviderConfig)
    dashscope: APIKeyProviderConfig = Field(default_factory=APIKeyProviderConfig)
    deepseek: APIKeyProviderConfig = Field(default_factory=APIKeyProviderConfig)
    gemini: APIKeyProviderConfig = Field(default_factory=APIKeyProviderConfig)
    ark: APIKeyProviderConfig = Field(default_factory=APIKeyProviderConfig)
    kling: AccessSecretProviderConfig = Field(default_factory=AccessSecretProviderConfig)
    agnes: APIKeyProviderConfig = Field(default_factory=APIKeyProviderConfig)
```

### 3.6 所有文件变更摘要

| 操作 | 文件 | 变更 |
|--------|------|--------|
| **新建** | `pixelle_video/services/api_services/video_agnes.py` | 新建 AgnesVideoClient 类 |
| **修改** | `pixelle_video/services/api_services/video_client.py` | 添加导入、`__init__` 参数、实例变量、路由分支、`_generate_agnes` 方法 |
| **修改** | `pixelle_video/services/api_media.py` | 在 `VIDEO_MODELS` 中添加 `"agnes"`、添加能力字典、修改 `_video_duration` 和 `_video_options` |
| **修改** | `pixelle_video/services/api_services/config.py` | 在映射中添加 `AGNES_API_KEY` 和 `AGNES_BASE_URL` |
| **修改** | `pixelle_video/config/schema.py` | 在 `APIProvidersConfig` 中添加 `agnes: APIKeyProviderConfig` |

---

## 4. API 契约

### 4.1 Agnes Video V2.0 创建任务

**端点：** `POST https://apihub.agnes-ai.com/v1/videos`

**请求头：**
```
Authorization: Bearer {api_key}
Content-Type: application/json
```

**请求体（文生视频）：**
```json
{
    "mode": "t2v",
    "prompt": "A cat walking on the street at night",
    "num_frames": 150,
    "ratio": "16:9",
    "negative_prompt": "blurry, low quality",
    "seed": 42
}
```

**请求体（图生视频）：**
```json
{
    "mode": "i2v",
    "prompt": "A cat walking on the street at night",
    "image": "<base64_encoded_image>",
    "num_frames": 150,
    "ratio": "16:9",
    "negative_prompt": "blurry, low quality",
    "seed": 42
}
```

**响应：**
```json
{
    "code": 0,
    "message": "success",
    "data": {
        "task_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
        "status": "RUNNING"
    }
}
```

### 4.2 Agnes Video V2.0 查询结果

**端点：** `GET https://apihub.agnes-ai.com/v1/videos/{task_id}`

**请求头：**
```
Authorization: Bearer {api_key}
```

**成功响应：**
```json
{
    "code": 0,
    "message": "success",
    "data": {
        "task_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
        "status": "SUCCEED",
        "video_url": "https://cdn.agnes-ai.com/output/video.mp4",
        "duration": 5,
        "remaining_seconds": 0
    }
}
```

**失败响应：**
```json
{
    "code": 40001,
    "message": "Task not found",
    "data": null
}
```

### 4.3 时长约束详情

| 时长（秒） | 帧数（30fps 时） | 是否有效？ |
|---|---|---|
| 3 | 90 | 否（不是 12 的倍数） |
| 4 | 120 | 是 |
| 5 | 150 | 是 |
| 10 | 300 | 是 |
| 15 | 450 | 是 |

`AgnesVideoClient` 中的 `_clamp_duration` 方法会将时长向上取整到最近的有效的 4 秒倍数。

---

## 5. 数据库/配置变更

### 5.1 配置 Schema 变更（Pydantic）

现有的 `APIKeyProviderConfig` 保持不变。`config.yaml` 中的新 schema 条目如下：

```yaml
api_providers:
  # ... 现有提供商 ...
  agnes:
    api_key: ""
    base_url: "https://apihub.agnes-ai.com"
    use_proxy: false
```

### 5.2 示例 `.env` 或 `config.yaml`

用户要启用 Agnes 提供商，需添加：

```yaml
# config.yaml
api_providers:
  agnes:
    api_key: "agnes-api-key-here"
    base_url: "https://apihub.agnes-ai.com"
    use_proxy: false
```

或通过环境变量（`_ConfigMeta` 层支持）：

```bash
export AGNES_API_KEY="agnes-api-key-here"
export AGNES_BASE_URL="https://apihub.agnes-ai.com"
```

### 5.3 无需数据库 Schema 变更

不需要数据库或持久化层的变更。视频生成结果通过现有的 `MediaResult` 机制（文件路径 + 时长）存储，与所有其他提供商相同。

---

## 6. 安全考量

### 6.1 API 密钥管理

- **存储：** Agnes API 密钥存储在与其他提供商（DashScope、Kling 等）相同的 `config.yaml` 或环境变量模式中。它不会被记录或打印。
- **脱敏：** `video_client.py` 第 114-146 行的现有日志会打印模型输入，但不会打印任何 API 密钥。`_ConfigMeta` 层确保密钥从配置中获取，而非硬编码。
- **回退：** 如果未设置 `AGNES_API_KEY`，`AgnesVideoClient.__init__` 会记录警告但不会抛出异常。密钥将为 None，第一次 API 调用将因提供商的清晰认证错误而失败。

### 6.2 图像数据处理

- 图像以原始字节形式读取，并在**内存中**进行 base64 编码（无中间文件）。
- base64 字符串直接作为 JSON 负载体传递。它不会写入磁盘或记录。
- 在读取之前使用 `os.path.exists()` 验证图像路径。

### 6.3 网络安全

- 所有 API 通信使用 HTTPS（默认 base_url 为 `https://apihub.agnes-ai.com`）。
- 现有的代理支持（`local_proxy`）通过 `VideoClient` 构造函数继承并传递给 `AgnesVideoClient`。
- 所有请求都设置了超时值（POST 120 秒，GET 30 秒，下载 600 秒）以防止连接挂起。

### 6.4 输入验证

- **时长：** 限制在 4-30 秒，通过 `_clamp_duration()` 四舍五入到 4 的倍数。无效的时长会被静默修正而非拒绝。
- **图像路径：** 在读取前验证是否存在。如果缺少图像路径，会抛出带有清晰消息的 `FileNotFoundError`。
- **比例：** 传递到 API；对允许比例（`16:9`、`9:16`、`1:1`、`4:3`、`3:4`）的验证由 `VIDEO_MODEL_CAPABILITIES` 元数据和上游 `APIProviderMediaService` 输入验证处理。

---

## 7. 测试策略

### 7.1 单元测试

**文件：** `tests/test_video_agnes.py`（或集成到现有 `tests/` 中）

| 测试用例 | 验证内容 |
|-----------|-------------------|
| `test_clamp_duration_valid` | 已经是 4 的倍数的时长原样通过（4、8、12、28） |
| `test_clamp_duration_invalid` | 非 4 的倍数向上取整（3->4、5->8、7->8、31->30） |
| `test_clamp_duration_bounds` | 低于 4 限制到 4；高于 30 限制到 30 |
| `test_headers_format` | 认证头使用 `Bearer {api_key}` 格式 |
| `test_encode_image` | 已知图像的 base64 编码产生预期输出 |
| `test_submit_task_http_error` | 非 200 响应抛出适当错误 |
| `test_submit_task_missing_task_id` | 响应中缺少 `task_id` 抛出 RuntimeError |
| `test_poll_succeed` | 轮询循环在 SUCCEED 状态退出并返回 video_url |
| `test_poll_failed` | 轮询循环在 FAILED 状态抛出 RuntimeError |
| `test_poll_timeout` | 轮询循环在 max_polls 次迭代后抛出 TimeoutError |
| `test_download_video` | HTTP 响应体正确写入 save_path |
| `test_image_not_found` | 缺少 image_path 时抛出 FileNotFoundError |

**实现方式：** 使用 `unittest.mock.patch` 模拟 `requests.post` 和 `requests.get`，返回可控的 JSON 响应。

### 7.2 集成测试

| 测试用例 | 验证内容 |
|-----------|-------------------|
| `test_video_client_routing` | `VideoClient.generate_video()` 将 `model="agnes-video-v2"` 路由到 `AgnesVideoClient` |
| `test_api_media_registration` | `APIProviderMediaService.list_workflows()` 包含 `api/agnes/agnes-video-v2` |
| `test_api_media_capabilities` | `VIDEO_MODEL_CAPABILITIES[("agnes", "agnes-video-v2")]` 返回正确的元数据 |
| `test_duration_normalization` | `_video_duration("agnes", "agnes-video-v2", 7)` 返回 8 |

### 7.3 手动/冒烟测试

`video_agnes.py` 底部有一个 `__main__` 块，模仿现有模式：

```python
if __name__ == "__main__":
    # Manual smoke test with user-provided credentials
    # Similar to video_dashscope.py lines 570-633
```

### 7.4 路由链测试覆盖

```
VideoClient.generate_video(model="agnes-video-v2")
  -> VideoClient._generate_agnes()
    -> AgnesVideoClient.generate_video()
      -> AgnesVideoClient._submit_task()  [POST /v1/videos]
      -> AgnesVideoClient._poll_until_done()  [GET /v1/videos/{task_id}]
      -> AgnesVideoClient._download_video()  [GET video_url]
```

每个步骤都可以独立测试。`_submit_task`、`_poll_until_done` 和 `_download_video` 方法是纯粹的副作用方法，只与 HTTP 交互，因此非常容易进行模拟。
