**Implementation Plan: Agnes Video V2.0 Integration**

---

### 1. Add Agnes Config Schema and Config Meta Entry

- [x] Add `agnes: APIKeyProviderConfig` field to the `APIProvidersConfig` class in `schema.py`, following the same pattern as the existing `openai`, `dashscope`, and `deepseek` fields.
- [x] Add `AGNES_API_KEY` and `AGNES_BASE_URL` entries to the `_ConfigMeta.__getattr__` mapping in `config.py`, using provider `("agnes", "api_key", "")` and `("agnes", "base_url", "")` respectively.
- _Requirements: [FR-007](FR-007)_

---

### 2. Create Standalone AgnesVideoClient

- [x] Create the file `pixelle_video/services/api_services/video_agnes.py` with the `AgnesVideoClient` class, following the established pattern from `video_seedance.py` and `video_kling.py`.
- [x] Implement `__init__` accepting `api_key`, `base_url`, `local_proxy`, `poll_interval`, and `max_polls`, with fallback to environment variables `AGNES_API_KEY` and `AGNES_BASE_URL`.
- [x] Implement `_headers()` returning Bearer token auth headers and `_proxies()` returning proxy dict when `local_proxy` is set.
- [x] Implement `_submit_task()` that dispatches to `POST /v1/videos` with either t2v mode (text only) or i2v mode (image as base64), respecting `negative_prompt` and `seed` when provided.
- [x] Implement `_poll_until_done()` that polls `GET /v1/videos/{task_id}` with configurable interval/max_polls, handling both flat and nested `data` response patterns, recognizing status values `SUCCEED/SUCCESS/succeed/success/done` for success and `FAILED/FAIL/failed/fail/error` for failure.
- [x] Implement `_download_video()` that streams download from `video_url` to local `save_path` with chunked writing.
- [x] Implement `_encode_image()` that reads a local image file and returns base64-encoded string without data URI prefix.
- [x] Implement `_clamp_duration()` that clamps duration to [4, 30] seconds and rounds up to nearest multiple of 4.
- [x] Add a `__main__` block with a manual smoke test following the pattern in `video_seedance.py` lines 179-239.
- _Requirements: [FR-001](FR-001), [FR-002](FR-002), [FR-003](FR-003), [FR-004](FR-004), [FR-005](FR-005), [FR-008](FR-008), [FR-009](FR-009)_

---

### 3. Add Agnes Routing to VideoClient

- [x] Add `from .video_agnes import AgnesVideoClient` to the import block in `video_client.py` (in the existing try/except block around line 13-20).
- [x] Add three new constructor parameters to `VideoClient.__init__`: `agnes_api_key`, `agnes_base_url`, `agnes_local_proxy`.
- [x] Instantiate `AgnesVideoClient` as `self.agnes_client` in `__init__`, sourcing credentials from constructor params, then `Config.AGNES_API_KEY`/`Config.AGNES_BASE_URL`, then environment variables.
- [x] Add a new routing branch in `generate_video`: `elif "agnes" in model_lower:` that calls `self._generate_agnes(...)`.
- [x] Add the `_generate_agnes()` method that delegates to `self.agnes_client.generate_video()` with matching parameters.
- _Requirements: [FR-006](FR-006)_

---

### 4. Register Agnes in APIProviderMediaService

- [x] Add `"agnes": ["agnes-video-v2"]` to the `VIDEO_MODELS` dictionary in `api_media.py`.
- [x] Add `("agnes", "agnes-video-v2")` entry to `VIDEO_MODEL_CAPABILITIES` with correct `ability_type`, `ability_types`, `adapter_ability_types`, `input_modalities`, `adapter_input_modalities`, `duration` (min: 4, max: 30), `resolutions` (720P, 1080P), `ratios` (16:9, 9:16, 1:1, 4:3, 3:4), `fps: 30`, `format: "mp4"`, and `contract_issues` documenting duration multiples and response structure variability.
- [x] Add Agnes case to `_video_duration`: `if provider == "agnes": return min(max(duration, 4), 30)`.
- [x] Add Agnes case to `_video_options`: `elif provider == "agnes": pass` (no provider-specific extra options beyond standard ones).
- [x] Add Agnes credentials to `_create_video_client()`: pass `agnes_api_key`, `agnes_base_url`, `agnes_local_proxy` from config to the `VideoClient` constructor.
- _Requirements: [FR-006](FR-006), [FR-009](FR-009)_

