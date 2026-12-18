# Cloudflare Workers 公网门户部署说明

本目录提供一个零源站带宽占用的边缘缓存代理 Worker，将 `bili-clipper site-portal publish` 上传至 Google Drive 的静态站点（`index.html`、`data/registry.json`、`data/sessions/*.json`、`*_sheet.jpg`）缓存到 Cloudflare KV 与 Edge Cache，对外提供全球 HTTPS 访问。

## 架构特点

- **三级回源缓存**：Edge Cache (`caches.default`) → Cloudflare KV (`SITE_KV`) → Google Drive (`site_manifest.json` 索引)。
- **增量版本控制**：仅当资源 `sha256[:16]` hash 变化时才重新拉取，配合 `ETag` / `304` 秒级响应。
- **热刷新接口**：`GET` 或 `POST /_sync` 主动拉取最新 `site_manifest.json` 并预热核心路由（支持可选 `SYNC_TOKEN` Bearer 鉴权）。
- **健康探针**：`GET /_health` 返回当前已加载版本号与文件数。

## 部署步骤

1. 先在服务器端首次构建并发布站点以获得 `manifest_file_id`：
   ```bash
   bili-clipper site-portal build
   bili-clipper site-portal publish
   ```
   记录输出的 `manifest_download_url`。

2. 安装 Wrangler 并登录 Cloudflare：
   ```bash
   npm install -g wrangler
   wrangler login
   ```

3. 创建 KV Namespace：
   ```bash
   wrangler kv namespace create bili-clipper-portal-kv
   ```

4. 复制配置模板并填入 KV ID 与 `MANIFEST_URL`：
   ```bash
   cp wrangler.example.toml wrangler.toml
   ```

5. （推荐）配置 `/_sync` 保护密钥：
   ```bash
   wrangler secret put SYNC_TOKEN
   ```
   并将同一密钥写入服务端 `.env` 的 `PORTAL_SYNC_TOKEN`。

6. 部署并预热验证：
   ```bash
   wrangler deploy
   curl -fsS "https://<your-worker>.<subdomain>.workers.dev/_sync"
   curl -fsS "https://<your-worker>.<subdomain>.workers.dev/_health"
   ```
