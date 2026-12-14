#!/usr/bin/env python3
"""Generate Clipchamp voiceovers by driving a persistent Chrome profile via Playwright."""

from __future__ import annotations

import argparse
import asyncio
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from browser import (  # noqa: E402
    GOOGLE_REJECTED_ROUTE,
    AuthRejectedError,
    BrowserContextHandle,
    BrowserError,
    channel_for_profile,
    default_profile_dir,
    default_window_mode,
    find_chrome_executable,
    find_cookies_file,
    installed_chromium_version,
    is_playwright_chrome_channel_available,
    profile_last_version,
    read_browser_strategy,
    run_bare_chrome_login,
    write_browser_strategy,
)

CLIPCHAMP_HOME_URL = "https://app.clipchamp.com/consumer/home"
DEFAULT_LANGUAGE = "中文（普通话，简体）"
BUNDLED_VOICES = Path(__file__).resolve().parent.parent / "data" / "voices-zh-CN.json"


class AuthRequiredError(RuntimeError):
    """Clipchamp redirected to sign-in."""


# ---------------------------------------------------------------------------
# Local voice cache (offline-capable, no browser required)
# ---------------------------------------------------------------------------


def cache_path(language: str) -> Path:
    root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    key = hashlib.sha256(language.encode("utf-8")).hexdigest()
    return root / "clipchamp-tts" / "voices" / (key + ".json")


def load_cache(path: Path, language: str) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (
            data["language"]["label"] != language
            or not isinstance(data["voices"], list)
            or not data["voices"]
            or not all(
                isinstance(v, dict)
                and isinstance(v.get("id"), str)
                and isinstance(v.get("label"), str)
                for v in data["voices"]
            )
            or not isinstance(data["captured_at"], str)
        ):
            return None
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_cache(language: str, data: dict[str, Any]) -> None:
    path = cache_path(language)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Clipchamp DOM helpers (Playwright)
# ---------------------------------------------------------------------------


def _is_login_url(url: str) -> bool:
    lower = url.lower()
    return any(
        marker in lower
        for marker in (
            "login.live.com",
            "login.microsoftonline.com",
            "accounts.google.com",
            "app.clipchamp.com/login",
            "app.clipchamp.com/signup",
        )
    )


async def read_js(page: Any, expr: str) -> Any:
    return await page.evaluate(f"() => ({expr})")


async def wait_for(
    page: Any,
    expression: str,
    description: str,
    seconds: int = 60,
    *,
    fail_on_login: bool = False,
) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if fail_on_login and _is_login_url(page.url):
            raise AuthRequiredError(
                "Clipchamp redirected to sign-in. "
                "Please run `python3 scripts/clipchamp_tts.py login` once to sign in and save the browser profile."
            )
        try:
            if await read_js(page, expression):
                return
        except Exception:
            pass
        await asyncio.sleep(1.0)
    raise RuntimeError(
        f"Timed out waiting for {description}; check the Clipchamp page, login, or service status ({page.url})."
    )


async def click_css(page: Any, css: str, timeout_ms: int = 15_000) -> None:
    await page.locator(css).first.click(timeout=timeout_ms)


async def read_options(page: Any) -> list[dict[str, str]]:
    return await page.evaluate(
        """() => Array.from(
            document.querySelectorAll('[role="option"]'),
            (e) => ({ id: e.id || '', label: (e.innerText || '').trim().split('\\n')[0] })
        )"""
    )


async def open_options(page: Any, selector: str, kind: str) -> None:
    for attempt in range(2):
        await click_css(page, selector)
        try:
            await wait_for(
                page,
                'document.querySelectorAll("[role=option]").length > 0',
                f"{kind} options",
                15,
            )
            return
        except RuntimeError:
            if attempt:
                raise
            expanded = await page.evaluate(
                '(sel) => document.querySelector(sel)?.getAttribute("aria-expanded")',
                selector,
            )
            if expanded == "true":
                await page.keyboard.press("Escape")
                await asyncio.sleep(0.3)