---

### 5. Write Unit Tests for AgnesVideoClient

- [x] Create `tests/test_video_agnes.py` (or integrate into existing test structure) with the following test cases using `unittest.mock.patch` to mock `requests.post` and `requests.get`:
  - [x] `test_clamp_duration_valid`: Durations already multiples of 4 (4, 8, 12, 28) pass through unchanged.
  - [x] `test_clamp_duration_invalid`: Non-multiples are rounded up (3->4, 5->8, 7->8, 31->30).
  - [x] `test_clamp_duration_bounds`: Below 4 clamps to 4; above 30 clamps to 30.
  - [x] `test_headers_format`: Auth header uses `Bearer {api_key}` format with correct Content-Type.
  - [x] `test_submit_task_http_error`: Non-200 response raises appropriate HTTP error.
  - [x] `test_submit_task_missing_task_id`: Missing `task_id` in response raises `RuntimeError`.
  - [x] `test_submit_task_t2v_payload`: Verify t2v mode sends correct JSON payload without image field.
  - [x] `test_submit_task_i2v_payload`: Verify i2v mode sends correct JSON payload with base64 image field.
  - [x] `test_poll_succeed`: Polling loop exits on SUCCEED status and returns video_url.
  - [x] `test_poll_failed`: Polling loop raises `RuntimeError` on FAILED status with error message.
  - [x] `test_poll_timeout`: Polling loop raises `TimeoutError` after max_polls iterations.
  - [x] `test_download_video`: HTTP response body is written correctly to save_path.
  - [x] `test_image_not_found`: `FileNotFoundError` raised for missing image_path.
  - [x] `test_api_key_missing`: No `RuntimeError` raised at init, but warning logged (API call will fail).
- _Requirements: [FR-001](FR-001), [FR-002](FR-002), [FR-005](FR-005), [FR-010](FR-010)_

---

### 6. Write Integration Tests for Routing and Registration

- [x] Write integration tests verifying the full routing chain:
  - [x] `test_video_client_routing`: `VideoClient.generate_video()` with `model="agnes-video-v2"` routes to `AgnesVideoClient`.
  - [x] `test_api_media_registration`: `APIProviderMediaService.list_workflows()` includes `api/agnes/agnes-video-v2`.
  - [x] `test_api_media_capabilities`: `VIDEO_MODEL_CAPABILITIES[("agnes", "agnes-video-v2")]` returns correct metadata (ability types, duration range, ratios, fps).
  - [x] `test_duration_normalization`: `_video_duration("agnes", "agnes-video-v2", 7)` returns 7, `_video_duration("agnes", "agnes-video-v2", 3)` returns 4.
  - [x] `test_video_client_constructor`: `VideoClient` accepts `agnes_api_key`, `agnes_base_url`, `agnes_local_proxy` parameters without error.
- _Requirements: [FR-001](FR-001), [FR-002](FR-002), [FR-003](FR-003), [FR-004](FR-004), [FR-006](FR-006), [FR-008](FR-008), [FR-009](FR-009)_

---

### 7. Edge Case and Error Handling Verification

- [x] Verify error handling for the following edge cases as documented in the requirements:
  - [x] Rate limit (HTTP 429): `requests.post/gets raise_for_status()` will propagate `HTTPError` with status 429, which the upstream `_generate_video` in `api_media.py` will surface to the user.
  - [x] Content inspection failure: `_is_content_inspection_error()` in `api_media.py` checks for markers like "inappropriate content", "content inspection", etc. Ensure Agnes error responses with these markers trigger the retry-with-neutralized-prompt flow.
  - [x] Invalid API key: `raise_for_status()` will raise `HTTPError` with status 401, which is surfaced as a clear error to the user.
  - [x] Network timeout: The 120s POST timeout, 30s GET timeout, and 600s download timeout are set in `AgnesVideoClient`. Ensure `TimeoutError` propagates correctly to the caller.
- [x] Update contract_issues in `VIDEO_MODEL_CAPABILITIES` to note keyframe mode is not yet exposed.
- _Requirements: [FR-010](FR-010), [FR-003](FR-003)_
