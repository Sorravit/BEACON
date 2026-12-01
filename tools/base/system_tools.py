"""System-level tool handlers."""

import json
import logging

import httpx

logger = logging.getLogger(__name__)


class SystemToolsMixin:
    async def _get_current_time(self):
        """Get current date and time."""
        try:
            from datetime import datetime

            now = datetime.now()
            return f"Current time: {now.strftime('%A, %B %d, %Y at %I:%M:%S %p')}"
        except Exception as exc:
            return f"Error: {exc}"

    async def _web_search(self, query: str):
        """Tavily first (real search API); legacy DuckDuckGo/browser as fallback."""
        from tools.web import tavily_search

        text, why = await tavily_search.search(query)
        if text:
            return text
        logger.warning("Tavily search unavailable (%s); falling back for %r", why, query)
        legacy = await self._web_search_legacy(query)
        return f"[Tavily unavailable: {why}; used fallback search]\n{legacy}"

    async def _web_search_legacy(self, query: str):
        """Search with API first, then browser fallbacks."""
        _NEWS_KW = [
            "latest",
            "recent",
            "news",
            "today",
            "tonight",
            "this week",
            "this month",
            "right now",
            "currently",
            "breaking",
            "just ",
            "happened",
            "trending",
            "update",
            "2024",
            "2025",
            "2026",
        ]
        skip_api = any(kw in query.lower() for kw in _NEWS_KW)

        if not skip_api:
            try:
                async with httpx.AsyncClient(
                    headers={"User-Agent": "Mozilla/5.0 (compatible; BigAI/1.0)"},
                    timeout=8.0,
                    follow_redirects=True,
                ) as client:
                    response = await client.get(
                        "https://api.duckduckgo.com/",
                        params={
                            "q": query,
                            "format": "json",
                            "no_redirect": "1",
                            "no_html": "1",
                        },
                    )
                    data = response.json()

                rows = []
                if data.get("AbstractText"):
                    rows.append(f"**{data.get('Heading', 'Answer')}**: {data['AbstractText']}")
                    if data.get("AbstractURL"):
                        rows.append(f"Source: {data['AbstractURL']}")
                    rows.append("")

                for i, topic in enumerate(data.get("RelatedTopics", [])[:8]):
                    if "Topics" in topic:
                        for subtopic in topic.get("Topics", [])[:3]:
                            if subtopic.get("Text"):
                                rows.append(f"{len(rows)+1}. {subtopic['Text']}")
                                if subtopic.get("FirstURL"):
                                    rows.append(f"   {subtopic['FirstURL']}")
                    else:
                        if topic.get("Text"):
                            rows.append(f"{i+1}. {topic['Text']}")
                            if topic.get("FirstURL"):
                                rows.append(f"   {topic['FirstURL']}")

                for item in data.get("Results", [])[:5]:
                    if item.get("Text"):
                        rows.append(f"- {item['Text']}")
                        if item.get("FirstURL"):
                            rows.append(f"  {item['FirstURL']}")

                if rows:
                    return "DuckDuckGo results for '" + query + "':\n\n" + "\n".join(rows)
            except Exception:
                pass

        try:
            page = await self._ensure_browser()
            await page.goto("https://duckduckgo.com", wait_until="domcontentloaded")
            await page.wait_for_selector('input[name="q"]', timeout=6000)
            await page.click('input[name="q"]')
            await page.fill('input[name="q"]', query)
            await page.keyboard.press("Enter")
            # Wait for the results to actually render (JS-driven), not just
            # the initial DOM parse. domcontentloaded fires before search
            # results are painted, causing empty/"blocked" reads.
            try:
                await page.wait_for_selector(
                    '[data-testid="result"], .react-results--main, #links .result',
                    timeout=10000,
                )
            except Exception:
                await page.wait_for_load_state("networkidle")
            current_url = page.url
            text_result = await self._browser_get_text("body")
            safe = query[:20].replace(" ", "_")
            await self._browser_screenshot(f"output/search_{safe}.png")
            return (
                "DuckDuckGo browser search for '"
                + query
                + "':\nURL: "
                + str(current_url)
                + "\n\nPage text (first 2000 chars):\n"
                + str(text_result)[:2000]
            )
        except Exception:
            pass

        try:
            page = await self._ensure_browser()
            await page.goto("https://www.google.com", wait_until="domcontentloaded")
            await page.wait_for_selector('textarea[name="q"], input[name="q"]', timeout=6000)
            await page.click('textarea[name="q"], input[name="q"]')
            await page.fill('textarea[name="q"], input[name="q"]', query)
            await page.keyboard.press("Enter")
            # Wait for the results container to render before reading the page.
            try:
                await page.wait_for_selector('#search, #rso, div.g', timeout=10000)
            except Exception:
                await page.wait_for_load_state("networkidle")
            current_url = page.url
            text_result = await self._browser_get_text("body")
            safe = query[:20].replace(" ", "_")
            await self._browser_screenshot(f"output/search_{safe}.png")
            return (
                "Google search for '"
                + query
                + "':\nURL: "
                + str(current_url)
                + "\n\nPage text (first 2000 chars):\n"
                + str(text_result)[:2000]
            )
        except Exception as google_err:
            return f"All search methods failed for '{query}'. Last error: {google_err}"
