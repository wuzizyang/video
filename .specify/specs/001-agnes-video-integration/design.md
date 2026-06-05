# Technical Design: Agnes Video V2.0 Integration

## 1. Architectural Overview

### 1.1 Objective
Integrate Agnes Video V2.0 as a new video provider into Pixelle-Video's existing multi-provider media generation system, following the established pattern used by DashScope, Kling, and Seedance providers.

### 1.2 How Agnes Fits Into the Existing System

The existing system uses a three-layer architecture for video generation:

```
APIProviderMediaService (pixelle_video/services/api_media.py)
    |
    +-- _create_video_client() --> VideoClient (pixelle_video/services/api_services/video_client.py)
        |
        +-- model name routing --> AgnesVideoClient (NEW: pixelle_video/services/api_services/video_agnes.py)
```

The design preserves the established contract:
- **`APIProviderMediaService`** remains the top-level adapter; it gains a new `"agnes"` entry in `VIDEO_MODELS` and a `("agnes", "agnes-video-v2")` entry in `VIDEO_MODEL_CAPABILITIES`.
- **`VideoClient`** gains a new `AgnesVideoClient` instance and a routing branch (model name containing `"agnes"`).
- **`AgnesVideoClient`** (NEW) handles the Agnes V2.0 REST API directly using `requests` (no SDK dependency), following the same async task pattern used by `KlingVideoClient` and `SeedanceVideoClient`.
- **Config** gains a new `"agnes"` section in `APIProvidersConfig` (single `api_key` + optional `base_url` + `use_proxy`), and a backward-compat entry in `_ConfigMeta`.

### 1.3 Why This Approach
- Agnes V2.0 uses a simple REST API with Bearer token auth, making it simpler than DashScope's SDK-based approach.
- The create-task / poll / download pattern is already proven by Kling and Seedance implementations.
- No external SDK dependency is needed; `requests` is already a project dependency.

---

## 2. Data Flow

### 2.1 Sequence Diagram: Create -> Poll -> Complete

```mermaid
sequenceDiagram
    participant UI as Frontend / Pipeline
    participant AMS as APIProviderMediaService
    participant VC as VideoClient
    participant AVC as AgnesVideoClient
    participant AGNES as Agnes Video API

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

### 2.2 Input Modality Flow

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

## 3. Component & Interface Definitions

### 3.1 New File: `pixelle_video/services/api_services/video_agnes.py`

This is the standalone Agnes V2.0 client, following the `KlingVideoClient` pattern.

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

### 3.2 Modified File: `pixelle_video/services/api_services/video_client.py`

Add one new instance variable and one new routing branch:

**In `__init__`, after line 64 (after `seedance_client`), add:**

```python
        # Agnes Video client
        self.agnes_client = AgnesVideoClient(
            api_key=api_key or Config.AGNES_API_KEY or os.getenv("AGNES_API_KEY"),
            base_url=base_url or Config.AGNES_BASE_URL or os.getenv("AGNES_BASE_URL"),
            local_proxy=local_proxy,
        )
```

**In `generate_video`, after the `seedance` branch (after line 175), add:**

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

**Add new method after `_generate_seedance`:**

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

**Add the Agnes import at the top (in the try/except block, line 13-20):**

```python
    from .video_agnes import AgnesVideoClient
```

### 3.3 Modified File: `pixelle_video/services/api_media.py`

**Add `"agnes"` to `VIDEO_MODELS` (after line 61):**

```python
        "agnes": [
            "agnes-video-v2",
        ],
```

**Add capability entry to `VIDEO_MODEL_CAPABILITIES` (after line 375):**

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

**Modify `_video_duration` (after line 754, in the `elif provider == "seedance"` branch area), add:**

```python
        if provider == "agnes":
            return min(max(duration, 4), 30)
```

**Modify `_video_options` (after line 812, in the `elif provider == "seedance"` branch), add:**

```python
        elif provider == "agnes":
            # No provider-specific extra options beyond standard ones
            pass
```

**Modify `_create_video_client` (after line 700), add the Agnes credentials:**

The existing `_create_video_client` constructs `VideoClient` with named parameters. We need to add Agnes credentials to the `VideoClient` constructor call:

```python
        return VideoClient(
            dashscope_api_key=...,
            # ... existing params ...
            agnes_api_key=cfg.get("agnes", {}).get("api_key") or None,
            agnes_base_url=cfg.get("agnes", {}).get("base_url") or None,
            agnes_local_proxy=local_proxy if cfg.get("agnes", {}).get("use_proxy") else None,
        )
