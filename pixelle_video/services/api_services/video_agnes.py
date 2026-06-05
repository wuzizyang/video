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
            f"AgnesVideoClient: Submit task mode={'i2v' if image_path else 't2v'}, "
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
        At 30fps, duration must be such that (duration * 30) % 12 == 0,
        which means duration must be even. We round up to the nearest
        multiple of 4 within the [4, 30] range.
        """
        clamped = max(4, min(duration, 30))
        remainder = clamped % 4
        if remainder != 0:
            clamped = clamped - remainder + 4
        # Re-clamp in case rounding pushed us above 30
        return min(clamped, 30)


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from config import Config

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # -- Test parameters (modify as needed) --
    IMAGE_PATH = "code/result/image/test_avail/test_input.png"
    OUTPUT_PATH = "code/result/video/test_avail/agnes_test_output.mp4"
    PROMPT = "A cat walking on the street at night"
    MODEL = "agnes-video-v2"
    DURATION = 4
    VIDEO_RATIO = "16:9"

    print("=== Agnes Video V2.0 Test ===")
    api_key = Config.AGNES_API_KEY
    base_url = Config.AGNES_BASE_URL

    if not api_key:
        print("X AGNES_API_KEY not set, check your .env config")
        sys.exit(1)

    print(f"  API Key    : {api_key[:6]}***{api_key[-4:]}")
    print(f"  Base URL   : {base_url}")
    print(f"  Output     : {OUTPUT_PATH}")
    print(f"  Model      : {MODEL}")
    print(f"  Duration   : {DURATION}s")
    print(f"  Ratio      : {VIDEO_RATIO}")
    if PROMPT:
        print(f"  Prompt     : {PROMPT[:80]}")
    print("-" * 40)

    try:
        client = AgnesVideoClient(api_key=api_key, base_url=base_url)
        print("OK Client initialized")

        start = time.time()
        video_url = client.generate_video(
            prompt=PROMPT,
            image_path=None,
            save_path=OUTPUT_PATH,
            model=MODEL,
            duration=DURATION,
            video_ratio=VIDEO_RATIO,
        )
        elapsed = time.time() - start

        print(f"OK Video generated in {elapsed:.1f}s")
        print(f"  Remote URL : {video_url}")
        print(f"  Local file : {os.path.abspath(OUTPUT_PATH)}")
        print(f"  File size  : {os.path.getsize(OUTPUT_PATH) / 1024 / 1024:.2f} MB")
    except Exception as e:
        print(f"X Failed: {e}")
        sys.exit(1)
