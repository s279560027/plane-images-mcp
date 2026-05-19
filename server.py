"""MCP-сервер plane-images.

Отдаёт картинки/вложения из self-hosted Plane как MCP ImageContent
(base64 + MIME), чтобы LLM в OpenCode/Cursor действительно видела изображения,
а не только URL из description_html.

Переменные окружения:
    PLANE_BASE_URL        — базовый URL инстанса Plane (например, https://plane.example.com).
    PLANE_API_KEY         — Plane API key (X-API-Key).
    PLANE_WORKSPACE_SLUG  — slug рабочего пространства.
"""

from __future__ import annotations

import io
import logging
import os
import re
from typing import Iterable
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from mcp.types import ImageContent
from PIL import Image as PILImage

logger = logging.getLogger("plane-images-mcp")

PLANE_BASE_URL = os.environ.get("PLANE_BASE_URL", "").rstrip("/")
PLANE_API_KEY = os.environ.get("PLANE_API_KEY", "")
PLANE_WORKSPACE_SLUG = os.environ.get("PLANE_WORKSPACE_SLUG", "")

if not PLANE_BASE_URL or not PLANE_API_KEY or not PLANE_WORKSPACE_SLUG:
    logger.warning(
        "PLANE_BASE_URL / PLANE_API_KEY / PLANE_WORKSPACE_SLUG не заданы — "
        "сервер запустится, но запросы к Plane будут падать."
    )

DEFAULT_TIMEOUT = httpx.Timeout(30.0)
DEFAULT_MAX_EDGE_PX = 1600
DEFAULT_MAX_BYTES = 4 * 1024 * 1024

# Принимаем поддомены/пути той же базы (например, assets.plane.example.com).
_BASE_NETLOC = urlparse(PLANE_BASE_URL).netloc if PLANE_BASE_URL else ""

mcp = FastMCP("plane-images")


def _is_plane_url(url: str) -> bool:
    """URL относится к нашему инстансу Plane → к нему можно подмешивать X-API-Key."""
    if not PLANE_BASE_URL:
        return False
    netloc = urlparse(url).netloc
    if not netloc:
        return False
    return netloc == _BASE_NETLOC or netloc.endswith("." + _BASE_NETLOC)


def _auth_headers_for(url: str) -> dict[str, str]:
    if _is_plane_url(url) and PLANE_API_KEY:
        return {"X-API-Key": PLANE_API_KEY, "Accept": "*/*"}
    return {"Accept": "*/*"}


def _normalize_url(url: str) -> str:
    """Если в HTML встречаются относительные ссылки — клеим к PLANE_BASE_URL."""
    if url.startswith(("http://", "https://", "data:")):
        return url
    if not PLANE_BASE_URL:
        return url
    return urljoin(PLANE_BASE_URL + "/", url.lstrip("/"))


# /api/assets/v2/workspaces/<slug>/<uuid>/... — internal proxy эндпоинт Plane,
# который НЕ принимает X-API-Key (только session cookie веб-клиента).
# Чтобы скачать ассет по API-ключу, нужно сначала запросить
# /api/v1/workspaces/<slug>/assets/<uuid>/ и получить одноразовый подписанный
# proxy-download URL, который уже работает без авторизации.
_ASSET_PROXY_RE = re.compile(
    r"/api/assets/v[12]/workspaces/(?P<slug>[^/]+)/(?P<uuid>[0-9a-fA-F-]{36})/?"
)


def _resolve_plane_asset_url(url: str) -> str:
    """Если URL ведёт на /api/assets/v2/.../<uuid>/, спрашиваем у REST подписанный URL.

    На остальные URL возвращаем без изменений.
    """
    if not _is_plane_url(url):
        return url
    match = _ASSET_PROXY_RE.search(urlparse(url).path)
    if not match:
        return url

    slug = match.group("slug")
    asset_id = match.group("uuid")
    api_url = f"{PLANE_BASE_URL}/api/v1/workspaces/{slug}/assets/{asset_id}/"
    headers = _auth_headers_for(api_url) | {"Accept": "application/json"}
    with httpx.Client(
        timeout=DEFAULT_TIMEOUT,
        follow_redirects=True,
        headers=headers,
    ) as client:
        resp = client.get(api_url)
        resp.raise_for_status()
        data = resp.json()
    signed = data.get("asset_url")
    if not signed:
        raise RuntimeError(
            f"Plane вернул JSON без asset_url для {asset_id}: {data!r}"
        )
    return signed


def _download_bytes(url: str) -> tuple[bytes, str]:
    """Скачивает URL, возвращает (bytes, content_type).

    Для приватных ассетов Plane (/api/assets/v2/...) сначала превращает URL
    в одноразовый подписанный proxy-download, который скачивается без
    заголовков авторизации (подпись внутри самого URL).
    """
    url = _normalize_url(url)
    resolved = _resolve_plane_asset_url(url)
    # На подписанный proxy-download шлём БЕЗ X-API-Key — подпись внутри URL,
    # а лишний заголовок может сбить логику аутентификации сервера.
    if resolved != url:
        headers = {"Accept": "*/*"}
    else:
        headers = _auth_headers_for(url)
    with httpx.Client(
        timeout=DEFAULT_TIMEOUT,
        follow_redirects=True,
        headers=headers,
    ) as client:
        resp = client.get(resolved)
        resp.raise_for_status()
        content_type = (resp.headers.get("content-type") or "").split(";")[0].strip()
        return resp.content, content_type