```

**Also modify `VideoClient.__init__` signature** to accept `agnes_api_key`, `agnes_base_url`, `agnes_local_proxy` parameters (see section 3.2 above).

### 3.4 Modified File: `pixelle_video/services/api_services/config.py`

Add one entry to the `_ConfigMeta.__getattr__` mapping (after line 39):

```python
            "AGNES_API_KEY": ("agnes", "api_key", ""),
            "AGNES_BASE_URL": ("agnes", "base_url", ""),
```

### 3.5 Modified File: `pixelle_video/config/schema.py`

Add `agnes` field to `APIProvidersConfig` (after line 58):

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

### 3.6 Summary of All File Changes

| Action | File | Change |
|--------|------|--------|
| **CREATE** | `pixelle_video/services/api_services/video_agnes.py` | New AgnesVideoClient class |
| **MODIFY** | `pixelle_video/services/api_services/video_client.py` | Add import, `__init__` param, instance var, routing branch, `_generate_agnes` method |
| **MODIFY** | `pixelle_video/services/api_media.py` | Add `"agnes"` to `VIDEO_MODELS`, add capability dict, modify `_video_duration` and `_video_options` |
| **MODIFY** | `pixelle_video/services/api_services/config.py` | Add `AGNES_API_KEY` and `AGNES_BASE_URL` to mapping |
| **MODIFY** | `pixelle_video/config/schema.py` | Add `agnes: APIKeyProviderConfig` to `APIProvidersConfig` |

---

## 4. API Contracts

### 4.1 Agnes Video V2.0 Create Task

**Endpoint:** `POST https://apihub.agnes-ai.com/v1/videos`

**Headers:**
```
Authorization: Bearer {api_key}
Content-Type: application/json
```

**Request Body (Text-to-Video):**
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

**Request Body (Image-to-Video):**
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

**Response:**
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

### 4.2 Agnes Video V2.0 Query Result

**Endpoint:** `GET https://apihub.agnes-ai.com/v1/videos/{task_id}`

**Headers:**
```
Authorization: Bearer {api_key}
```

**Success Response:**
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

**Failure Response:**
```json
{
    "code": 40001,
    "message": "Task not found",
    "data": null
}
```

### 4.3 Duration Constraint Detail

| Duration (seconds) | num_frames (at 30fps) | Valid? |
|---|---|---|
| 3 | 90 | No (not multiple of 12) |
| 4 | 120 | Yes |
| 5 | 150 | Yes |
| 10 | 300 | Yes |
| 15 | 450 | Yes |

The `_clamp_duration` method in `AgnesVideoClient` rounds up to the nearest valid multiple of 4 seconds.

---

## 5. Database / Config Changes

### 5.1 Config Schema Change (Pydantic)

The existing `APIKeyProviderConfig` is reused as-is. The new schema entry in `config.yaml` would be:

```yaml
api_providers:
  # ... existing providers ...
  agnes:
    api_key: ""
    base_url: "https://apihub.agnes-ai.com"
    use_proxy: false
```

### 5.2 Example `.env` or `config.yaml`

For a user to enable the Agnes provider, they add:

```yaml
# config.yaml
api_providers:
  agnes:
    api_key: "agnes-api-key-here"
    base_url: "https://apihub.agnes-ai.com"
    use_proxy: false
```

Or via environment variables (which the `_ConfigMeta` layer supports):

```bash
export AGNES_API_KEY="agnes-api-key-here"
export AGNES_BASE_URL="https://apihub.agnes-ai.com"
```

### 5.3 No Database Schema Changes

No database or persistence layer changes are required. The video generation result is stored via the existing `MediaResult` mechanism (file path + duration), identical to all other providers.

---

## 6. Security Considerations

### 6.1 API Key Management

- **Storage:** The Agnes API key is stored in the same `config.yaml` or environment variable pattern as other providers (DashScope, Kling, etc.). It is never logged or printed.
- **Masking:** Existing logging in `video_client.py` line 114-146 prints model input but does NOT print any API keys. The `_ConfigMeta` layer ensures keys are sourced from config, not hardcoded.
- **Fallback:** If `AGNES_API_KEY` is not set, `AgnesVideoClient.__init__` logs a warning but does not raise. The key will be None, and the first API call will fail with a clear authorization error from the provider.

