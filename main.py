from __future__ import annotations

import asyncio
import json
import random
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Node, Nodes, Plain
from astrbot.api.star import Context, Star, StarTools

try:
    from bs4 import BeautifulSoup

    HAS_BS4 = True
except ImportError:
    HAS_BS4 = False

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession

    HAS_CURL_CFFI = True
except ImportError:
    HAS_CURL_CFFI = False

try:
    from PIL import Image as PILImage

    HAS_PIL = True
except ImportError:
    HAS_PIL = False

PLUGIN_NAME = "astrbot_plugin_jav_daily"

DEFAULT_PUSH_TIME = "09:00"
DEFAULT_PUSH_DAY = "monday"
DEFAULT_PUSH_COUNT = 10
DEFAULT_SOURCE = "javbus"
DEFAULT_CACHE_HOURS = 6
DEFAULT_REQUEST_TIMEOUT = 20
DEFAULT_REQUEST_INTERVAL = 3
DEFAULT_REQUEST_INTERVAL_JITTER = 2
DEFAULT_RETRY_COUNT = 3
DEFAULT_SEARCH_TIMEOUT = 15
SCHEDULER_CHECK_INTERVAL = 60
COVER_MAX_WIDTH = 400
COVER_JPEG_QUALITY = 75
COVER_FAST_QUALITY = 60
COVER_FAST_MAX_WIDTH = 320
FORWARD_IMAGE_LIMIT = 5

MISSAV_DOMAINS = ["missav.ws", "missav.ai", "thisav.ai", "missav123.com"]

DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 OPR/116.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
]

DEFAULT_MESSAGE_TEMPLATE = (
    "🏅 #{rank} {code}\n{title}\n女优: {actress} | 评分: {rating} | 日期: {date}"
)


class RankingType(Enum):
    DAILY = "daily"
    WEEKLY = "weekly"


@dataclass
class RankingItem:
    code: str
    title: str
    cover_url: str
    rating: float
    date: str
    actress: str
    link: str
    rank: int
    cover_path: str = ""


