"""Official LinkedIn REST API native video uploader.

Uploads a local MP4 video to a personal or organization LinkedIn feed via:
  1. POST /rest/videos?action=initializeUpload
  2. PUT  <uploadUrl>  (raw MP4 bytes)
  3. POST /rest/videos?action=finalizeUpload
  4. Poll GET /rest/videos/{urn} briefly until AVAILABLE
  5. POST /rest/posts with content.media.id = <video_urn>

Requires LINKEDIN_ACCESS_TOKEN and LINKEDIN_PERSON_URN (w_member_social scope).
Never logs or exposes tokens.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests


def prepare_linkedin_video(video_path: Path) -> Tuple[Path, bool]:
    """Reframe a 9:16 Short (1080x1920) to a crisp 4:5 (1080x1350) LinkedIn video.

    Crops the 270px YouTube Shorts bottom UI buffer (keeping the top HUD bar,
    main diagram, and bottom caption box 100% intact), then pads lightly with a
    soft matching blur to 4:5 so the video looks zoomed-in, bold, and fits cleanly
    on both LinkedIn desktop modals and mobile feeds.
    Returns (path_to_upload, should_delete_after).
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not video_path.is_file():
        return video_path, False

    fd, out_name = tempfile.mkstemp(prefix="li_4x5_", suffix=".mp4")
    os.close(fd)
    out_path = Path(out_name)

    filter_complex = (
        "[0:v]crop=1080:1650:0:0,split=2[bg][fg];"
        "[bg]scale=1080:1350:force_original_aspect_ratio=increase,crop=1080:1350,boxblur=25:5,eq=brightness=0.05[b];"
        "[fg]scale=-2:1350[f];"
        "[b][f]overlay=(W-w)/2:(H-h)/2,setsar=1[v]"
    )
    cmd = [
        ffmpeg, "-y", "-v", "error",
        "-i", str(video_path),
        "-filter_complex", filter_complex,
        "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-pix_fmt", "yuv420p",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(out_path),
    ]
    try:
        subprocess.run(cmd, check=True, timeout=180)
        if out_path.is_file() and out_path.stat().st_size > 0:
            return out_path, True
    except Exception:
        pass
    out_path.unlink(missing_ok=True)
    return video_path, False


def _api_version() -> str:
    return (
        os.getenv("LINKEDIN_API_VERSION", "").strip()
        or "202610"
    )


def build_linkedin_video_caption(topic: Dict[str, Any]) -> str:
    """Write a clean, LinkedIn-native caption with zero YouTube #Shorts tags."""
    title = str(topic.get("title") or "Everyday Tech Explained").strip()
    hook = str(topic.get("hook") or "").strip()
    summary = str(topic.get("summary") or "").strip()
    takeaway = str(topic.get("takeaway") or "").strip()
    comment_q = str(topic.get("comment_question") or "What's your take?").strip()

    # Use hook as opener when distinct from title so the first line stops scrolling
    opener = hook if hook and hook.lower() != title.lower() else title
    lines = [opener]
    if summary:
        # Keep to first 2 crisp sentences so caption stays punchy beside the video
        sentences = [s.strip() for s in summary.replace("? ", "?|").replace(". ", ".|").split("|") if s.strip()]
        short_summary = " ".join(sentences[:2])
        lines.append("")
        lines.append(short_summary)
    if takeaway:
        lines.append("")
        lines.append(f"Takeaway: {takeaway}")
    if comment_q:
        lines.append("")
        lines.append(comment_q)
    lines.append("")
    lines.append("#Tech #AI #EverydayTech #HowItWorks")
    return "\n".join(lines)[:2800]


