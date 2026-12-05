import sys
import time
import json
from pathlib import Path
from typing import List, Tuple
from playwright.sync_api import sync_playwright
import config

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

class InstagramAutomater:
    """Automates publishing of 1080x1350 carousel image posts directly to Instagram (@neubench)."""

    def __init__(self, headless: bool = True, dry_run: bool = False):
        self.headless = headless
        self.dry_run = dry_run
        self.user_data_dir = config.BASE_DIR / "instagram_session"
        self.last_outcome_unknown = False
        self.last_message = ""
        self.last_published_url = ""
        self._ensure_cookies()

    def _ensure_cookies(self):
        """Restores cookies from environment variable if missing from disk."""
        import os
        import base64
        env_b64 = os.environ.get("INSTAGRAM_COOKIES_BASE64")
        cookie_file = self.user_data_dir / "cookies.json"
        if env_b64 and not cookie_file.exists():
            try:
                self.user_data_dir.mkdir(parents=True, exist_ok=True)
                raw = base64.b64decode(env_b64).decode("utf-8")
                with open(cookie_file, "w", encoding="utf-8") as f:
                    f.write(raw)
                print("[InstagramAutomater] Restored Instagram session from INSTAGRAM_COOKIES_BASE64")
            except Exception as e:
                print(f"[InstagramAutomater] Failed to restore INSTAGRAM_COOKIES_BASE64: {e}")

    def _cookie_records(self) -> list:
        """Return the stored Instagram cookies as a list of dicts (empty on any error)."""
        cookie_file = self.user_data_dir / "cookies.json"
        if not cookie_file.exists():
            return []
        try:
            with open(cookie_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            raw = data.get("cookies", data) if isinstance(data, dict) else data
            return raw if isinstance(raw, list) else []
        except Exception:
            return []

    def is_session_available(self) -> bool:
        """Validate the saved Instagram session instead of only checking file existence.

        An empty/stale GitHub secret still produces a cookies.json file, which used to
        make the doctor and the publisher claim the account was authenticated. Require
        the real auth cookies, a non-empty value, and a non-expired timestamp.
        """
        cookies = self._cookie_records()
        if not cookies:
            return False
        by_name = {c.get("name"): c for c in cookies if isinstance(c, dict)}
        session = by_name.get("sessionid")
        user_id = by_name.get("ds_user_id")
        if not session or not session.get("value"):
            return False
        if not user_id or not user_id.get("value"):
            return False
        now = time.time()
        for cookie in (session, user_id):
            expires = cookie.get("expires", cookie.get("expirationDate", -1))
            try:
                expires = float(expires)
            except (TypeError, ValueError):
                expires = -1
            # Negative/unknown expiry means a session cookie with no set end date.
            if expires > 0 and expires <= now:
                return False
        return True

    def _await_share_confirmation(self, page, timeout_ms: int) -> bool:
        """Return True only on an explicit Instagram publish confirmation.

        The old implementation returned True whenever the composer dialog closed,
        which also happened on upload errors and login challenges — producing false
        "published" entries in studio_history.json.
        """
        deadline = time.time() + (timeout_ms / 1000)
        # Explicit confirmation text only. Generic words like "shared" or "view post"
        # appear all over the home feed and caused false positives.
        phrases = (
            "your post has been shared",
            "your reel has been shared",
            "your post has been published",
            "your reel has been published",
            "post shared",
            "reel shared",
        )
        self.last_published_url = ""
        while time.time() < deadline:
            try:
                url = page.url.lower()
                if "create" not in url and ("/reel/" in url or "/p/" in url):
                    self.last_published_url = page.url
                    return True
            except Exception:
                pass
            try:
                body = page.locator("body").inner_text(timeout=2000).lower()
                if any(phrase in body for phrase in phrases):
                    return True
            except Exception:
                pass
            page.wait_for_timeout(1000)
        return False

    def _verify_published_url(self, page, url: str) -> bool:
        """Verify a captured reel/post URL actually resolves to the new content."""
        if not url:
            # Confirmation came from an explicit toast with no canonical URL.
            return True
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if response is not None and response.status >= 400:
                return False
            page.wait_for_timeout(2500)
            text = page.locator("body").inner_text(timeout=5000).lower()
            if "page isn't available" in text or "page not found" in text:
                return False
            return "/reel/" in page.url.lower() or "/p/" in page.url.lower()
        except Exception:
            # A navigation error is inconclusive, not proof of failure.
            return True

    def _session_requires_relogin(self, page) -> bool:
        """Detect Instagram's 'Continue as <account>' re-auth picker.

        Expired-invalid sessions often keep cookies with future expiry dates,
        so an offline cookie check alone cannot catch this. The page shows an
        account picker instead of the Create control.
        """
        try:
            picker = page.locator('[role="button"][aria-label^="Continue"]').count() > 0
            create = page.locator('svg[aria-label="New post"]').count() > 0
            return picker and not create
        except Exception:
            return False

    def _select_crop_ratio(self, page, preferred_ratios: List[str]):
        """Selects aspect ratio in Instagram web composer to avoid automatic square cropping."""
        try:
            crop_trigger = page.locator('div[role="dialog"] svg[aria-label="Select crop"], div[role="dialog"] button:has(svg[aria-label="Select crop"]), div[role="dialog"] svg[aria-label="Crop"]').first
            if crop_trigger.is_visible(timeout=3000):
                crop_trigger.click()
                page.wait_for_timeout(800)
                selected = False
                for ratio in preferred_ratios:
                    opt = page.locator(f'div[role="dialog"] span:text-is("{ratio}"), div[role="dialog"] button:has-text("{ratio}"), div[role="dialog"] div:text-is("{ratio}")').first
                    if opt.is_visible(timeout=1500):
                        opt.click()
                        page.wait_for_timeout(800)
                        print(f"[InstagramAutomater] ✅ Set aspect ratio to {ratio}")
                        selected = True
                        break
                if not selected:
                    crop_trigger.click()
                    page.wait_for_timeout(400)
        except Exception as ex:
            print(f"[InstagramAutomater] Aspect ratio selection note: {ex}")

    def post_carousel(self, image_paths: List[str], caption: str) -> Tuple[bool, str]:
        """Publishes multi-slide carousel images to Instagram (@neubench)."""
        self.last_outcome_unknown = False
        self.last_message = ""
        if self.dry_run:
            print(f"[InstagramAutomater] [DRY RUN] Would post {len(image_paths)} slides with caption: {caption[:60]}...")
            return True, f"Simulated Instagram carousel ({len(image_paths)} slides)"

        if not self.is_session_available():
            return False, "Instagram session not authenticated. Run 'python main.py login-instagram'."

        valid_images = [str(Path(p).resolve()) for p in image_paths if Path(p).exists()]
        if not valid_images:
            return False, "No valid image files provided for Instagram carousel."

        cookie_file = self.user_data_dir / "cookies.json"

        with sync_playwright() as p:
            args = [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-infobars"
            ]
            browser = p.chromium.launch(
                headless=self.headless,
                args=args
            )
            context = browser.new_context(
                viewport={"width": 1280, "height": 900},
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )

            # Restore cookies if present
            if cookie_file.exists():
                try:
                    with open(cookie_file, "r", encoding="utf-8") as f:
                        c_data = json.load(f)
                        raw_cookies = c_data.get("cookies", c_data) if isinstance(c_data, dict) else c_data
                        if isinstance(raw_cookies, list):
                            context.add_cookies(raw_cookies)
                except Exception as e:
                    print(f"[InstagramAutomater] Cookie restore note: {e}")

            page = context.new_page()

            try:
                print("[InstagramAutomater] Navigating to https://www.instagram.com/ ...")
                page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=40000)
                page.wait_for_timeout(4000)
                if "login" in page.url.lower():
                    return False, "Instagram session expired or requires login."
                if self._session_requires_relogin(page):
                    msg = (
                        "Instagram session requires re-login: account picker shown. "
                        "Run 'python scripts/login_instagram.py' and refresh INSTAGRAM_COOKIES_BASE64."
                    )
                    print(f"[InstagramAutomater] ❌ {msg}")
                    self.last_outcome_unknown = False
                    self.last_message = msg
                    return False, msg

                # Dismiss 'Not Now' notification popups
                for dismiss_text in ["Not Now", "Cancel", "Decline optional cookies"]:
                    try:
                        btn = page.locator(f'button:has-text("{dismiss_text}")')
                        if btn.is_visible(timeout=1500):
                            btn.click()
                            page.wait_for_timeout(1000)
                    except Exception:
                        pass

                # 1. Click Create button in navigation menu
                print("[InstagramAutomater] Opening Create menu...")
                create_link = page.locator('svg[aria-label="New post"]').locator('xpath=ancestor::a | ancestor::div[role="button"]').first
                create_link.click()
                page.wait_for_timeout(1500)

                # 2. Click 'Post' option in the Create dropdown
                post_item = page.locator('span:text-is("Post")').first
                post_item.wait_for(state="visible", timeout=10000)
                post_item.click()
                page.wait_for_timeout(2500)

                # 3. Upload images
                print(f"[InstagramAutomater] Uploading {len(valid_images)} carousel slides...")
                file_input = page.locator('div[role="dialog"] input[type="file"], input[type="file"]').first
                file_input.wait_for(state="attached", timeout=15000)
                file_input.set_input_files(valid_images)
                page.wait_for_timeout(4000)

                # 3b. Select Original / 4:5 aspect ratio so slides are never cropped
                self._select_crop_ratio(page, ["Original", "4:5"])

                # 4. First 'Next' button (Top right of dialog: Crop step)
                next_btn = page.locator('div[role="dialog"] div:text-is("Next"), div[role="dialog"] button:has-text("Next")').last
                next_btn.click()
                page.wait_for_timeout(3500)

                # 5. Second 'Next' button (Filters step)
                next_btn2 = page.locator('div[role="dialog"] div:text-is("Next"), div[role="dialog"] button:has-text("Next")').last
                next_btn2.click()
                page.wait_for_timeout(3500)

                # 6. Write caption in dialog textbox
                print("[InstagramAutomater] Entering caption...")
                caption_area = page.locator('div[role="dialog"] [aria-label*="caption" i], div[role="dialog"] div[role="textbox"]').first
                caption_area.click()
                page.wait_for_timeout(500)
                caption_area.fill(caption)
                page.wait_for_timeout(1500)

                # 6b. Advanced Settings: Hide Like and View Counts by default
                try:
                    print("[InstagramAutomater] Enabling 'Hide like and view counts' in Advanced settings...")
                    adv_btn = page.locator('div[role="dialog"] span:has-text("Advanced settings"), div[role="dialog"] div:has-text("Advanced settings")').last
                    if adv_btn.count() > 0:
                        adv_btn.click()
                        page.wait_for_timeout(1000)
                        # Locate the toggle checkbox/switch for hiding like count
                        hide_likes_switch = page.locator('div[role="dialog"] input[type="checkbox"], div[role="dialog"] [role="switch"]').first
                        if hide_likes_switch.count() > 0:
                            is_checked = hide_likes_switch.is_checked() if hasattr(hide_likes_switch, 'is_checked') else False
                            if not is_checked:
                                hide_likes_switch.click()
                                print("[InstagramAutomater] ✅ Hidden like and view counts enabled.")
                except Exception as ex:
                    print(f"[InstagramAutomater] Note on advanced settings toggle: {ex}")

                # 7. Click 'Share' button (robust selectors + force fallback)
                print("[InstagramAutomater] Clicking Share button...")
                share_selectors = [
                    'div[role="dialog"] button:has-text("Share")',
                    'div[role="dialog"] div:text-is("Share")',
                    'div[role="dialog"] [role="button"]:has-text("Share")',
                    'button[type="submit"]:has-text("Share")',
                    'a:has-text("Share")',
                ]
                share_btn = None
                for s in share_selectors:
                    loc = page.locator(s).last
                    if loc.count() > 0 and loc.is_visible():
                        share_btn = loc
                        break
                if not share_btn:
                    share_btn = page.locator('div[role="dialog"] button:has-text("Share")').last
                try:
                    share_btn.click()
                except Exception:
                    share_btn.click(force=True)

                # 8. Await post confirmation
                print("[InstagramAutomater] Waiting for upload confirmation...")
                if not self._await_share_confirmation(page, 45000):
                    self.last_outcome_unknown = True
                    self.last_message = "Instagram carousel submission was not confirmed; retry blocked."
                    return False, self.last_message
                if not self._verify_published_url(page, getattr(self, "last_published_url", "")):
                    self.last_outcome_unknown = True
                    self.last_message = "Instagram carousel URL did not resolve; retry blocked."
                    return False, self.last_message

                print("[InstagramAutomater] ✅ Successfully published carousel to Instagram (@neubench)!")
                self.last_message = "Published carousel to Instagram (@neubench)"
                return True, self.last_message

            except Exception as e:
                print(f"[InstagramAutomater] ❌ Publish failed: {e}")
                self.last_message = f"Instagram publish error: {e}"
                return False, self.last_message
            finally:
                context.close()
                browser.close()

    def post_reel(self, video_path: str, caption: str) -> Tuple[bool, str]:
        """Publishes a 9:16 vertical video reel directly to Instagram (@neubench)."""
        self.last_outcome_unknown = False
        self.last_message = ""
        if self.dry_run:
            print(f"[InstagramAutomater] [DRY RUN] Would post Reel: {video_path} with caption: {caption[:60]}...")
            return True, "Simulated Instagram Reel"

        if not self.is_session_available():
            return False, "Instagram session not authenticated. Run 'python main.py login-instagram'."

        resolved_video = Path(video_path).resolve()
        if not resolved_video.exists():
            return False, f"Video file not found: {video_path}"

        cookie_file = self.user_data_dir / "cookies.json"

        with sync_playwright() as p:
            args = [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-infobars"
            ]
            browser = p.chromium.launch(
                headless=self.headless,
                args=args
            )
            context = browser.new_context(
                viewport={"width": 1280, "height": 900},
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )

            if cookie_file.exists():
                try:
                    with open(cookie_file, "r", encoding="utf-8") as f:
                        c_data = json.load(f)
                        raw_cookies = c_data.get("cookies", c_data) if isinstance(c_data, dict) else c_data
                        if isinstance(raw_cookies, list):
                            context.add_cookies(raw_cookies)
                except Exception as e:
                    print(f"[InstagramAutomater] Cookie restore note: {e}")

            page = context.new_page()

            try:
                print("[InstagramAutomater] Navigating to https://www.instagram.com/ ...")
                page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=40000)
                page.wait_for_timeout(4000)
                if "login" in page.url.lower():
                    return False, "Instagram session expired or requires login."
                if self._session_requires_relogin(page):
                    msg = (
                        "Instagram session requires re-login: account picker shown. "
                        "Run 'python scripts/login_instagram.py' and refresh INSTAGRAM_COOKIES_BASE64."
                    )
                    print(f"[InstagramAutomater] ❌ {msg}")
                    self.last_outcome_unknown = False
                    self.last_message = msg
                    return False, msg

                for dismiss_text in ["Not Now", "Cancel", "Decline optional cookies"]:
                    try:
                        btn = page.locator(f'button:has-text("{dismiss_text}")')
                        if btn.is_visible(timeout=1500):
                            btn.click()
                            page.wait_for_timeout(1000)
                    except Exception:
                        pass

                # 1. Click Create button in navigation menu
                print("[InstagramAutomater] Opening Create menu...")
                create_link = page.locator('svg[aria-label="New post"]').locator('xpath=ancestor::a | ancestor::div[role="button"]').first
                create_link.click()
                page.wait_for_timeout(1500)

                # 2. Click 'Post' option
                post_item = page.locator('span:text-is("Post")').first
                if post_item.is_visible(timeout=5000):
                    post_item.click()
                    page.wait_for_timeout(2500)

                # 3. Upload Reel Video
                print(f"[InstagramAutomater] Uploading Reel video: {resolved_video.name}...")
                file_input = page.locator('div[role="dialog"] input[type="file"], input[type="file"]').first
                file_input.wait_for(state="attached", timeout=15000)
                file_input.set_input_files(str(resolved_video))
                page.wait_for_timeout(6000)

                # Dismiss 'Video posts are now shared as reels' notice if it appears
                try:
                    ok_btn = page.locator('div[role="dialog"] button:has-text("OK"), button:has-text("OK")').first
                    if ok_btn.is_visible(timeout=3000):
                        ok_btn.click()
                        page.wait_for_timeout(1500)
                except Exception:
                    pass

                # 3b. Select 9:16 / Original vertical aspect ratio so Reel is never cropped to square
                self._select_crop_ratio(page, ["9:16", "Original"])

                # 4. First 'Next' button (Crop/Ratio step)
                next_btn = page.locator('div[role="dialog"] div:text-is("Next"), div[role="dialog"] button:has-text("Next")').last
                next_btn.click()
                page.wait_for_timeout(3500)

                # 5. Second 'Next' button (Cover frame / Audio step)
                next_btn2 = page.locator('div[role="dialog"] div:text-is("Next"), div[role="dialog"] button:has-text("Next")').last
                next_btn2.click()
                page.wait_for_timeout(3500)

                # 6. Write caption
                print("[InstagramAutomater] Entering caption...")
                caption_area = page.locator('div[role="dialog"] [aria-label*="caption" i], div[role="dialog"] div[role="textbox"]').first
                caption_area.click()
                page.wait_for_timeout(500)
                caption_area.fill(caption)
                page.wait_for_timeout(1500)

                # 6b. Hide Like and View counts
                try:
                    print("[InstagramAutomater] Enabling 'Hide like and view counts' in Advanced settings...")
                    adv_btn = page.locator('div[role="dialog"] span:has-text("Advanced settings"), div[role="dialog"] div:has-text("Advanced settings")').last
                    if adv_btn.count() > 0:
                        adv_btn.click()
                        page.wait_for_timeout(1000)
                        hide_likes_switch = page.locator('div[role="dialog"] input[type="checkbox"], div[role="dialog"] [role="switch"]').first
                        if hide_likes_switch.count() > 0:
                            is_checked = hide_likes_switch.is_checked() if hasattr(hide_likes_switch, 'is_checked') else False
                            if not is_checked:
                                hide_likes_switch.click()
                                print("[InstagramAutomater] ✅ Hidden like and view counts enabled for Reel.")
                except Exception as ex:
                    print(f"[InstagramAutomater] Note on advanced settings: {ex}")

                # 6c. Enable 'Share to Threads' if option is present
                try:
                    threads_selectors = [
                        'div[role="dialog"] [role="switch"]:near(:text("Threads"))',
                        'div[role="dialog"] label:has-text("Threads")',
                        'div[role="dialog"] span:has-text("Share to Threads")',
                        'div[role="dialog"] div:has-text("Share to Threads")',
                        'div[role="dialog"] span:has-text("Threads")'
                    ]
                    for t_sel in threads_selectors:
                        threads_elem = page.locator(t_sel).first
                        if threads_elem.is_visible(timeout=1500):
                            sw = threads_elem.locator('[role="switch"], input[type="checkbox"]').first
                            target = sw if sw.is_visible(timeout=500) else threads_elem
                            is_checked = target.is_checked() if hasattr(target, 'is_checked') else (target.get_attribute("aria-checked") == "true")
                            if not is_checked:
                                target.click()
                                page.wait_for_timeout(800)
                                print("[InstagramAutomater] ✅ 'Share to Threads' option enabled for Reel!")
                            break
                except Exception as ex:
                    print(f"[InstagramAutomater] Note on Threads toggle: {ex}")

                # 7. Click 'Share' button (robust selectors + force fallback)
                print("[InstagramAutomater] Clicking Share button...")
                share_selectors = [
                    'div[role="dialog"] button:has-text("Share")',
                    'div[role="dialog"] div:text-is("Share")',
                    'div[role="dialog"] [role="button"]:has-text("Share")',
                    'button[type="submit"]:has-text("Share")',
                    'a:has-text("Share")',
                ]
                share_btn = None
                for s in share_selectors:
                    loc = page.locator(s).last
                    if loc.count() > 0 and loc.is_visible():
                        share_btn = loc
                        break
                if not share_btn:
                    share_btn = page.locator('div[role="dialog"] button:has-text("Share")').last
                try:
                    share_btn.click()
                except Exception:
                    share_btn.click(force=True)

                # Handle potential "Video posts are now shared as reels" intermediate confirmation
                try:
                    reels_modal = page.locator('div[role="dialog"] button:has-text("OK"), div[role="dialog"] button:has-text("Continue")').first
                    if reels_modal.is_visible(timeout=2500):
                        reels_modal.click()
                        page.wait_for_timeout(1000)
                except Exception:
                    pass

                # 8. Await post confirmation (up to 120s for video transcoding & upload)
                print("[InstagramAutomater] Waiting for Reel upload confirmation (up to 120s)...")
                if not self._await_share_confirmation(page, 120000):
                    self.last_outcome_unknown = True
                    self.last_message = "Instagram Reel submission was not confirmed; retry blocked."
                    return False, self.last_message
                if not self._verify_published_url(page, getattr(self, "last_published_url", "")):
                    self.last_outcome_unknown = True
                    self.last_message = "Instagram Reel URL did not resolve; retry blocked."
                    return False, self.last_message

                print("[InstagramAutomater] ✅ Successfully published Reel to Instagram (@neubench)!")
                self.last_message = "Published Reel to Instagram (@neubench)"
                return True, self.last_message

            except Exception as e:
                print(f"[InstagramAutomater] ❌ Reel publish failed: {e}")
                self.last_message = f"Instagram Reel error: {e}"
                return False, self.last_message
            finally:
                context.close()
                browser.close()

