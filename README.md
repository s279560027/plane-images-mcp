# plane-images-mcp

Маленький MCP-сервер, который скачивает картинки и вложения из **self-hosted Plane**
и отдаёт их LLM в виде `ImageContent` (base64 + MIME). Нужен потому, что
официальный `plane-mcp-server` возвращает только `description_html` /
`comment_html` с `<img src="...">`, а файлы за этими URL спрятаны за
авторизацией (`X-API-Key`), и универсальные «image-fetch» MCP добавлять
заголовки авторизации не умеют.

## Установка

```bash
cd ~/projects/plane-images-mcp
uv sync
```

## Переменные окружения

| Переменная             | Описание                                           |
| ---------------------- | -------------------------------------------------- |
| `PLANE_BASE_URL`       | База инстанса Plane, напр. `https://plane.example.com` |
| `PLANE_API_KEY`        | Personal API key (заголовок `X-API-Key`)           |
| `PLANE_WORKSPACE_SLUG` | Slug рабочего пространства, напр. `xops`           |

## Тулзы

- `fetch_image_url(url, max_edge_px=1600, max_bytes=4MB)` — скачивает любой URL
  и возвращает как `ImageContent`. Для URL внутри `PLANE_BASE_URL` автоматически
  цепляет `X-API-Key`. Большие картинки ужимаются по большей стороне до
  `max_edge_px` и переупаковываются в JPEG/PNG, чтобы влезть в `max_bytes`.

  > Важно: внутренний эндпоинт Plane `GET /api/assets/v2/workspaces/<slug>/<uuid>/`
  > **не принимает X-API-Key** (только session cookie веб-клиента). Поэтому
  > при скачивании URL такого вида сервер сначала дёргает
  > `GET /api/v1/workspaces/<slug>/assets/<uuid>/` с ключом, получает поле
  > `asset_url` (одноразовый подписанный proxy-download URL) и качает уже
  > по нему без авторизации.
- `list_work_item_image_urls(project_id, work_item_id)` — возвращает массив
  URL картинок из описания задачи и её комментариев. Полезно для текстовых
  моделей.
- `fetch_work_item_images(project_id, work_item_id, max_images=10)` —
  всё в один вызов: парсит `description_html` / `comment_html`, скачивает
  каждую картинку и возвращает список `ImageContent`.
- `fetch_plane_asset(asset_id)` — точечно скачивает ассет по UUID через
  `/api/assets/v2/workspaces/<slug>/<asset_id>/`.

## Подключение в OpenCode

В `~/.config/opencode/opencode.jsonc` внутри `"mcp": { ... }`:

```jsonc
"plane-images": {
  "type": "local",
  "command": [
    "uv", "run", "--directory", "/home/alex/projects/plane-images-mcp",
    "python", "server.py"
  ],
  "environment": {
    "PLANE_API_KEY": "your_plane_api_key",
    "PLANE_BASE_URL": "https://plane.example.com",
    "PLANE_WORKSPACE_SLUG": "workspace-slug"
  },
  "enabled": true
}
```

> ⚠️ Чтобы LLM реально видела картинки, нужна модель с `image` во
> `modalities.input` — у HydraGPT это `kimi-k2p6` или `kimi-k2p5`.
> GLM/DeepSeek/MiniMax в текущем конфиге картинки **не примут**.

## Локальная проверка

```bash
PLANE_BASE_URL=https://plane.example.com \
PLANE_API_KEY=your_plane_api_key \
PLANE_WORKSPACE_SLUG=workspace-slug \
uv run python server.py
```

Сервер запустится в stdio-режиме (его дальше дёргает OpenCode/Cursor).
Для отладки удобно подключиться через MCP Inspector:

```bash
npx @modelcontextprotocol/inspector \
  uv run --directory ~/projects/plane-images-mcp python server.py
```