class LinkedInVideoPoster:
    BASE_URL = "https://api.linkedin.com/rest"
    CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB

    def __init__(
        self,
        access_token: Optional[str] = None,
        author_urn: Optional[str] = None,
        api_version: Optional[str] = None,
        dry_run: bool = False,
    ):
        self.access_token = (
            access_token if access_token is not None else os.getenv("LINKEDIN_ACCESS_TOKEN", "")
        ).strip()
        self.author_urn = (
            author_urn if author_urn is not None else os.getenv("LINKEDIN_PERSON_URN", "")
        ).strip()
        self.api_version = (api_version or _api_version()).strip()
        self.dry_run = dry_run

    @property
    def is_configured(self) -> bool:
        return bool(self.access_token and self.author_urn)

    def _headers(self, content_type: str = "application/json") -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.access_token}",
            "X-Restli-Protocol-Version": "2.0.0",
            "Linkedin-Version": self.api_version,
            "Content-Type": content_type,
        }

    def post_video(self, video_path: str, caption: str, title: str = "") -> Tuple[bool, str]:
        """Upload a crisp 4:5 LinkedIn-native MP4 and publish a native video post."""
        path = Path(video_path)
        if self.dry_run:
            return True, f"[DRY RUN] LinkedIn video simulated: {path.name} ({caption[:60]}...)"

        if not self.is_configured:
            return False, "LinkedIn secrets not configured (LINKEDIN_ACCESS_TOKEN / LINKEDIN_PERSON_URN)."

        if not path.is_file():
            return False, f"Video file not found: {video_path}"

        upload_path, cleanup_tmp = prepare_linkedin_video(path)
        try:
            return self._upload_and_publish(upload_path, caption, title)
        finally:
            if cleanup_tmp:
                upload_path.unlink(missing_ok=True)

    def _upload_and_publish(self, path: Path, caption: str, title: str = "") -> Tuple[bool, str]:
        file_size = path.stat().st_size
        if file_size <= 0:
            return False, f"Video file is empty: {path}"

        # 1. Initialize video upload
        init_payload = {
            "initializeUploadRequest": {
                "owner": self.author_urn,
                "fileSizeBytes": file_size,
                "uploadCaptions": False,
                "uploadThumbnail": False,
            }
        }
        try:
            init_res = requests.post(
                f"{self.BASE_URL}/videos?action=initializeUpload",
                json=init_payload,
                headers=self._headers(),
                timeout=30,
            )
        except Exception as exc:
            return False, f"LinkedIn init upload network error: {exc}"

        if init_res.status_code not in (200, 201):
            return False, f"LinkedIn init upload failed ({init_res.status_code}): {init_res.text[:300]}"

        init_val = (init_res.json() or {}).get("value") or {}
        video_urn = init_val.get("video", "")
        upload_token = init_val.get("uploadToken", "")
        instructions: List[Dict[str, Any]] = init_val.get("uploadInstructions") or []
        if not video_urn or not instructions:
            return False, "LinkedIn init upload returned incomplete uploadInstructions."

        # 2. Upload MP4 byte ranges
        etags: List[str] = []
        try:
            with open(path, "rb") as fh:
                for inst in instructions:
                    first_byte = int(inst.get("firstByte", 0))
                    last_byte = int(inst.get("lastByte", file_size - 1))
                    upload_url = inst.get("uploadUrl", "")
                    if not upload_url:
                        return False, "LinkedIn upload instruction missing uploadUrl."
                    fh.seek(first_byte)
                    chunk = fh.read(last_byte - first_byte + 1)
                    put_res = requests.put(
                        upload_url,
                        data=chunk,
                        headers={"Content-Type": "application/octet-stream"},
                        timeout=120,
                    )
                    if put_res.status_code not in (200, 201):
                        return False, f"LinkedIn chunk PUT failed ({put_res.status_code}): {put_res.text[:200]}"
                    etag = (put_res.headers.get("ETag") or put_res.headers.get("etag") or "").strip('"')
                    if etag:
                        etags.append(etag)
        except Exception as exc:
            return False, f"LinkedIn video PUT network error: {exc}"

        # 3. Finalize upload
        fin_payload = {
            "finalizeUploadRequest": {
                "video": video_urn,
                "uploadToken": upload_token,
                "uploadedPartIds": etags,
            }
        }
        try:
            fin_res = requests.post(
                f"{self.BASE_URL}/videos?action=finalizeUpload",
                json=fin_payload,
                headers=self._headers(),
                timeout=30,
            )
        except Exception as exc:
            return False, f"LinkedIn finalize upload network error: {exc}"

        if fin_res.status_code not in (200, 201):
            return False, f"LinkedIn finalize failed ({fin_res.status_code}): {fin_res.text[:300]}"

        # 4. Brief poll until video is AVAILABLE (avoids 422 while transcoding)
        encoded_urn = urllib.parse.quote(video_urn, safe="")
        for _ in range(8):
            try:
                st_res = requests.get(
                    f"{self.BASE_URL}/videos/{encoded_urn}",
                    headers=self._headers(),
                    timeout=15,
                )
                if st_res.status_code == 200:
                    status = str((st_res.json() or {}).get("status") or "").upper()
                    if status == "AVAILABLE":
                        break
                    if status in ("PROCESSING_FAILED", "FAILED"):
                        return False, f"LinkedIn video processing failed: {status}"
            except Exception:
                pass
            time.sleep(4)

        # 5. Create LinkedIn Post with native video
        post_payload: Dict[str, Any] = {
            "author": self.author_urn,
            "commentary": caption,
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "content": {
                "media": {
                    "title": (title or "Everyday Tech Explained")[:120],
                    "id": video_urn,
                }
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        try:
            post_res = requests.post(
                f"{self.BASE_URL}/posts",
                json=post_payload,
                headers=self._headers(),
                timeout=30,
            )
        except Exception as exc:
            return False, f"LinkedIn create post network error: {exc}"

        if post_res.status_code in (200, 201):
            post_id = post_res.headers.get("X-RestLi-Id", "published")
            return True, f"Published LinkedIn video post ({post_id})"
        return False, f"LinkedIn create post failed ({post_res.status_code}): {post_res.text[:300]}"