async def choose(page: Any, selector: str, wanted: str, kind: str) -> dict[str, Any]:
    current = await page.evaluate("(sel) => document.querySelector(sel)?.value", selector)
    if kind == "language" and current == wanted:
        return {"id": None, "label": current}
    await open_options(page, selector, kind)
    entries = await read_options(page)
    exact = [
        x
        for x in entries
        if wanted.casefold() in (x["id"].casefold(), x["label"].casefold())
    ]
    if kind == "language" and len(exact) > 1 and len({x["label"] for x in exact}) == 1:
        exact = exact[:1]
    if len(exact) != 1:
        matches = [
            x for x in entries if wanted.casefold() in (x["id"] + " " + x["label"]).casefold()
        ]
        candidates = matches or (entries if kind in ("emotion", "pitch") else [])
        raise RuntimeError(
            f"{kind} must match one exact displayed name or option ID; "
            f"candidates: {json.dumps(candidates[:20], ensure_ascii=False)}"
        )
    entry = exact[0]
    if not entry["id"]:
        raise RuntimeError(f"{kind} option has no stable ID.")
    opt_selector = f'[role="option"][id={json.dumps(entry["id"], ensure_ascii=False)}]'
    await click_css(page, opt_selector)
    await asyncio.sleep(0.3)
    actual = await page.evaluate("(sel) => document.querySelector(sel)?.value", selector)
    if actual != entry["label"]:
        raise RuntimeError(
            f"{kind} selection did not stick: expected {entry['label']!r}, got {actual!r}"
        )
    return entry


async def open_advanced(page: Any) -> None:
    selector = "#property-panel-tts-advanced-settings button"
    await wait_for(
        page,
        '!!document.querySelector("#property-panel-tts-advanced-settings button")',
        "advanced settings",
    )
    expanded = await page.evaluate(
        '() => document.querySelector("#property-panel-tts-advanced-settings button")?.getAttribute("aria-expanded")'
    )
    if expanded != "true":
        await click_css(page, selector)
        await asyncio.sleep(0.3)


async def setting_options(page: Any, selector: str) -> list[str]:
    exists = await page.evaluate("(sel) => !!document.querySelector(sel)", selector)
    if not exists:
        return []
    await open_options(page, selector, "setting")
    result = await read_options(page)
    await page.keyboard.press("Escape")
    await asyncio.sleep(0.2)
    return [x["label"] for x in result]


async def set_speed(page: Any, speed: str) -> float:
    selector = '[data-testid="voice-pace-slider"]'
    state_js = """() => {
        const e = document.querySelector('[data-testid="voice-pace-slider"]');
        if (!e) return null;
        return {
            now: e.getAttribute('aria-valuenow'),
            min: e.getAttribute('aria-valuemin'),
            max: e.getAttribute('aria-valuemax'),
            position: e.value,
            positionMax: e.max,
        };
    }"""
    state = await page.evaluate(state_js)
    if not state:
        raise RuntimeError("Speed control is unavailable for this voice.")
    target = Decimal(speed)
    if not target.is_finite() or not Decimal(state["min"]) <= target <= Decimal(state["max"]):
        raise RuntimeError(f"Speed must be between {state['min']} and {state['max']}.")

    slider = page.locator(selector).first
    await slider.focus(timeout=10_000)
    await page.keyboard.press("Home")
    await asyncio.sleep(0.1)

    max_steps = min(int(state["positionMax"]) + 2, 101)
    for _ in range(max_steps):
        state = await page.evaluate(state_js)
        actual = Decimal(state["now"])
        if actual == target:
            return float(actual)
        if actual > target:
            break
        await page.keyboard.press("ArrowRight")
        await asyncio.sleep(0.05)

    raise RuntimeError(
        f"Speed {speed} is not an available slider value; choose an available increment in Clipchamp."
    )


async def get_advanced_settings(page: Any) -> dict[str, Any]:
    await open_advanced(page)
    emotion = await setting_options(page, '[data-testid="voice-emotion-dropdown"]')
    pitch = await setting_options(page, '[data-testid="voice-pitch-dropdown"]')
    speed = await page.evaluate(
        """() => {
            const e = document.querySelector('[data-testid="voice-pace-slider"]');
            return e ? {
                min: e.getAttribute('aria-valuemin'),
                max: e.getAttribute('aria-valuemax'),
                current: e.getAttribute('aria-valuenow'),
            } : null;
        }"""
    )
    return {"emotions": emotion, "pitches": pitch, "speed": speed}