### 6.2 Image Data Handling

- Images are read as raw bytes and base64-encoded **in memory** (no intermediate file).
- The base64 string is passed directly as JSON payload body. It is never written to disk or logged.
- Image paths are validated with `os.path.exists()` before reading.

### 6.3 Network Security

- All API communication uses HTTPS (default base_url is `https://apihub.agnes-ai.com`).
- The existing proxy support (`local_proxy`) is inherited through the `VideoClient` constructor and passed to `AgnesVideoClient`.
- Timeout values are set on all requests (120s for POST, 30s for GET, 600s for download) to prevent hanging connections.

### 6.4 Input Validation

- **Duration:** Clamped to 4-30 seconds, rounded to multiple of 4 via `_clamp_duration()`. Invalid durations are silently corrected rather than rejected.
- **Image path:** Validated to exist before reading. `FileNotFoundError` is raised with a clear message.
- **Ratio:** Passed through to the API; validation against allowed ratios (`16:9`, `9:16`, `1:1`, `4:3`, `3:4`) is handled by the `VIDEO_MODEL_CAPABILITIES` metadata and the upstream `APIProviderMediaService` input validation.

---

## 7. Testing Strategy

### 7.1 Unit Tests

**File:** `tests/test_video_agnes.py` (or integrated into existing `tests/`)

| Test Case | What It Validates |
|-----------|-------------------|
| `test_clamp_duration_valid` | Durations already multiples of 4 pass through unchanged (4, 8, 12, 28) |
| `test_clamp_duration_invalid` | Non-multiples are rounded up (3->4, 5->8, 7->8, 31->30) |
| `test_clamp_duration_bounds` | Below 4 clamps to 4; above 30 clamps to 30 |
| `test_headers_format` | Auth header uses `Bearer {api_key}` format |
| `test_encode_image` | Base64 encoding of a known image produces expected output |
| `test_submit_task_http_error` | Non-200 response raises appropriate error |
| `test_submit_task_missing_task_id` | Missing `task_id` in response raises RuntimeError |
| `test_poll_succeed` | Polling loop exits on SUCCEED status and returns video_url |
| `test_poll_failed` | Polling loop raises RuntimeError on FAILED status |
| `test_poll_timeout` | Polling loop raises TimeoutError after max_polls iterations |
| `test_download_video` | HTTP response body is written correctly to save_path |
| `test_image_not_found` | FileNotFoundError raised for missing image_path |

**Implementation approach:** Use `unittest.mock.patch` to mock `requests.post` and `requests.get` to return controlled JSON responses.

### 7.2 Integration Tests

| Test Case | What It Validates |
|-----------|-------------------|
| `test_video_client_routing` | `VideoClient.generate_video()` routes `model="agnes-video-v2"` to `AgnesVideoClient` |
| `test_api_media_registration` | `APIProviderMediaService.list_workflows()` includes `api/agnes/agnes-video-v2` |
| `test_api_media_capabilities` | `VIDEO_MODEL_CAPABILITIES[("agnes", "agnes-video-v2")]` returns correct metadata |
| `test_duration_normalization` | `_video_duration("agnes", "agnes-video-v2", 7)` returns 8 |

### 7.3 Manual / Smoke Test

A `__main__` block at the bottom of `video_agnes.py` mirrors the existing pattern:

```python
if __name__ == "__main__":
    # Manual smoke test with user-provided credentials
    # Similar to video_dashscope.py lines 570-633
```

### 7.4 Test Coverage of the Routing Chain

```
VideoClient.generate_video(model="agnes-video-v2")
  -> VideoClient._generate_agnes()
    -> AgnesVideoClient.generate_video()
      -> AgnesVideoClient._submit_task()  [POST /v1/videos]
      -> AgnesVideoClient._poll_until_done()  [GET /v1/videos/{task_id}]
      -> AgnesVideoClient._download_video()  [GET video_url]
```

Each step should be independently testable. The `_submit_task`, `_poll_until_done`, and `_download_video` methods are pure side-effect methods that only interact with HTTP, making them straightforward to mock.