def safe_int(
    value: Any,
    default: int = 0,
    *,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(result, minimum)
    if maximum is not None:
        result = min(result, maximum)
    return result


def normalize_cover_url(url: str, domain: str = "") -> str:
    if not url:
        return ""
    if url.startswith("//"):
        return f"https:{url}"
    if url.startswith("/"):
        base = domain if domain else "https://javdb.com"
        return f"{base}{url}"
    return url


def random_delay(base: int, jitter: int) -> float:
    if jitter <= 0:
        return float(base)
    return base + random.uniform(0, jitter)


def compress_cover_image(
    input_path: str,
    max_width: int = COVER_MAX_WIDTH,
    quality: int = COVER_JPEG_QUALITY,
    fast: bool = False,
) -> str:
    if not HAS_PIL:
        logger.debug(f"JavDaily: Pillow 未安装，跳过压缩")
        return input_path

    try:
        path = Path(input_path)
        if not path.exists() or path.stat().st_size == 0:
            return input_path

        original_size = path.stat().st_size
        tag = "fast" if fast else "c"
        compressed_path = path.with_name(f"{path.stem}_{tag}.jpg")

        if compressed_path.exists() and compressed_path.stat().st_size > 0:
            src_mtime = path.stat().st_mtime
            if compressed_path.stat().st_mtime >= src_mtime:
                compressed_size = compressed_path.stat().st_size
                logger.info(
                    f"JavDaily: 压缩缓存命中 {path.name} → {compressed_path.name} "
                    f"({original_size}B → {compressed_size}B, {compressed_size * 100 // original_size}%)"
                )
                return str(compressed_path)

        img = PILImage.open(input_path)
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")

        w, h = img.size
        effective_max = max_width if not fast else min(max_width, COVER_FAST_MAX_WIDTH)
        effective_quality = quality if not fast else min(quality, COVER_FAST_QUALITY)

        if w > effective_max:
            ratio = effective_max / w
            new_h = int(h * ratio)
            try:
                resample = (
                    PILImage.Resampling.BILINEAR if fast else PILImage.Resampling.LANCZOS
                )
            except AttributeError:
                resample = PILImage.BILINEAR if fast else PILImage.LANCZOS
            img_resized = img.resize((effective_max, new_h), resample)
        else:
            img_resized = img

        buf = BytesIO()
        img_resized.save(buf, format="JPEG", quality=effective_quality, optimize=True)
        buf.seek(0)
        compressed_path.write_bytes(buf.read())

        compressed_size = compressed_path.stat().st_size
        logger.info(
            f"JavDaily: 压缩 {path.name} → {compressed_path.name} "
            f"({original_size}B → {compressed_size}B, {compressed_size * 100 // max(original_size, 1)}%) "
            f"fast={fast} {w}x{h}→{effective_max}x{int(h * effective_max / w) if w > effective_max else h} q={effective_quality}"
        )

        img.close()
        if img_resized is not img:
            img_resized.close()
        return str(compressed_path)
    except Exception as err:
        logger.warning(f"JavDaily: 压缩图片失败，使用原图: {err}")
        return input_path


class SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


class BaseSource(ABC):
    def __init__(
        self,
        client: httpx.AsyncClient,
        config_getter: Callable[[], dict],
        runtime_getter: Callable[[], dict],
    ) -> None:
        self.client = client
        self.config_getter = config_getter
        self.runtime_getter = runtime_getter

    @abstractmethod
    async def fetch_ranking(
        self, ranking_type: RankingType, limit: int
    ) -> list[RankingItem]: ...

    @abstractmethod
    def get_name(self) -> str: ...

    @abstractmethod
    async def test_connectivity(self) -> tuple[bool, str]: ...

    def _build_headers(self, referer: str = "") -> dict[str, str]:
        headers: dict[str, str] = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if referer:
            headers["Referer"] = referer
        return headers

    def _get_cookie(self) -> str:
        return str(self.config_getter().get("cookie", "")).strip()

    def _get_timeout(self) -> int:
        return safe_int(
            self.runtime_getter().get("request_timeout", DEFAULT_REQUEST_TIMEOUT),
            DEFAULT_REQUEST_TIMEOUT,
            minimum=5,
            maximum=60,
        )

    def _get_retry_count(self) -> int:
        return safe_int(
            self.runtime_getter().get("retry_count", DEFAULT_RETRY_COUNT),
            DEFAULT_RETRY_COUNT,
            minimum=0,
            maximum=10,
        )

    async def _request_with_retry(
        self, url: str, headers: dict[str, str]
    ) -> Optional[httpx.Response]:
        timeout = self._get_timeout()
        retries = self._get_retry_count()
        last_err: Optional[Exception] = None

        for attempt in range(1, retries + 2):
            try:
                response = await self.client.get(
                    url,
                    headers=headers,
                    follow_redirects=True,
                    timeout=timeout,
                )
                response.raise_for_status()
                return response
            except asyncio.CancelledError:
                raise
            except Exception as err:
                last_err = err
                if attempt <= retries:
                    wait = random_delay(
                        safe_int(
                            self.runtime_getter().get(
                                "request_interval", DEFAULT_REQUEST_INTERVAL
                            ),
                            DEFAULT_REQUEST_INTERVAL,
                        ),
                        safe_int(
                            self.runtime_getter().get(
                                "request_interval_jitter",
                                DEFAULT_REQUEST_INTERVAL_JITTER,
                            ),
                            DEFAULT_REQUEST_INTERVAL_JITTER,
                        ),
                    )
                    logger.debug(
                        f"JavDaily: 请求失败第 {attempt} 次，{wait:.1f}s 后重试: {err}"
                    )
                    await asyncio.sleep(wait)

        logger.error(f"JavDaily: 请求 {url} 失败，已重试 {retries} 次: {last_err}")
        return None


class JavBusSource(BaseSource):
    def get_name(self) -> str:
        return "JavBus"

    async def fetch_ranking(
        self, ranking_type: RankingType, limit: int
    ) -> list[RankingItem]:
        if not HAS_BS4:
            logger.error("JavDaily: beautifulsoup4 未安装，无法解析 JavBus 页面")
            return []

        config = self.config_getter()
        domain = str(config.get("javbus_domain", "www.javbus.com")).strip().rstrip("/")
        base_url = f"https://{domain}"

        url = base_url
        headers = self._build_headers(referer=base_url)
        cookie = self._get_cookie()
        if cookie:
            headers["Cookie"] = cookie

        response = await self._request_with_retry(url, headers)
        if response is None:
            return []

        items = self._parse_page(response.text, base_url)
        logger.debug(f"JavDaily: JavBus 解析到 {len(items)} 个条目")
        return items[:limit]

    async def test_connectivity(self) -> tuple[bool, str]:
        config = self.config_getter()
        domain = str(config.get("javbus_domain", "www.javbus.com")).strip().rstrip("/")
        url = f"https://{domain}"
        headers = self._build_headers(referer=url)
        try:
            response = await self.client.get(
                url, headers=headers, follow_redirects=True, timeout=15
            )
            if response.status_code == 200:
                return True, f"JavBus ({domain}) 连通正常，状态码 200"
            return False, f"JavBus ({domain}) 返回状态码 {response.status_code}"
        except Exception as err:
            return False, f"JavBus ({domain}) 连接失败: {err}"

    def _parse_page(self, html: str, base_url: str) -> list[RankingItem]:
        soup = BeautifulSoup(html, "html.parser")
        items: list[RankingItem] = []

        movie_boxes = soup.select("a.movie-box")
        if not movie_boxes:
            movie_boxes = soup.select("#waterfall .item > a")
        if not movie_boxes:
            movie_boxes = soup.select(".movie-box")
        if not movie_boxes:
            movie_boxes = soup.select("#waterfall a")

        logger.debug(f"JavDaily: JavBus 选择器命中 {len(movie_boxes)} 个元素")

        for idx, box in enumerate(movie_boxes, 1):
            try:
                item = self._parse_movie_entry(box, base_url, idx)
                if item:
                    items.append(item)
            except Exception as err:
                logger.debug(f"JavDaily: 解析 JavBus 条目 #{idx} 失败: {err}")
                continue

        return items

    def _parse_movie_entry(
        self, element: Any, base_url: str, rank: int
    ) -> Optional[RankingItem]:
        href = str(element.get("href", ""))
        code_match = re.search(r"([A-Z]+[-_]\d+)", href)
        if not code_match:
            return None
        code = code_match.group(1)

        link = href if href.startswith("http") else f"{base_url}/{code}"

        domain = str(
            self.config_getter().get("javbus_domain", "www.javbus.com")
        ).strip()

        img = element.select_one("img")
        cover_url = ""
        title = code
        if img:
            raw_src = (
                str(img.get("data-original", "") or img.get("data-src", "")
                    or img.get("src", "") or img.get("data-lazy-src", ""))
            )
            if raw_src:
                cover_url = normalize_cover_url(raw_src, f"https://{domain}")
            title = str(img.get("title", "") or img.get("alt", "") or code)
            logger.debug(
                f"JavDaily: JavBus #{rank} code={code} img_src={raw_src!r} cover_url={cover_url!r}"
            )

        date_el = element.select_one("date")
        date = date_el.get_text(strip=True) if date_el else ""

        actress = ""
        info_elements = element.select(".genre, .star, .actor")
        for el in info_elements:
            text = el.get_text(strip=True)
            if text:
                actress = text
                break

        return RankingItem(
            code=code,
            title=title,
            cover_url=cover_url,
            rating=0.0,
            date=date,
            actress=actress,
            link=link,
            rank=rank,
        )


class JavDBSource(BaseSource):
    def get_name(self) -> str:
        return "JavDB"

    async def fetch_ranking(
        self, ranking_type: RankingType, limit: int
    ) -> list[RankingItem]:
        if not HAS_BS4:
            logger.error("JavDaily: beautifulsoup4 未安装，无法解析 JavDB 页面")
            return []

        config = self.config_getter()
        domain = str(config.get("javdb_domain", "javdb.com")).strip().rstrip("/")
        base_url = f"https://{domain}"

        ranking_param = "daily" if ranking_type == RankingType.DAILY else "weekly"
        url = f"{base_url}/rankings/movies?p={ranking_param}&t=censored"

        cookie = self._get_cookie()

        html = await self._fetch_page(url, cookie, base_url)
        if not html:
            return []

        return self._parse_page(html, base_url, limit)

    async def test_connectivity(self) -> tuple[bool, str]:
        config = self.config_getter()
        domain = str(config.get("javdb_domain", "javdb.com")).strip().rstrip("/")
        url = f"https://{domain}"
        cookie = self._get_cookie()

        try:
            html = await self._fetch_page(url, cookie, f"https://{domain}")
            if html:
                return True, f"JavDB ({domain}) 连通正常"
            return False, f"JavDB ({domain}) 返回空内容（可能被 Cloudflare 拦截，请安装 curl_cffi）"
        except Exception as err:
            return False, f"JavDB ({domain}) 连接失败: {err}"

    async def _fetch_page(
        self, url: str, cookie: str = "", base_url: str = ""
    ) -> str:
        headers = self._build_headers(referer=base_url or url)
        if cookie:
            headers["Cookie"] = cookie

        if HAS_CURL_CFFI:
            try:
                async with CurlAsyncSession() as session:
                    response = await session.get(
                        url,
                        headers=headers,
                        impersonate="chrome131",
                        timeout=self._get_timeout(),
                        allow_redirects=True,
                    )
                    if response.status_code == 200:
                        return response.text
                    logger.debug(
                        f"JavDaily: JavDB curl_cffi 状态码 {response.status_code}，尝试 httpx"
                    )
            except Exception as err:
                logger.debug(f"JavDaily: JavDB curl_cffi 请求失败，回退 httpx: {err}")

        response = await self._request_with_retry(url, headers)
        if response is not None:
            return response.text
        return ""

    def _parse_page(
        self, html: str, base_url: str, limit: int
    ) -> list[RankingItem]:
        soup = BeautifulSoup(html, "html.parser")
        items: list[RankingItem] = []

        grid_items = soup.select(".grid-item")
        if not grid_items:
            grid_items = soup.select("div.item")
        if not grid_items:
            grid_items = soup.select(".box")

        logger.debug(f"JavDaily: JavDB 选择器命中 {len(grid_items)} 个元素")

        for idx, grid_item in enumerate(grid_items, 1):
            if idx > limit:
                break
            try:
                item = self._parse_ranking_entry(grid_item, base_url, idx)
                if item:
                    items.append(item)
            except Exception as err:
                logger.debug(f"JavDaily: 解析 JavDB 条目 #{idx} 失败: {err}")
                continue

        return items

    def _parse_ranking_entry(
        self, element: Any, base_url: str, rank: int
    ) -> Optional[RankingItem]:
        link_el = element.select_one("a") if element.name == "div" else element
        if link_el is None:
            link_el = element

        href = str(link_el.get("href", ""))
        link = normalize_cover_url(href, base_url) if href.startswith("/") else href

        code_match = re.search(r"([A-Z]+[-_]\d+)", href)
        code = code_match.group(1) if code_match else ""

        domain = str(
            self.config_getter().get("javdb_domain", "javdb.com")
        ).strip()

        img = link_el.select_one("img")
        cover_url = ""
        title = code
        if img:
            raw_src = (
                str(img.get("data-src", "") or img.get("src", "")
                    or img.get("data-original", "") or img.get("data-lazy-src", ""))
            )
            if raw_src:
                cover_url = normalize_cover_url(raw_src, f"https://{domain}")
            title = str(img.get("title", "") or img.get("alt", "") or code)

        if not code:
            code_el = element.select_one(".code")
            if code_el:
                code = code_el.get_text(strip=True)
            else:
                title_el = element.select_one(".title, strong")
                if title_el:
                    title_text = title_el.get_text(strip=True)
                    code_match2 = re.search(r"([A-Z]+[-_]\d+)", title_text)
                    code = code_match2.group(1) if code_match2 else title_text

        rating = 0.0
        score_el = element.select_one(".score, .rating")
        if score_el:
            score_text = score_el.get_text(strip=True)
            rating_match = re.search(r"[\d.]+", score_text)
            if rating_match:
                try:
                    rating = float(rating_match.group())
                except ValueError:
                    pass

        date = ""
        date_el = element.select_one(".date, time")
        if date_el:
            date = date_el.get_text(strip=True)

        actress = ""
        actress_el = element.select_one(".actress, .star, .genre")
        if actress_el:
            actress = actress_el.get_text(strip=True)

        return RankingItem(
            code=code,
            title=title,
            cover_url=cover_url,
            rating=rating,
            date=date,
            actress=actress,
            link=link,
            rank=rank,
        )


class CoverCacheManager:
    def __init__(
        self,
        cache_dir: Path,
        cache_hours: int = DEFAULT_CACHE_HOURS,
        compress_enabled: bool = True,
        compress_max_width: int = COVER_MAX_WIDTH,
        compress_quality: int = COVER_JPEG_QUALITY,
        compress_fast: bool = False,
    ) -> None:
        self.cache_dir = cache_dir
        self.cache_hours = cache_hours
        self.compress_enabled = compress_enabled
        self.compress_max_width = compress_max_width
        self.compress_quality = compress_quality
        self.compress_fast = compress_fast
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._active_files: set[Path] = set()

    async def download_cover(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
    ) -> Optional[str]:
        if not url:
            return None

        url_hash = f"{abs(hash(url)):016x}"
        cache_path = self.cache_dir / f"{url_hash}.jpg"

        if cache_path.exists() and cache_path.stat().st_size > 0:
            self._active_files.add(cache_path)
            return self._maybe_compress(str(cache_path))

        try:
            response = await client.get(
                url, headers=headers, follow_redirects=True, timeout=30
            )
            if response.status_code != 200:
                logger.debug(f"JavDaily: 下载封面 HTTP {response.status_code} for {url}")
                return None
            if len(response.content) < 1024:
                logger.debug(f"JavDaily: 下载封面过小 ({len(response.content)}B) for {url}")
                return None
            cache_path.write_bytes(response.content)
            self._active_files.add(cache_path)

            return self._maybe_compress(str(cache_path))
        except Exception as err:
            logger.debug(f"JavDaily: 下载封面失败 {url}: {err}")
            return None

    def _maybe_compress(self, path: str) -> str:
        if not self.compress_enabled:
            return path
        result = compress_cover_image(
            path,
            max_width=self.compress_max_width,
            quality=self.compress_quality,
            fast=self.compress_fast,
        )
        self._active_files.add(Path(result))
        return result

    def release(self, path: str) -> None:
        if path:
            self._active_files.discard(Path(path))

    def cleanup(self) -> int:
        expire_before = time.time() - self.cache_hours * 3600
        removed = 0
        try:
            for f in self.cache_dir.iterdir():
                if f in self._active_files:
                    continue
                if f.is_file() and f.stat().st_mtime < expire_before:
                    f.unlink(missing_ok=True)
                    removed += 1
        except Exception as err:
            logger.debug(f"JavDaily: 清理封面缓存失败: {err}")
        return removed


@dataclass
class CodeSearchResult:
    code: str
    title: str = ""
    cover_url: str = ""
    cover_path: str = ""
    online_url: str = ""
    detail_url: str = ""
    actresses: str = ""
    date: str = ""
    rating: float = 0.0


@dataclass
class ActressVideoItem:
    code: str
    title: str
    cover_url: str
    cover_path: str = ""
    online_url: str = ""
    date: str = ""


@dataclass
class ActressSearchResult:
    actress: str
    videos: list[ActressVideoItem] = None
    search_url: str = ""

    def __post_init__(self):
        if self.videos is None:
            self.videos = []


class CodeSearcher:
    def __init__(
        self,
        client: httpx.AsyncClient,
        sources: dict[str, BaseSource],
        config_getter: Callable[[], dict],
        runtime_getter: Callable[[], dict],
        content_getter: Callable[[], dict],
        cache_manager: CoverCacheManager,
    ) -> None:
        self.client = client
        self.sources = sources
        self.config_getter = config_getter
        self.runtime_getter = runtime_getter
        self.content_getter = content_getter
        self.cache_manager = cache_manager

    @property
    def search_timeout(self) -> int:
        return safe_int(
            self.runtime_getter().get("search_timeout", DEFAULT_SEARCH_TIMEOUT),
            DEFAULT_SEARCH_TIMEOUT,
            minimum=5,
            maximum=60,
        )

    @property
    def show_online(self) -> bool:
        return bool(self.content_getter().get("show_online", True))

    async def search(self, code: str) -> CodeSearchResult:
        result = CodeSearchResult(code=code)

        detail_coros: list[asyncio.Task] = []
        online_coro: Optional[asyncio.Task] = None

        detail_coros.append(asyncio.create_task(
            self._fetch_javbus_detail(code), name="javbus_detail"
        ))
        detail_coros.append(asyncio.create_task(
            self._fetch_javdb_detail(code), name="javdb_detail"
        ))

        if self.show_online:
            online_coro = asyncio.create_task(
                self._check_missav(code), name="missav_online"
            )

        timeout = self.search_timeout
        detail_results: dict[str, tuple] = {}

        done, pending = await asyncio.wait(
            detail_coros, timeout=timeout, return_when=asyncio.ALL_COMPLETED
        )
        for task in pending:
            task.cancel()

        for task in done:
            name = task.get_name()
            try:
                detail_results[name] = task.result()
            except Exception:
                detail_results[name] = (None, None)

        javbus_detail, javbus_cover = detail_results.get("javbus_detail", (None, None))
        javdb_detail, javdb_cover = detail_results.get("javdb_detail", (None, None))

        primary_detail = javbus_detail or javdb_detail
        if primary_detail:
            result.title = primary_detail.get("title", "")
            result.actresses = primary_detail.get("actress", "")
            result.date = primary_detail.get("date", "")
            result.rating = primary_detail.get("rating", 0.0)
            result.detail_url = primary_detail.get("link", "")

        result.cover_url = javbus_cover or javdb_cover or ""
        if result.cover_url:
            cover_headers: dict[str, str] = {
                "User-Agent": random.choice(USER_AGENTS),
                "Accept": "image/webp,image/apng,image/*,*/*;q=0.8",
                "Referer": "https://www.dmm.co.jp/",
            }
            path = await self.cache_manager.download_cover(
                self.client, result.cover_url, cover_headers
            )
            result.cover_path = path or ""

        if online_coro:
            try:
                online_url = await asyncio.wait_for(
                    asyncio.shield(online_coro), timeout=timeout
                )
                result.online_url = online_url or ""
            except (asyncio.TimeoutError, Exception):
                pass
            finally:
                if not online_coro.done():
                    online_coro.cancel()

        return result

    async def _fetch_javbus_detail(
        self, code: str
    ) -> tuple[Optional[dict], Optional[str]]:
        if not HAS_BS4:
            return (None, None)
        config = self.config_getter()
        domain = str(config.get("javbus_domain", "www.javbus.com")).strip().rstrip("/")
        url = f"https://{domain}/{code}"
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": f"https://{domain}/",
        }
        cookie = str(config.get("cookie", "")).strip()
        if cookie:
            headers["Cookie"] = cookie

        try:
            response = await self.client.get(
                url, headers=headers, follow_redirects=True, timeout=self.search_timeout
            )
            if response.status_code != 200:
                return (None, None)
        except Exception:
            return (None, None)

        soup = BeautifulSoup(response.text, "html.parser")

        title = ""
        title_el = soup.select_one("h3, .film-title, title")
        if title_el:
            title = title_el.get_text(strip=True)

        actress = ""
        actress_els = soup.select(".star-name a, .genre a[href*='star']")
        actress = ", ".join(a.get_text(strip=True) for a in actress_els[:3])

        date = ""
        date_el = soup.select_one(".film-detail p:contains('日期'), .info span:contains('發行日期')")
        if date_el:
            date_match = re.search(r"[\d-]{6,}", date_el.get_text())
            if date_match:
                date = date_match.group()
        if not date:
            date_els = soup.select("p")
            for p in date_els:
                text = p.get_text(strip=True)
                dm = re.search(r"(\d{4}-\d{2}-\d{2})", text)
                if dm:
                    date = dm.group(1)
                    break

        cover_url = ""
        img = soup.select_one(".bigImage, #video-cover img, .film-cover img")
        if img:
            raw = str(img.get("src", "") or img.get("data-src", ""))
            if raw:
                cover_url = normalize_cover_url(raw, f"https://{domain}")

        detail: dict = {
            "title": title,
            "actress": actress,
            "date": date,
            "rating": 0.0,
            "link": url,
        }
        return (detail, cover_url)

    async def _fetch_javdb_detail(
        self, code: str
    ) -> tuple[Optional[dict], Optional[str]]:
        if not HAS_BS4:
            return (None, None)
        config = self.config_getter()
        domain = str(config.get("javdb_domain", "javdb.com")).strip().rstrip("/")
        base_url = f"https://{domain}"
        url = f"{base_url}/search?q={code}"
        cookie = str(config.get("cookie", "")).strip()
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": base_url,
        }
        if cookie:
            headers["Cookie"] = cookie

        html = ""
        if HAS_CURL_CFFI:
            try:
                async with CurlAsyncSession() as session:
                    resp = await session.get(
                        url, headers=headers, impersonate="chrome131",
                        timeout=self.search_timeout, allow_redirects=True,
                    )
                    if resp.status_code == 200:
                        html = resp.text
            except Exception:
                pass

        if not html:
            try:
                resp = await self.client.get(
                    url, headers=headers, follow_redirects=True,
                    timeout=self.search_timeout,
                )
                if resp.status_code == 200:
                    html = resp.text
            except Exception:
                return (None, None)

        if not html:
            return (None, None)

        soup = BeautifulSoup(html, "html.parser")
        items = soup.select(".grid-item, div.item")
        detail_url = ""
        for item_el in items:
            link_el = item_el.select_one("a")
            if not link_el:
                continue
            href = str(link_el.get("href", ""))
            code_match = re.search(r"([A-Z]+[-_]\d+)", href)
            if code_match and code_match.group(1).upper() == code.upper():
                detail_url = normalize_cover_url(href, base_url) if href.startswith("/") else href
                break

        if not detail_url:
            return (None, None)

        detail_html = ""
        if HAS_CURL_CFFI:
            try:
                async with CurlAsyncSession() as session:
                    resp = await session.get(
                        detail_url, headers=headers, impersonate="chrome131",
                        timeout=self.search_timeout, allow_redirects=True,
                    )
                    if resp.status_code == 200:
                        detail_html = resp.text
            except Exception:
                pass

        if not detail_html:
            try:
                resp = await self.client.get(
                    detail_url, headers=headers, follow_redirects=True,
                    timeout=self.search_timeout,
                )
                if resp.status_code == 200:
                    detail_html = resp.text
            except Exception:
                return (None, None)

        if not detail_html:
            return (None, None)

        dsoup = BeautifulSoup(detail_html, "html.parser")

        title = ""
        title_el = dsoup.select_one(".title, h2, .video-title")
        if title_el:
            title = title_el.get_text(strip=True)

        actress = ""
        actress_els = dsoup.select(".actress a, .star a, .genre a[href*='actress']")
        actress = ", ".join(a.get_text(strip=True) for a in actress_els[:3])

        date = ""
        date_el = dsoup.select_one(".date, time")
        if date_el:
            date = date_el.get_text(strip=True)

        rating = 0.0
        score_el = dsoup.select_one(".score, .rating")
        if score_el:
            rm = re.search(r"[\d.]+", score_el.get_text(strip=True))
            if rm:
                try:
                    rating = float(rm.group())
                except ValueError:
                    pass

        cover_url = ""
        img = dsoup.select_one(".video-cover img, .cover img, img.preview")
        if img:
            raw = str(img.get("src", "") or img.get("data-src", ""))
            if raw:
                cover_url = normalize_cover_url(raw, f"https://{domain}")

        detail: dict = {
            "title": title,
            "actress": actress,
            "date": date,
            "rating": rating,
            "link": detail_url,
        }
        return (detail, cover_url)

    async def _check_missav(self, code: str) -> str:
        for domain in MISSAV_DOMAINS:
            url = f"https://{domain}/{code}"
            headers = {
                "User-Agent": random.choice(USER_AGENTS),
                "Accept": "text/html,*/*;q=0.8",
            }
            try:
                response = await self.client.get(
                    url, headers=headers, follow_redirects=True, timeout=self.search_timeout
                )
                if response.status_code == 200 and len(response.text) > 5000:
                    if HAS_BS4:
                        soup = BeautifulSoup(response.text, "html.parser")
                        not_found = soup.select_one(".not-found, .no-results, .alert-warning")
                        if not_found:
                            continue
                    return url
            except Exception:
                continue
        return ""

    async def search_actress(
        self, actress_name: str, count: int = 10
    ) -> ActressSearchResult:
        result = ActressSearchResult(actress=actress_name)

        search_config = self.content_getter().get("search_settings", {}) or {}
        missav_domain = str(
            search_config.get("missav_domain", MISSAV_DOMAINS[0])
        ).strip()

        encoded_name = httpx.URL(f"https://{missav_domain}/search/{actress_name}")
        search_url = str(encoded_name)
        result.search_url = search_url

        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7",
            "Referer": f"https://{missav_domain}/",
            "Cookie": "age=1; lang=zh;",
        }

        html = ""
        if HAS_CURL_CFFI:
            try:
                async with CurlAsyncSession() as session:
                    resp = await session.get(
                        search_url, headers=headers, impersonate="chrome131",
                        timeout=self.search_timeout, allow_redirects=True,
                    )
                    if resp.status_code == 200:
                        html = resp.text
            except Exception as err:
                logger.debug(f"JavDaily: MissAV actress curl_cffi 失败: {err}")

        if not html:
            try:
                resp = await self.client.get(
                    search_url, headers=headers, follow_redirects=True,
                    timeout=self.search_timeout,
                )
                if resp.status_code == 200:
                    html = resp.text
            except Exception as err:
                logger.debug(f"JavDaily: MissAV actress httpx 失败: {err}")

        if not html:
            logger.info(f"JavDaily: MissAV actress 未获取到 HTML")
            return result

        logger.info(f"JavDaily: MissAV actress 获取到 {len(html)} chars HTML")

        seen_codes: set[str] = set()

        json_items = self._extract_actress_from_json(html, missav_domain, count)
        if json_items:
            for item in json_items:
                if item.code not in seen_codes:
                    seen_codes.add(item.code)
                    result.videos.append(item)
            logger.info(f"JavDaily: MissAV actress 从 JSON 提取到 {len(result.videos)} 条")

        if not result.videos and HAS_BS4:
            result.videos, seen_codes = await self._extract_actress_from_html(
                html, missav_domain, count, seen_codes
            )
            logger.info(f"JavDaily: MissAV actress 从 HTML 提取到 {len(result.videos)} 条")

        if not result.videos:
            raw_items = self._extract_actress_from_raw(html, missav_domain, count)
            for item in raw_items:
                if item.code not in seen_codes:
                    seen_codes.add(item.code)
                    result.videos.append(item)
            logger.info(f"JavDaily: MissAV actress 从原文正则提取到 {len(result.videos)} 条")

        cover_headers: dict[str, str] = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "image/webp,image/apng,image/*,*/*;q=0.8",
            "Referer": f"https://{missav_domain}/",
        }
        for item in result.videos:
            if item.cover_url:
                path = await self.cache_manager.download_cover(
                    self.client, item.cover_url, cover_headers
                )
                item.cover_path = path or ""

        return result

    def _extract_actress_from_json(
        self, html: str, domain: str, count: int
    ) -> list[ActressVideoItem]:
        items: list[ActressVideoItem] = []
        json_patterns = [
            r'window\.__NUXT__\s*=\s*(.+?)(?:</script>)',
            r'__NEXT_DATA__\s*=\s*(\{.+?})\s*</script>',
            r'"videos"\s*:\s*(\[.+?\])',
            r'"results"\s*:\s*(\[.+?\])',
            r'"data"\s*:\s*(\[.+?\])',
        ]
        for pattern in json_patterns:
            matches = re.findall(pattern, html, re.DOTALL)
            for match_text in matches:
                try:
                    data = json.loads(match_text)
                    if isinstance(data, dict):
                        for key in ("videos", "results", "data", "items", "list"):
                            if key in data and isinstance(data[key], list):
                                data = data[key]
                                break
                    if not isinstance(data, list):
                        continue
                    for entry in data[:count * 2]:
                        if not isinstance(entry, dict):
                            continue
                        code = ""
                        for k in ("code", "dvd_id", "vid", "id", "title"):
                            v = str(entry.get(k, ""))
                            cm = re.search(r"([A-Z]+[-_]\d+)", v)
                            if cm:
                                code = cm.group(1).replace("_", "-")
                                break
                        if not code:
                            continue

                        title = str(entry.get("title", "")) or code
                        cover_url = str(entry.get("cover", "") or entry.get("thumb", "")
                                        or entry.get("image", "") or entry.get("poster", ""))
                        if cover_url:
                            cover_url = normalize_cover_url(cover_url, f"https://{domain}")

                        slug = str(entry.get("slug", "") or entry.get("id", ""))
                        online_url = f"https://{domain}/{slug}" if slug else f"https://{domain}/{code}"

                        date = str(entry.get("date", "") or entry.get("releaseDate", "")
                                   or entry.get("released_at", "") or "")

                        items.append(ActressVideoItem(
                            code=code, title=title, cover_url=cover_url,
                            date=date, online_url=online_url,
                        ))
                    if items:
                        return items
                except (json.JSONDecodeError, Exception):
                    continue
        return items

    async def _extract_actress_from_html(
        self, html: str, domain: str, count: int,
        seen: set[str],
    ) -> tuple[list[ActressVideoItem], set[str]]:
        items: list[ActressVideoItem] = []
        soup = BeautifulSoup(html, "html.parser")

        selectors = [
            "a[href*='works/']",
            "a[href*='/movies/']",
            "a[href*='/videos/']",
            ".grid-item a",
            ".grid-items a",
            ".videos a",
            ".video-thumb a",
            ".thumb a",
            ".movie-item a",
            ".item a",
        ]
        video_cards: list[Any] = []
        for sel in selectors:
            video_cards = soup.select(sel)
            if video_cards:
                break

        if not video_cards:
            all_links = soup.find_all("a", href=True)
            video_cards = [a for a in all_links if re.search(r"[A-Z]+[-_]\d+", str(a.get("href", "")))]

        for card in video_cards[:count * 3]:
            if len(items) >= count:
                break
            try:
                item = self._parse_actress_video_card(card, domain)
                if not item or not item.code or item.code in seen:
                    continue
                seen.add(item.code)
                items.append(item)
            except Exception:
                continue

        return items, seen

    def _extract_actress_from_raw(
        self, html: str, domain: str, count: int
    ) -> list[ActressVideoItem]:
        items: list[ActressVideoItem] = []
        code_pattern = re.compile(r'([A-Z]{2,10}[-_]\d{3,5})')
        href_pattern = re.compile(r'href=["\']([^"\']*)["\']', re.IGNORECASE)
        matches = code_pattern.finditer(html)

        seen: set[str] = set()
        for m in matches:
            code = m.group(1).replace("_", "-")
            if code in seen:
                continue
            seen.add(code)

            start = max(0, m.start() - 300)
            end = min(len(html), m.end() + 300)
            context = html[start:end]

            href_match = href_pattern.search(context)
            href = href_match.group(1) if href_match else ""
            online_url = normalize_cover_url(href, f"https://{domain}") if href.startswith("/") else (href or f"https://{domain}/{code}")

            items.append(ActressVideoItem(
                code=code, title=code, cover_url="",
                date="", online_url=online_url,
            ))
            if len(items) >= count:
                break

        return items

    def _parse_actress_video_card(
        self, element: Any, domain: str
    ) -> Optional[ActressVideoItem]:
        link_el = element if element.name == "a" else element.select_one("a")
        if link_el is None:
            link_el = element

        href = str(link_el.get("href", ""))
        code = ""
        code_match = re.search(r"([A-Z]+[-_]\d+)", href)
        if code_match:
            code = code_match.group(1).replace("_", "-")
        else:
            text = element.get_text(" ", strip=True)
            code_match2 = re.search(r"([A-Z]+[-_]\d+)", text)
            if code_match2:
                code = code_match2.group(1).replace("_", "-")

        if not code:
            return None

        title = code
        title_el = element.select_one(".title, .video-title, strong")
        if title_el:
            title = title_el.get_text(strip=True)
        if title == code:
            img_el = link_el.select_one("img") if link_el else None
            if img_el:
                alt_text = str(img_el.get("alt", "") or img_el.get("title", "") or "")
                if alt_text and alt_text != code:
                    title = alt_text

        cover_url = ""
        img_el = element.select_one("img")
        if img_el:
            raw_src = (
                str(img_el.get("data-src", "") or img_el.get("src", "")
                    or img_el.get("data-original", "") or "")
            )
            if raw_src:
                cover_url = normalize_cover_url(raw_src, f"https://{domain}")

        date = ""
        date_el = element.select_one(".date, time, .meta")
        if date_el:
            date = date_el.get_text(strip=True)

        online_url = normalize_cover_url(href, f"https://{domain}") if href.startswith("/") else href
        if not online_url:
            online_url = f"https://{domain}/{code}"

        return ActressVideoItem(
            code=code,
            title=title,
            cover_url=cover_url,
            date=date,
            online_url=online_url,
        )