def _normalize_text(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


async def fill_text_and_verify(page: Any, selector: str, text: str) -> None:
    expected = _normalize_text(text)
    loc = page.locator(selector).first
    await loc.click(timeout=15_000)
    await page.keyboard.press("ControlOrMeta+a")
    await page.keyboard.press("Backspace")

    try:
        await loc.fill(text, timeout=15_000)
    except Exception:
        await page.keyboard.insert_text(text)

    await asyncio.sleep(0.3)
    actual_raw = await page.evaluate(
        "(sel) => { const e = document.querySelector(sel); return e ? (e.innerText || e.textContent || '') : ''; }",
        selector,
    )
    if _normalize_text(str(actual_raw)) == expected:
        return

    # Fallback: clear and insert_text directly for contenteditable editors that ignore fill()
    await loc.click(timeout=10_000)
    await page.keyboard.press("ControlOrMeta+a")
    await page.keyboard.press("Backspace")
    await page.keyboard.insert_text(text)
    await asyncio.sleep(0.3)
    actual_raw = await page.evaluate(
        "(sel) => { const e = document.querySelector(sel); return e ? (e.innerText || e.textContent || '') : ''; }",
        selector,
    )
    if _normalize_text(str(actual_raw)) != expected:
        raise RuntimeError(
            "Clipchamp did not retain the full input text; no audio was exported."
        )


async def open_editor_tts(page: Any) -> None:
    await page.goto(CLIPCHAMP_HOME_URL, wait_until="domcontentloaded", timeout=60_000)
    await wait_for(
        page,
        '!!document.querySelector("[data-testid=create-project-button]")',
        "signed-in Clipchamp home",
        90,
        fail_on_login=True,
    )
    await click_css(page, '[data-testid="create-project-button"]')
    await wait_for(page, '!!document.querySelector("[data-testid=editor-page]")', "new editor", 90)
    await wait_for(
        page,
        '!!document.querySelector("[data-testid=property-panel-button-recordCreate]")',
        "record and create panel",
    )
    await click_css(page, '[data-testid="property-panel-button-recordCreate"]')
    await wait_for(page, '!!document.querySelector("#voiceover")', "text-to-speech entry")
    await click_css(page, "#voiceover")
    await wait_for(
        page,
        '!!document.querySelector("[data-testid=voice-dropdown]")',
        "text-to-speech controls",
        90,
    )


# ---------------------------------------------------------------------------
# Subcommands: login / doctor / voices / settings / generate
# ---------------------------------------------------------------------------


async def cmd_login(args: argparse.Namespace) -> None:
    profile_dir = default_profile_dir(args.profile)

    if args.bare or not is_playwright_chrome_channel_available():
        await run_bare_chrome_login(
            profile_dir,
            CLIPCHAMP_HOME_URL,
            timeout_seconds=args.timeout,
            proxy=args.proxy,
        )
        print(
            json.dumps(
                {
                    "ok": True,
                    "profile_dir": str(profile_dir),
                    "strategy": read_browser_strategy(profile_dir),
                    "cookies_found": find_cookies_file(profile_dir) is not None,
                },
                ensure_ascii=False,
            )
        )
        return

    print(
        "\n[clipchamp-tts] 正在打开 Google Chrome 进行登录：\n"
        f"  Profile 目录：{profile_dir}\n"
        "  1. 请在浏览器中登录 Clipchamp（Microsoft / Google 账号），完成所有验证码或二次验证。\n"
        "  2. 检测到进入 Clipchamp 主页（「创建新视频」按钮出现）后会自动关闭浏览器并保存登录态（也可手动关闭）。\n",
        file=sys.stderr,
        flush=True,
    )

    fallback_reason: str | None = None
    try:
        async with BrowserContextHandle(
            profile_dir=profile_dir,
            window_mode="foreground",
            proxy=args.proxy,
            for_login=True,
        ) as ctx:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(CLIPCHAMP_HOME_URL, wait_until="domcontentloaded", timeout=60_000)

            deadline = time.monotonic() + args.timeout
            signed_in = False
            while time.monotonic() < deadline:
                if page.is_closed():
                    break
                if GOOGLE_REJECTED_ROUTE in page.url:
                    raise AuthRejectedError("Google rejected automated browser sign-in")
                if "app.clipchamp.com" in page.url and not _is_login_url(page.url):
                    try:
                        ready = await page.evaluate(
                            '() => !!document.querySelector("[data-testid=create-project-button]")'
                        )
                        if ready:
                            signed_in = True
                            break
                    except Exception:
                        pass
                await asyncio.sleep(2.0)

            if signed_in:
                print(
                    "[clipchamp-tts] 检测到 Clipchamp 已登录，正在保存登录态并关闭浏览器…",
                    file=sys.stderr,
                    flush=True,
                )
                await asyncio.sleep(1.5)
                write_browser_strategy(profile_dir, "chrome")
            elif page.is_closed():
                print(
                    "[clipchamp-tts] 浏览器窗口已关闭，已保留当前 profile 数据。",
                    file=sys.stderr,
                    flush=True,
                )
                if find_cookies_file(profile_dir) is not None:
                    write_browser_strategy(profile_dir, "chrome")
            else:
                raise BrowserError(f"等待登录超时（{args.timeout}s）")
    except AuthRejectedError:
        print(
            "[clipchamp-tts] 受控浏览器登录被拒，自动回退为裸 Chrome 启动模式…",
            file=sys.stderr,
            flush=True,
        )
        fallback_reason = "browser_rejected"
    except BrowserError:
        raise
    except Exception as exc:
        print(
            f"[clipchamp-tts] Playwright 启动失败（{type(exc).__name__}: {exc}），回退为裸 Chrome 模式…",
            file=sys.stderr,
            flush=True,
        )
        fallback_reason = "launch_failed"

    if fallback_reason:
        await run_bare_chrome_login(
            profile_dir,
            CLIPCHAMP_HOME_URL,
            timeout_seconds=args.timeout,
            proxy=args.proxy,
        )

    print(
        json.dumps(
            {
                "ok": True,
                "profile_dir": str(profile_dir),
                "strategy": read_browser_strategy(profile_dir),
                "cookies_found": find_cookies_file(profile_dir) is not None,
            },
            ensure_ascii=False,
        )
    )


async def cmd_doctor(args: argparse.Namespace) -> int:
    profile_dir = default_profile_dir(args.profile)
    playwright_ok = False
    playwright_version = None
    try:
        import importlib.metadata

        import playwright  # noqa: F401

        playwright_ok = True
        try:
            playwright_version = importlib.metadata.version("playwright")
        except Exception:
            playwright_version = "installed"
    except ImportError:
        pass

    chrome_bin = find_chrome_executable()
    pw_chrome_channel = is_playwright_chrome_channel_available()
    ffprobe_bin = shutil.which("ffprobe")
    cookies = find_cookies_file(profile_dir)

    report: dict[str, Any] = {
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "playwright_installed": playwright_ok,
        "playwright_version": playwright_version,
        "chrome_binary": chrome_bin,
        "playwright_chrome_channel_available": pw_chrome_channel,
        "effective_channel": channel_for_profile(profile_dir),
        "bundled_chromium_version": installed_chromium_version() if playwright_ok else None,
        "ffprobe_binary": ffprobe_bin,
        "profile_dir": str(profile_dir),
        "profile_exists": profile_dir.exists(),
        "profile_strategy": read_browser_strategy(profile_dir),
        "profile_last_version": profile_last_version(profile_dir),
        "cookies_found": cookies is not None,
    }

    if args.check_session and playwright_ok:
        session_ok = False
        session_detail = ""
        try:
            async with BrowserContextHandle(
                profile_dir=profile_dir,
                window_mode=default_window_mode(args.window_mode),
                proxy=args.proxy,
            ) as ctx:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(CLIPCHAMP_HOME_URL, wait_until="domcontentloaded", timeout=60_000)
                await wait_for(
                    page,
                    '!!document.querySelector("[data-testid=create-project-button]")',
                    "signed-in Clipchamp home",
                    30,
                    fail_on_login=True,
                )
                session_ok = True
                session_detail = page.url
        except Exception as exc:
            session_detail = str(exc)
        report["session_authenticated"] = session_ok
        report["session_detail"] = session_detail

    print(json.dumps(report, ensure_ascii=False, indent=2))
    ready = (
        playwright_ok
        and bool(ffprobe_bin)
        and (pw_chrome_channel or bool(report["bundled_chromium_version"]))
    )
    if args.check_session:
        ready = ready and bool(report.get("session_authenticated"))
    return 0 if ready else 1


async def cmd_browser_action(args: argparse.Namespace) -> None:
    profile_dir = default_profile_dir(args.profile)
    window_mode = default_window_mode(args.window_mode)

    text = ""
    output: Path | None = None
    if args.command == "generate":
        if not shutil.which("ffprobe"):
            raise RuntimeError("ffprobe is required on PATH for generate.")
        text = args.text if args.text is not None else args.text_file.read_text(encoding="utf-8")
        if not text.strip():
            raise ValueError("Text must not be empty")
        output = args.output.expanduser().resolve()
        if output.suffix.lower() != ".m4a" or output.exists():
            raise ValueError("Output must be a new .m4a file; existing files are not overwritten")
        output.parent.mkdir(parents=True, exist_ok=True)

    async with BrowserContextHandle(
        profile_dir=profile_dir,
        window_mode=window_mode,
        proxy=args.proxy,
    ) as ctx:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await open_editor_tts(page)
        language = await choose(page, '[data-testid="language-dropdown"]', args.language, "language")

        if args.command == "voices":
            await open_options(page, '[data-testid="voice-dropdown"]', "voice")
            voices = await read_options(page)
            if not voices:
                raise RuntimeError("Clipchamp returned an empty voice list; cache was not updated.")
            result = {
                "language": language,
                "voices": voices,
                "captured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "source": "live",
            }
            save_cache(args.language, result)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return

        voice = await choose(page, '[data-testid="voice-dropdown"]', args.voice, "voice")

        if args.command == "settings":
            settings = await get_advanced_settings(page)
            print(
                json.dumps(
                    {"language": language, "voice": voice, "settings": settings},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return

        # generate
        assert output is not None
        advanced: dict[str, Any] = {}
        if args.emotion is not None or args.pitch is not None or args.speed is not None:
            await open_advanced(page)
            for kind, requested in (("emotion", args.emotion), ("pitch", args.pitch)):
                if requested is not None:
                    selector = f'[data-testid="voice-{kind}-dropdown"]'
                    exists = await page.evaluate(
                        "(sel) => !!document.querySelector(sel)", selector
                    )
                    if not exists:
                        raise RuntimeError(f"{kind} control is unavailable for this voice.")
                    advanced[kind] = (await choose(page, selector, requested, kind))["label"]
            if args.speed is not None:
                advanced["speed"] = await set_speed(page, args.speed)

        field = '[role="textbox"][contenteditable="true"]'
        await fill_text_and_verify(page, field, text)

        await click_css(page, '[data-testid="voice-save-button"]')
        await wait_for(
            page,
            'document.querySelector("[data-testid=voice-save-button]")?.getAttribute("aria-disabled") === "true"',
            "speech generation",
            180,
        )
        # The save button disables at once, while the timeline still holds a silent 5 s placeholder;
        # export only after the saving spinner is gone and the generated waveform is on the timeline.
        await wait_for(
            page,
            '!document.querySelector("[data-testid=saving-spinner]") && !!document.querySelector("[data-testid=soundwave-track]")',
            "generated speech on the timeline",
            180,
        )

        await click_css(page, '[data-testid="button-export"]')
        await wait_for(page, '!!document.querySelector("[data-testid=filename-ext-input]")', "export dialog")
        ext = await page.evaluate(
            '() => document.querySelector("[data-testid=filename-ext-input]")?.parentElement?.innerText'
        )
        if not ext or ".m4a" not in str(ext):
            raise RuntimeError(
                "Export dialog is not set to audio-only .m4a; inspect the page before retrying."
            )

        token = "clipchamp-tts-" + uuid.uuid4().hex
        name_input = page.locator('[data-testid="filename-ext-input"]').first
        await name_input.fill(token, timeout=10_000)

        with tempfile.TemporaryDirectory(prefix="clipchamp-tts-", dir=output.parent) as td:
            tmp_source = Path(td) / f"{token}.m4a"
            async with page.expect_download(timeout=180_000) as dl_info:
                await click_css(page, '[data-testid="export-button"]')
            download = await dl_info.value
            failure = await download.failure()
            if failure:
                raise RuntimeError(f"Download failed: {failure}")
            await download.save_as(str(tmp_source))

            if not tmp_source.is_file() or tmp_source.stat().st_size == 0:
                raise RuntimeError("Download did not complete or is empty.")

            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration:stream=codec_type",
                    "-of",
                    "json",
                    str(tmp_source),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if probe.returncode:
                raise RuntimeError(
                    "Downloaded file could not be decoded by ffprobe: " + probe.stderr[:300]
                )
            media = json.loads(probe.stdout)
            if (
                not any(s.get("codec_type") == "audio" for s in media.get("streams", []))
                or float(media.get("format", {}).get("duration", 0)) <= 0
            ):
                raise RuntimeError("Downloaded file has no audio stream or positive duration.")

            # Exclusive creation prevents races from overwriting a user file.
            with output.open("xb") as dst, tmp_source.open("rb") as src:
                shutil.copyfileobj(src, dst)

        print(
            json.dumps(
                {
                    "ok": True,
                    "output": str(output),
                    "duration_seconds": float(media["format"]["duration"]),
                    "language": language,
                    "voice": voice,
                    "settings": advanced,
                },
                ensure_ascii=False,
            )
        )


def _add_browser_args(p: argparse.ArgumentParser, *, include_window_mode: bool = True) -> None:
    p.add_argument("--profile", default=None, help="Persistent Chrome profile directory")
    p.add_argument("--proxy", default=None, help="Optional browser proxy URL")
    if include_window_mode:
        p.add_argument(
            "--window-mode",
            choices=("background", "minimized", "foreground"),
            default=None,
            help="Headed window placement: background (default, non-intrusive), minimized, or foreground",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate speech through the Clipchamp website using a persistent Chrome profile via Playwright."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="Open Chrome to sign in to Clipchamp and save profile")
    _add_browser_args(p_login, include_window_mode=False)
    p_login.add_argument("--timeout", type=int, default=600, help="Sign-in timeout in seconds")
    p_login.add_argument(
        "--bare",
        action="store_true",
        help="Force bare Chrome subprocess (no Playwright automation surface)",
    )

    p_doc = sub.add_parser("doctor", help="Check Playwright, Chrome, profile, and ffprobe")
    _add_browser_args(p_doc, include_window_mode=True)
    p_doc.add_argument(
        "--check-session",
        action="store_true",
        help="Launch browser in background headed mode and verify Clipchamp login state",
    )

    for name in ("voices", "settings", "generate"):
        p = sub.add_parser(name)
        p.add_argument(
            "--language",
            default=DEFAULT_LANGUAGE,
            help="Exact language label as displayed in Clipchamp",
        )
        _add_browser_args(p, include_window_mode=True)

    sub.choices["voices"].add_argument(
        "--refresh",
        action="store_true",
        help="Fetch the latest list from Clipchamp and update the local cache",
    )
    sub.choices["settings"].add_argument(
        "--voice",
        required=True,
        help="Exact Clipchamp voice display name or option ID",
    )

    gen = sub.choices["generate"]
    gen.add_argument("--voice", required=True, help="Exact Clipchamp voice display name or option ID")
    gen.add_argument("--emotion", help="Exact emotion label displayed by Clipchamp")
    gen.add_argument("--pitch", help="Exact pitch label displayed by Clipchamp")
    gen.add_argument(
        "--speed",
        help="Speech speed multiplier, e.g. 1.1; must be an available slider value",
    )
    group = gen.add_mutually_exclusive_group(required=True)
    group.add_argument("--text")
    group.add_argument("--text-file", type=Path)
    gen.add_argument("--output", type=Path, required=True, help="New .m4a output file")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "login":
        asyncio.run(cmd_login(args))
        return 0

    if args.command == "doctor":
        return asyncio.run(cmd_doctor(args))

    if args.command == "voices" and not args.refresh:
        cached = load_cache(cache_path(args.language), args.language)
        source = "local_cache"
        if cached is None and args.language == DEFAULT_LANGUAGE:
            cached = load_cache(BUNDLED_VOICES, args.language)
            source = "bundled_snapshot"
        if cached is not None:
            cached["source"] = source
            print(json.dumps(cached, ensure_ascii=False, indent=2))
            return 0

    asyncio.run(cmd_browser_action(args))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, KeyError, InvalidOperation, BrowserError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print(json.dumps({"ok": False, "error": "Interrupted"}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(130)