def _bytes_to_image_content(
    raw: bytes,
    content_type: str,
    max_edge_px: int,
    max_bytes: int,
) -> ImageContent:
    """Конвертирует байты в ImageContent с авто-resize до max_edge_px и max_bytes."""
    if content_type.startswith("image/svg"):
        return Image(data=raw, format="svg").to_image_content()

    pil_image = PILImage.open(io.BytesIO(raw))
    pil_image.load()

    if pil_image.mode in ("P", "LA"):
        pil_image = pil_image.convert("RGBA")

    if max_edge_px > 0 and max(pil_image.size) > max_edge_px:
        pil_image.thumbnail((max_edge_px, max_edge_px), PILImage.LANCZOS)

    if pil_image.mode == "RGBA":
        out_format = "PNG"
    elif pil_image.mode == "RGB":
        out_format = "JPEG"
    else:
        pil_image = pil_image.convert("RGB")
        out_format = "JPEG"

    quality = 85
    while True:
        buf = io.BytesIO()
        save_kwargs: dict[str, object] = {"format": out_format, "optimize": True}
        if out_format == "JPEG":
            save_kwargs["quality"] = quality
        pil_image.save(buf, **save_kwargs)
        data = buf.getvalue()
        if len(data) <= max_bytes or quality <= 40 or out_format != "JPEG":
            break
        quality -= 10

    return Image(data=data, format=out_format.lower()).to_image_content()


def _extract_image_urls(html: str | None) -> list[str]:
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    urls: list[str] = []
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src")
        if src and not src.startswith("data:"):
            urls.append(src)
    return urls


def _dedup(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _plane_api_get(path: str) -> dict:
    if not PLANE_BASE_URL or not PLANE_WORKSPACE_SLUG:
        raise RuntimeError("PLANE_BASE_URL / PLANE_WORKSPACE_SLUG не настроены")
    url = f"{PLANE_BASE_URL}/api/v1/workspaces/{PLANE_WORKSPACE_SLUG}{path}"
    headers = _auth_headers_for(url) | {"Accept": "application/json"}
    with httpx.Client(timeout=DEFAULT_TIMEOUT, follow_redirects=True, headers=headers) as client:
        resp = client.get(url)
        resp.raise_for_status()
        return resp.json()


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@mcp.tool()
def fetch_image_url(
    url: str,
    max_edge_px: int = DEFAULT_MAX_EDGE_PX,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> ImageContent:
    """Скачать произвольный URL с картинкой и вернуть как ImageContent.

    К URL внутри PLANE_BASE_URL автоматически добавляется X-API-Key.
    Большие картинки ужимаются по большей стороне до max_edge_px и
    переупаковываются в JPEG/PNG так, чтобы итоговый размер был <= max_bytes.
    """

    raw, content_type = _download_bytes(url)
    if not content_type.startswith("image/"):
        content_type = "image/png"
    return _bytes_to_image_content(raw, content_type, max_edge_px, max_bytes)


@mcp.tool()
def list_work_item_image_urls(project_id: str, work_item_id: str) -> list[str]:
    """Вернуть список URL картинок, упомянутых в описании задачи и её комментариях.

    Не скачивает байты — полезно для текстовых моделей или предварительного просмотра.
    """

    issue = _plane_api_get(f"/projects/{project_id}/issues/{work_item_id}/")
    comments_payload = _plane_api_get(
        f"/projects/{project_id}/issues/{work_item_id}/comments/"
    )
    if isinstance(comments_payload, dict) and "results" in comments_payload:
        comments = comments_payload["results"]
    elif isinstance(comments_payload, list):
        comments = comments_payload
    else:
        comments = []

    urls = _extract_image_urls(issue.get("description_html"))
    for comment in comments:
        urls.extend(_extract_image_urls(comment.get("comment_html")))

    return _dedup(_normalize_url(u) for u in urls)


@mcp.tool()
def fetch_work_item_images(
    project_id: str,
    work_item_id: str,
    max_edge_px: int = DEFAULT_MAX_EDGE_PX,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_images: int = 10,
) -> list[ImageContent]:
    """Скачать все картинки из описания и комментариев задачи Plane.

    Шаги:
      1) Достаём description_html и comment_html через Plane API.
      2) Парсим <img src=...>.
      3) Скачиваем каждую, ужимаем и возвращаем как ImageContent.
    """

    urls = list_work_item_image_urls(project_id, work_item_id)
    if max_images and max_images > 0:
        urls = urls[:max_images]

    images: list[ImageContent] = []
    for url in urls:
        try:
            images.append(fetch_image_url(url, max_edge_px=max_edge_px, max_bytes=max_bytes))
        except Exception as exc:  # noqa: BLE001 — логируем и продолжаем
            logger.warning("Не удалось скачать %s: %s", url, exc)
    return images


@mcp.tool()
def fetch_plane_asset(asset_id: str, max_edge_px: int = DEFAULT_MAX_EDGE_PX) -> ImageContent:
    """Скачать ассет Plane по UUID.

    Под капотом: дёргаем /api/v1/workspaces/<slug>/assets/<asset_id>/ с X-API-Key,
    получаем одноразовый подписанный proxy-download URL и качаем по нему.
    """

    if not _UUID_RE.match(asset_id):
        raise ValueError(f"asset_id не похож на UUID: {asset_id!r}")
    # Передаём proxy-URL — _download_bytes сам распознает и зарезолвит
    # через REST в подписанный URL.
    proxy_url = (
        f"{PLANE_BASE_URL}/api/assets/v2/workspaces/{PLANE_WORKSPACE_SLUG}/{asset_id}/"
    )
    return fetch_image_url(proxy_url, max_edge_px=max_edge_px)


if __name__ == "__main__":
    mcp.run()