class MessageBuilder:
    def __init__(self, content_config_getter: Callable[[], dict]) -> None:
        self.content_config_getter = content_config_getter

    def build_ranking_message(
        self,
        items: list[RankingItem],
        ranking_type: RankingType,
        source_name: str,
        max_images: int = 0,
    ) -> MessageChain:
        content_config = self.content_config_getter()
        template = str(
            content_config.get("message_template", DEFAULT_MESSAGE_TEMPLATE)
        ).replace("\\n", "\n")

        type_label = "每日" if ranking_type == RankingType.DAILY else "每周"
        date_str = datetime.now().strftime("%Y-%m-%d")
        header = f"📊 {source_name} {type_label}榜单 TOP{len(items)}\n{date_str}"

        nodes: list[Node] = []
        nodes.append(Node(uin="0", name="JavDaily", content=[Plain(header)]))

        img_limit = max_images if max_images > 0 else len(items)
        img_count = 0
        for item in items:
            content: list[Any] = []
            if item.cover_path and img_count < img_limit:
                try:
                    content.append(Image.fromFileSystem(item.cover_path))
                    img_count += 1
                except Exception:
                    pass
            text = self._format_item(item, template)
            content.append(Plain(text))
            nodes.append(Node(uin="0", name="JavDaily", content=content))

        chain = MessageChain()
        chain.chain.append(Nodes(nodes=nodes))
        return chain

    def build_item_message(self, item: RankingItem, template: str) -> MessageChain:
        chain = MessageChain()
        if item.cover_path:
            try:
                chain.chain.append(Image.fromFileSystem(item.cover_path))
            except Exception:
                pass
        chain.chain.append(Plain(self._format_item(item, template)))
        return chain

    def build_text_summary(
        self,
        items: list[RankingItem],
        ranking_type: RankingType,
        source_name: str,
    ) -> MessageChain:
        content_config = self.content_config_getter()
        template = str(
            content_config.get("message_template", DEFAULT_MESSAGE_TEMPLATE)
        ).replace("\\n", "\n")

        type_label = "每日" if ranking_type == RankingType.DAILY else "每周"
        date_str = datetime.now().strftime("%Y-%m-%d")
        header = f"📊 {source_name} {type_label}榜单 TOP{len(items)}\n{date_str}\n\n"

        lines: list[str] = [header]
        for item in items:
            lines.append(self._format_item(item, template))
            lines.append("")

        chain = MessageChain()
        chain.chain.append(Plain("\n".join(lines).rstrip()))
        return chain

    def _format_item(self, item: RankingItem, template: str) -> str:
        content_config = self.content_config_getter()
        show_link = bool(content_config.get("show_link", True))

        values = SafeFormatDict(
            rank=item.rank,
            code=item.code,
            title=item.title,
            actress=item.actress or "未知",
            rating=f"{item.rating:.1f}" if item.rating > 0 else "N/A",
            date=item.date or "未知",
            link=item.link,
        )
        text = template.format_map(values)

        extra_lines: list[str] = []
        if show_link and item.link:
            extra_lines.append(f"链接: {item.link}")

        if extra_lines:
            text = text + "\n" + "\n".join(extra_lines)

        return text


