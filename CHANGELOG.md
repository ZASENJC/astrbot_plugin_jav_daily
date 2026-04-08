# Changelog

## v0.4.0 (2026-04-08)

### 新功能

- **女优搜索** — `/jav <女优名>` 命令（如 `/jav 深田えいみ`），从 MissAV 搜索女优作品列表
  - 并行解析页面，支持 curl_cffi + httpx 双通道
  - 返回番号、标题、日期、在线观看链接
- **搜索设置分区** — `content_settings.search_settings` 子对象，独立控制搜索行为
  - `actress_search_enabled`（默认开启）— 女优搜索开关
  - `actress_search_count`（默认 10）— 返回作品数量
  - `actress_search_show_online`（默认开启）— 是否附带在线链接
  - `missav_domain`（默认 missav.ws）— 可配置镜像站

### 修复

- **移除磁力链接功能** — 删除所有磁力链接相关代码和配置
- **修复番号搜索 async generator 错误** — `command_jav` 改用 `async for` 委托生成器

### 命令更新

| 命令 | 说明 |
|------|------|
| `/jav` | 无参数: 获取榜单 |
| `/jav ABC-123` | 番号格式: 搜索番号详情 |
| `/jav 深田えいみ` | 其他文本: 搜索女优作品 |

---

## v0.3.1 (2026-04-08)

### 优化

- **封面压缩重构** — 压缩结果缓存到磁盘，避免每次重复压缩同一张图
- **快速压缩模式** — 新增 `compress_fast`（默认开启），使用双线性插值 + 低质量 JPEG，大幅提升压缩和发送速度
- **可配置压缩参数** — 新增 `compress_cover`（开关）、`compress_max_width`（最大宽度）、`compress_quality`（JPEG 质量）
- 压缩输出统一为 `.jpg` 格式 + `optimize=True`，进一步减小文件体积

### 配置新增（内容设置）

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `compress_cover` | true | 启用自动压缩 |
| `compress_fast` | true | 快速压缩模式 |
| `compress_max_width` | 400 | 最大宽度像素 |
| `compress_quality` | 75 | JPEG 质量 |

---

## v0.3.0 (2026-04-08)

### 新功能

- **番号搜索** — `/jav <番号>` 命令（如 `/jav ABC-123`），自动从多个源搜索磁力链接
  - 优先 JavBus / JavDB 获取磁力，无结果时回退到 Sukebei 等备用源
  - 并行执行所有搜索，超时自动取消（可配置 `search_timeout`）
  - 返回标题、女优、日期、评分、封面、磁力链接、详情页链接
- **在线观看链接** — `content_settings.show_online`（默认开启），自动检查 missav 等站点是否有在线视频
- **搜索结果带封面** — 搜索结果附带压缩后的封面图

### 命令更新

| 命令 | 说明 |
|------|------|
| `/jav` | 获取榜单（无参数时行为不变） |
| `/jav ABC-123` | 搜索指定番号的磁力链接和在线地址 |

### 配置新增

- `content_settings.show_online` — 搜索时显示在线观看链接（默认 true）
- `runtime_settings.search_timeout` — 番号搜索超时秒数（默认 15）

---

## v0.2.1 (2026-04-08)

### 修复

- **QQ 合并转发发送失败回退** — 当 QQ `send_group_forward_msg` 返回 retcode=1200 时，自动回退为逐条发送模式（先发标题，再逐条发送封面+信息），确保消息一定能送达

---

## v0.2.0 (2026-04-08)

### 修复

- **JavDB 榜单 URL** — 修正为正确的 `/rankings/movies?p=daily&t=censored` 格式
- **封面图发送失败** — 新增 Pillow 图片压缩，封面图自动压缩到最大宽度 400px / JPEG 80 质量，解决 QQ 转发消息因图片过大导致发送失败的问题
- **JavBus 封面图解析** — 增加 `#waterfall .item > a`、`#waterfall a` 等备选 CSS 选择器；增加 `data-original`、`data-lazy-src` 懒加载属性支持；增加 debug 日志输出选择器命中数量
- **封面下载请求头** — 封面图下载使用 `Referer: https://www.dmm.co.jp/` 避免被 CDN 拒绝

### 新功能

- **显示网页链接** — `content_settings.show_link`（默认开启），在消息末尾附带详情页链接
- **显示磁力链接** — `content_settings.show_magnet`（默认关闭），自动访问番号详情页获取第一个磁力链接（会增加请求量）
- **自动缓存清理** — 新增后台清理任务，每隔 `cache_hours` 小时自动清理过期的封面图和压缩图缓存；插件启动时执行一次清理
- **磁力链接抓取** — `JavBusSource.fetch_magnet()` 和 `JavDBSource.fetch_magnet()` 分别实现详情页磁力链接提取

### 其他

- `requirements.txt` 新增 `Pillow` 依赖
- 消息模板支持 `{link}` 和 `{magnet}` 变量，由 `show_link` / `show_magnet` 开关控制是否自动追加

---

## v0.1.0 (2026-04-08)

初始版本发布。

### 功能

- **多数据源支持**：JavBus（最新影片）与 JavDB（榜单），可在管理面板或通过 `/jav_source` 命令切换
- **每日/每周榜单**：支持日榜与周榜两种推送模式，可在配置中选择
- **定时推送**：可配置推送时间（日榜每天、周榜每周指定星期几），自动推送到指定会话
- **手动查询**：`/jav`、`/jav_daily`、`/jav_weekly` 命令随时获取榜单
- **合并转发消息**：榜单以 QQ 合并转发格式展示，紧凑美观
- **封面图推送**：可选择是否附带封面图，封面自动下载缓存
- **可配置推送数量**：支持推送前 N 条（1-30）
- **连通性测试**：`/jav_test` 命令检测当前数据源是否可达
- **反爬策略**：随机 User-Agent、请求间隔抖动、curl_cffi 绕过 Cloudflare（JavDB）
- **自定义消息模板**：支持配置单条消息的展示格式

### 命令

| 命令 | 说明 | 权限 |
|------|------|------|
| `/jav` | 获取榜单（日榜/周榜取决于配置） | 所有人 |
| `/jav_daily` | 强制获取日榜 | 所有人 |
| `/jav_weekly` | 强制获取周榜 | 所有人 |
| `/jav_source <javbus/javdb>` | 切换数据源 | 管理员 |
| `/jav_test` | 测试当前数据源连通性 | 管理员 |

### 配置分区

1. **数据源设置** — 选择数据源、站点域名、Cookie
2. **推送设置** — 启用推送、榜单类型、推送时间、推送目标、数量
3. **内容设置** — 是否带图、显示链接、显示磁力、显示选项、消息模板
4. **运行参数** — 超时、间隔、重试、缓存时间
