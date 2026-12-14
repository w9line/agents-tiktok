#!/usr/bin/env python3
"""Verify pinned headless Chromium navigates through the configured proxy."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from tokscrape.browser import TikTokBrowser  # type: ignore[import-not-found]  # installed only in the live image


async def run(url: str, timeout: int) -> dict[str, object]:
    proxy = os.environ.get("TIKTOK_PROXY")
    if not proxy:
        raise RuntimeError("TIKTOK_PROXY must be explicitly configured")
    browser = TikTokBrowser(
        headless=True,
        proxy=proxy,
        user_data_dir=os.environ.get("TIKTOK_PROFILE_DIR"),
        timeout=timeout,
    )
    await browser.start()
    try:
        page = browser._context.pages[0]
        response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
        status = response.status if response is not None else None
        title = await page.title()
        if not isinstance(status, int) or status >= 400:
            raise RuntimeError(f"browser navigation did not succeed: HTTP {status}, title={title!r}")
        return {
            "browser": "patchright Chromium",
            "navigation_status": status,
            "url": page.url,
            "title": title,
            "proxy_configured": True,
        }
    finally:
        await browser.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="https://example.com/")
    parser.add_argument("--timeout", type=int, default=20)
    args = parser.parse_args()
    if args.timeout < 1 or args.timeout > 60:
        parser.error("timeout must be between 1 and 60 seconds")
    print(json.dumps(asyncio.run(run(args.url, args.timeout)), indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"BROWSER PROXY SMOKE FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