class RankingScheduler:
    def __init__(
        self,
        push_config_getter: Callable[[], dict],
        on_push: Callable,
    ) -> None:
        self.push_config_getter = push_config_getter
        self.on_push = on_push
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._last_push_key: Optional[str] = None

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def load_state(self, state: dict) -> None:
        self._last_push_key = state.get("last_push_key")

    def get_state(self) -> dict:
        return {"last_push_key": self._last_push_key}

    async def _run(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(SCHEDULER_CHECK_INTERVAL)

                push_config = self.push_config_getter()
                if not push_config.get("enabled", True):
                    continue

                now = datetime.now()
                push_time = str(push_config.get("push_time", DEFAULT_PUSH_TIME)).strip()

                try:
                    hour, minute = map(int, push_time.split(":"))
                except (ValueError, AttributeError):
                    hour, minute = 9, 0

                if now.hour != hour or now.minute != minute:
                    continue

                ranking_type = RankingType(
                    str(push_config.get("ranking_type", "daily"))
                )

                push_key = self._build_push_key(now, ranking_type)
                if push_key == self._last_push_key:
                    continue
                self._last_push_key = push_key

                if ranking_type == RankingType.WEEKLY:
                    push_day = str(
                        push_config.get("push_day", DEFAULT_PUSH_DAY)
                    ).lower()
                    if push_day in DAY_NAMES and now.weekday() != DAY_NAMES.index(
                        push_day
                    ):
                        continue

                await self.on_push(ranking_type)

            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.error(f"JavDaily: 调度器异常: {err}")
                await asyncio.sleep(60)

    def _build_push_key(self, now: datetime, ranking_type: RankingType) -> str:
        if ranking_type == RankingType.DAILY:
            return f"daily:{now.strftime('%Y-%m-%d')}"
        iso = now.isocalendar()
        return f"weekly:{now.year}-W{iso[1]}"


class CacheCleanupTask:
    def __init__(
        self,
        cache_manager: CoverCacheManager,
        cache_hours_getter: Callable[[], int],
    ) -> None:
        self.cache_manager = cache_manager
        self.cache_hours_getter = cache_hours_getter
        self._task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self) -> None:
        self._running = True
        self.cache_manager.cleanup()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        while self._running:
            try:
                cache_hours = self.cache_hours_getter()
                sleep_seconds = cache_hours * 3600
                await asyncio.sleep(sleep_seconds)

                removed = self.cache_manager.cleanup()
                if removed > 0:
                    logger.info(f"JavDaily: 自动清理缓存，删除 {removed} 个过期文件")
            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.error(f"JavDaily: 缓存清理任务异常: {err}")
                await asyncio.sleep(300)


class Main(Star):
    """每日番号榜单推荐插件，支持 JavBus / JavDB 多数据源。"""

    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}

        self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir = self.data_dir / "cover_cache"

        self.state_file = self.data_dir / "plugin_state.json"
        self._state = self._load_state()

        transport = httpx.AsyncHTTPTransport(retries=2)
        limits = httpx.Limits(max_connections=10, max_keepalive_connections=5)
        self.client = httpx.AsyncClient(
            timeout=DEFAULT_REQUEST_TIMEOUT,
            transport=transport,
            limits=limits,
            follow_redirects=True,
            headers={"User-Agent": random.choice(USER_AGENTS)},
        )

        self.cache_manager = CoverCacheManager(
            cache_dir=self.cache_dir,
            cache_hours=self._cache_hours,
            compress_enabled=self._compress_enabled,
            compress_max_width=self._compress_max_width,
            compress_quality=self._compress_quality,
            compress_fast=self._compress_fast,
        )
        self.message_builder = MessageBuilder(lambda: self.content_config)

        self.sources: dict[str, BaseSource] = {
            "javbus": JavBusSource(
                self.client,
                lambda: self.source_config,
                lambda: self.runtime_config,
            ),
            "javdb": JavDBSource(
                self.client,
                lambda: self.source_config,
                lambda: self.runtime_config,
            ),
        }

        self.scheduler = RankingScheduler(
            push_config_getter=lambda: self.push_config,
            on_push=self._on_scheduled_push,
        )
        self.scheduler.load_state(self._state.get("scheduler", {}))

        self.cache_cleanup = CacheCleanupTask(
            cache_manager=self.cache_manager,
            cache_hours_getter=lambda: self._cache_hours,
        )

        self.code_searcher = CodeSearcher(
            client=self.client,
            sources=self.sources,
            config_getter=lambda: self.source_config,
            runtime_getter=lambda: self.runtime_config,
            content_getter=lambda: self.content_config,
            cache_manager=self.cache_manager,
        )

    @property
    def source_config(self) -> dict[str, Any]:
        return self.config.get("source_settings", {}) or {}

    @property
    def push_config(self) -> dict[str, Any]:
        return self.config.get("push_settings", {}) or {}

    @property
    def content_config(self) -> dict[str, Any]:
        return self.config.get("content_settings", {}) or {}

    @property
    def runtime_config(self) -> dict[str, Any]:
        return self.config.get("runtime_settings", {}) or {}

    @property
    def current_source(self) -> str:
        return str(self.source_config.get("source", DEFAULT_SOURCE)).strip().lower()

    @property
    def push_count(self) -> int:
        return safe_int(
            self.push_config.get("push_count", DEFAULT_PUSH_COUNT),
            DEFAULT_PUSH_COUNT,
            minimum=1,
            maximum=30,
        )

    @property
    def send_cover(self) -> bool:
        return bool(self.content_config.get("send_cover", True))

    @property
    def _cache_hours(self) -> int:
        return safe_int(
            self.runtime_config.get("cache_hours", DEFAULT_CACHE_HOURS),
            DEFAULT_CACHE_HOURS,
            minimum=1,
            maximum=72,
        )

    @property
    def _compress_enabled(self) -> bool:
        return bool(self.content_config.get("compress_cover", True))

    @property
    def _compress_max_width(self) -> int:
        return safe_int(
            self.content_config.get("compress_max_width", COVER_MAX_WIDTH),
            COVER_MAX_WIDTH,
            minimum=100,
            maximum=1920,
        )

    @property
    def _compress_quality(self) -> int:
        return safe_int(
            self.content_config.get("compress_quality", COVER_JPEG_QUALITY),
            COVER_JPEG_QUALITY,
            minimum=10,
            maximum=100,
        )

    @property
    def _compress_fast(self) -> bool:
        return bool(self.content_config.get("compress_fast", False))

    @property
    def _forward_image_limit(self) -> int:
        return safe_int(
            self.content_config.get("forward_image_limit", FORWARD_IMAGE_LIMIT),
            FORWARD_IMAGE_LIMIT,
            minimum=0,
            maximum=50,
        )

    @property
    def _request_interval(self) -> int:
        return safe_int(
            self.runtime_config.get("request_interval", DEFAULT_REQUEST_INTERVAL),
            DEFAULT_REQUEST_INTERVAL,
            minimum=1,
            maximum=30,
        )

    @property
    def _request_interval_jitter(self) -> int:
        return safe_int(
            self.runtime_config.get(
                "request_interval_jitter", DEFAULT_REQUEST_INTERVAL_JITTER
            ),
            DEFAULT_REQUEST_INTERVAL_JITTER,
            minimum=0,
            maximum=10,
        )

    async def initialize(self):
        cm = self.cache_manager
        cm.cache_hours = self._cache_hours
        cm.compress_enabled = self._compress_enabled
        cm.compress_max_width = self._compress_max_width
        cm.compress_quality = self._compress_quality
        cm.compress_fast = self._compress_fast
        await self.scheduler.start()
        await self.cache_cleanup.start()
        logger.info(f"JavDaily: 插件已启动，数据源: {self.current_source}")

    async def terminate(self):
        await self.scheduler.stop()
        await self.cache_cleanup.stop()
        self._save_state()
        try:
            await self.client.aclose()
        except Exception:
            pass

    def _load_state(self) -> dict:
        if not self.state_file.exists():
            return {}
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception as err:
            logger.error(f"JavDaily: 加载状态文件失败: {err}")
            return {}

    def _save_state(self) -> None:
        state = {"scheduler": self.scheduler.get_state()}
        try:
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(self.state_file)
        except Exception as err:
            logger.error(f"JavDaily: 保存状态文件失败: {err}")

    def _get_source(self, source_name: str = "") -> BaseSource:
        name = source_name or self.current_source
        source = self.sources.get(name)
        if not source:
            raise ValueError(f"未知数据源: {name}")
        return source

    async def _fetch_ranking(
        self, ranking_type: RankingType, source_name: str = ""
    ) -> list[RankingItem]:
        source = self._get_source(source_name)
        items = await source.fetch_ranking(ranking_type, self.push_count)

        if not items:
            return items

        if self.send_cover:
            await self._download_covers(items, source)

        return items

    async def _download_covers(
        self, items: list[RankingItem], source: BaseSource
    ) -> None:
        cover_headers: dict[str, str] = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "image/webp,image/apng,image/*,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": "https://www.dmm.co.jp/",
        }

        for item in items:
            if item.cover_url:
                path = await self.cache_manager.download_cover(
                    self.client, item.cover_url, cover_headers
                )
                item.cover_path = path or ""
                delay = random_delay(self._request_interval, self._request_interval_jitter)
                await asyncio.sleep(delay)
            else:
                item.cover_path = ""

    async def _send_ranking_to_targets(
        self, items: list[RankingItem], ranking_type: RankingType
    ) -> None:
        source = self._get_source()
        targets = self.push_config.get("push_targets", [])
        if not targets:
            logger.warning("JavDaily: 未配置推送目标，跳过推送")
            return

        for target in targets:
            target_str = str(target).strip()
            if not target_str:
                continue
            await self._send_to_single_target(target_str, items, ranking_type, source)

        self.cache_manager.cleanup()
        self._save_state()

    async def _send_to_single_target(
        self,
        target: str,
        items: list[RankingItem],
        ranking_type: RankingType,
        source: BaseSource,
    ) -> None:
        img_limit = self._forward_image_limit if self.send_cover else 0
        if img_limit > 0:
            limits_to_try = [img_limit, max(1, img_limit // 2), 1, 0]
        else:
            limits_to_try = [0]

        for limit in limits_to_try:
            chain = self.message_builder.build_ranking_message(
                items, ranking_type, source.get_name(), max_images=limit,
            )
            try:
                await self.context.send_message(target, chain)
                tag = f"带{limit}张图" if limit > 0 else "纯文本"
                logger.info(f"JavDaily: 已推送到 {target} ({tag})")
                return
            except Exception as err:
                tag = f"带{limit}张图" if limit > 0 else "纯文本"
                logger.warning(f"JavDaily: 合并转发({tag})失败 target={target}: {err}")

        try:
            await self._send_items_individually(target, items, ranking_type, source)
        except Exception as err:
            logger.error(f"JavDaily: 逐条发送失败 target={target}: {err}")
            try:
                summary_chain = self.message_builder.build_text_summary(
                    items, ranking_type, source.get_name()
                )
                await self.context.send_message(target, summary_chain)
            except Exception as err2:
                logger.error(f"JavDaily: 纯文本摘要推送也失败 target={target}: {err2}")

    async def _send_items_individually(
        self,
        target: str,
        items: list[RankingItem],
        ranking_type: RankingType,
        source: BaseSource,
    ) -> None:
        content_config = self.content_config
        template = str(
            content_config.get("message_template", DEFAULT_MESSAGE_TEMPLATE)
        ).replace("\\n", "\n")

        type_label = "每日" if ranking_type == RankingType.DAILY else "每周"
        date_str = datetime.now().strftime("%Y-%m-%d")
        header = f"📊 {source.get_name()} {type_label}榜单 TOP{len(items)}\n{date_str}"

        header_chain = MessageChain()
        header_chain.chain.append(Plain(header))
        try:
            await self.context.send_message(target, header_chain)
        except Exception as err:
            logger.error(f"JavDaily: 发送标题失败 target={target}: {err}")

        failed_count = 0
        for item in items:
            text = self.message_builder._format_item(item, template)
            sent_ok = False

            if item.cover_path:
                try:
                    item_chain = MessageChain()
                    item_chain.chain.append(Image.fromFileSystem(item.cover_path))
                    item_chain.chain.append(Plain(text))
                    await self.context.send_message(target, item_chain)
                    sent_ok = True
                except Exception as err:
                    logger.debug(f"JavDaily: 带图发送 {item.code} 失败: {err}")

            if not sent_ok:
                try:
                    text_chain = MessageChain()
                    text_chain.chain.append(Plain(text))
                    await self.context.send_message(target, text_chain)
                except Exception as err:
                    failed_count += 1
                    logger.error(f"JavDaily: 发送条目 {item.code} 失败 target={target}: {err}")

            await asyncio.sleep(1)

        if failed_count >= len(items):
            logger.warning(f"JavDaily: 逐条发送全部失败，尝试纯文本摘要")
            summary_chain = self.message_builder.build_text_summary(
                items, ranking_type, source.get_name()
            )
            try:
                await self.context.send_message(target, summary_chain)
            except Exception as err:
                logger.error(f"JavDaily: 纯文本摘要也发送失败: {err}")

    async def _send_ranking_to_event(
        self,
        event: AstrMessageEvent,
        items: list[RankingItem],
        ranking_type: RankingType,
    ) -> bool:
        source = self._get_source()
        target = event.unified_msg_origin

        img_limit = self._forward_image_limit if self.send_cover else 0
        if img_limit > 0:
            limits_to_try = [img_limit, max(1, img_limit // 2), 1, 0]
        else:
            limits_to_try = [0]

        for limit in limits_to_try:
            chain = self.message_builder.build_ranking_message(
                items, ranking_type, source.get_name(), max_images=limit,
            )
            try:
                await self.context.send_message(target, chain)
                return True
            except Exception as err:
                tag = f"带{limit}张图" if limit > 0 else "纯文本"
                logger.warning(f"JavDaily: 合并转发({tag})失败: {err}")

        try:
            await self._send_items_individually(target, items, ranking_type, source)
            return True
        except Exception as err:
            logger.error(f"JavDaily: 逐条发送也失败: {err}")
            return False

    async def _on_scheduled_push(self, ranking_type: RankingType) -> None:
        logger.info(f"JavDaily: 开始定时推送 ({ranking_type.value})")
        try:
            items = await self._fetch_ranking(ranking_type)
            if not items:
                logger.warning("JavDaily: 定时推送获取榜单为空")
                return
            await self._send_ranking_to_targets(items, ranking_type)
            logger.info(f"JavDaily: 定时推送完成，共 {len(items)} 条")
        except Exception as err:
            logger.error(f"JavDaily: 定时推送失败: {err}")

    @filter.command("jav")
    async def command_jav(self, event: AstrMessageEvent):
        message_str = str(
            getattr(event, "message_str", "")
            or getattr(event.message_obj, "message_str", "")
            or ""
        ).strip()

        code = self._extract_code_from_message(message_str)
        if code:
            async for msg in self._handle_code_search(event, code):
                yield msg
            return

        actress_name = self._extract_actress_from_message(message_str)
        if actress_name:
            async for msg in self._handle_actress_search(event, actress_name):
                yield msg
            return

        ranking_type = RankingType(
            str(self.push_config.get("ranking_type", "daily"))
        )
        items = await self._fetch_ranking(ranking_type)
        if not items:
            yield event.plain_result("获取榜单失败，请检查数据源配置或网络连接。")
            return
        success = await self._send_ranking_to_event(event, items, ranking_type)
        if not success:
            chain = self.message_builder.build_text_summary(
                items, ranking_type, self._get_source().get_name()
            )
            yield event.chain_result(chain.chain)

    @staticmethod
    def _extract_code_from_message(message: str) -> str:
        parts = message.strip().split()
        if len(parts) < 2:
            return ""
        candidate = parts[-1].upper().strip()
        if re.match(r"^[A-Z]+[-_]\d+$", candidate):
            return candidate.replace("_", "-")
        return ""

    @staticmethod
    def _extract_actress_from_message(message: str) -> str:
        parts = message.strip().split(None, 1)
        if len(parts) < 2:
            return ""
        candidate = parts[1].strip()
        if not candidate:
            return ""
        if re.match(r"^[A-Z]+[-_]\d+$", candidate.upper()):
            return ""
        return candidate

    async def _handle_code_search(
        self, event: AstrMessageEvent, code: str
    ):
        yield event.plain_result(f"🔍 正在搜索 {code}，请稍候...")
        try:
            result = await self.code_searcher.search(code)
        except Exception as err:
            logger.error(f"JavDaily: 搜索 {code} 失败: {err}")
            yield event.plain_result(f"❌ 搜索 {code} 失败: {err}")
            return

        text = self._format_search_result(result)
        chain = MessageChain()
        if result.cover_path:
            try:
                chain.chain.append(Image.fromFileSystem(result.cover_path))
            except Exception:
                pass
        chain.chain.append(Plain(text))
        yield event.chain_result(chain.chain)

    def _format_search_result(self, r: CodeSearchResult) -> str:
        lines: list[str] = [f"🔍 番号搜索结果: {r.code}"]
        if r.title:
            lines.append(f"标题: {r.title}")
        if r.actresses:
            lines.append(f"女优: {r.actresses}")
        if r.date:
            lines.append(f"日期: {r.date}")
        if r.rating > 0:
            lines.append(f"评分: {r.rating:.1f}")

        lines.append("")

        if r.detail_url:
            lines.append(f"🔗 详情页: {r.detail_url}")

        if r.online_url:
            lines.append(f"📺 在线观看: {r.online_url}")

        return "\n".join(lines)

    async def _handle_actress_search(
        self, event: AstrMessageEvent, actress_name: str
    ):
        search_config = self.content_config.get("search_settings", {}) or {}
        if not bool(search_config.get("actress_search_enabled", True)):
            yield event.plain_result("女优搜索功能未启用，请在管理面板中开启。")
            return

        yield event.plain_result(f"🔍 正在搜索女优: {actress_name}，请稍候...")
        try:
            count = safe_int(
                search_config.get("actress_search_count", 10),
                10, minimum=1, maximum=30,
            )
            result = await self.code_searcher.search_actress(actress_name, count)
        except Exception as err:
            logger.error(f"JavDaily: 搜索女优 {actress_name} 失败: {err}")
            yield event.plain_result(f"❌ 搜索女优 {actress_name} 失败: {err}")
            return

        if not result.videos:
            yield event.plain_result(
                f"未找到女优「{actress_name}」的相关视频。\n"
                f"🔗 搜索页: {result.search_url}"
            )
            return

        show_online = bool(search_config.get("actress_search_show_online", True))
        with_cover = bool(self.content_config.get("send_cover", True))

        nodes: list[Node] = []
        header = f"👩 女优搜索: {actress_name}\n共找到 {len(result.videos)} 个作品"
        nodes.append(Node(uin="0", name="JavDaily", content=[Plain(header)]))

        for idx, v in enumerate(result.videos, 1):
            content: list[Any] = []
            if with_cover and v.cover_path:
                try:
                    content.append(Image.fromFileSystem(v.cover_path))
                except Exception:
                    pass

            text_parts: list[str] = [f"🏅 #{idx} {v.code}"]
            if v.title and v.title != v.code:
                text_parts.append(v.title)
            if v.date:
                text_parts.append(f"日期: {v.date}")
            if show_online and v.online_url:
                text_parts.append(f"▶ {v.online_url}")
            content.append(Plain("\n".join(text_parts)))

            nodes.append(Node(uin="0", name="JavDaily", content=content))

        if result.search_url:
            nodes.append(Node(uin="0", name="JavDaily", content=[
                Plain(f"🔗 更多搜索结果: {result.search_url}")
            ]))

        chain = MessageChain()
        chain.chain.append(Nodes(nodes=nodes))
        yield event.chain_result(chain.chain)

    @filter.command("jav_daily")
    async def command_jav_daily(self, event: AstrMessageEvent):
        items = await self._fetch_ranking(RankingType.DAILY)
        if not items:
            yield event.plain_result("获取每日榜单失败，请检查数据源配置或网络连接。")
            return
        success = await self._send_ranking_to_event(event, items, RankingType.DAILY)
        if not success:
            chain = self.message_builder.build_text_summary(
                items, RankingType.DAILY, self._get_source().get_name()
            )
            yield event.chain_result(chain.chain)

    @filter.command("jav_weekly")
    async def command_jav_weekly(self, event: AstrMessageEvent):
        items = await self._fetch_ranking(RankingType.WEEKLY)
        if not items:
            yield event.plain_result("获取每周榜单失败，请检查数据源配置或网络连接。")
            return
        success = await self._send_ranking_to_event(event, items, RankingType.WEEKLY)
        if not success:
            chain = self.message_builder.build_text_summary(
                items, RankingType.WEEKLY, self._get_source().get_name()
            )
            yield event.chain_result(chain.chain)

    @filter.command("jav_source")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def command_jav_source(self, event: AstrMessageEvent):
        message_str = str(
            getattr(event, "message_str", "")
            or getattr(event.message_obj, "message_str", "")
            or ""
        ).strip()
        parts = message_str.split()
        if len(parts) < 2:
            current = self.current_source
            yield event.plain_result(
                f"当前数据源: {current}\n用法: /jav_source <javbus/javdb>"
            )
            return

        new_source = parts[1].lower().strip()
        if new_source not in self.sources:
            yield event.plain_result(
                f"不支持的数据源: {new_source}\n可用: javbus, javdb"
            )
            return

        if "source_settings" not in self.config:
            self.config["source_settings"] = {}
        self.config["source_settings"]["source"] = new_source
        yield event.plain_result(f"✅ 数据源已切换为: {new_source}")

    @filter.command("jav_test")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def command_jav_test(self, event: AstrMessageEvent):
        source = self._get_source()
        ok, msg = await source.test_connectivity()
        if ok:
            yield event.plain_result(f"✅ {msg}")
        else:
            yield event.plain_result(f"❌ {msg}")
