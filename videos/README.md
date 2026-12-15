# 视频上传约定（规定死，照此放文件即可）

把视频放进本目录（`D:\other\socials\videos\`），网页「⑤ 视频上传」会自动列出来。

## 文件约定

| 文件 | 说明 |
|---|---|
| `名字.mp4` | 视频本体（也支持 .mov / .mkv / .webm / .avi） |
| `名字.json` | 配置文件（**同名不同后缀**），标题/正文/话题写这里 |
| `名字-cover.jpg` | 封面（可选，.jpg/.jpeg/.png/.webp）；找不到时再退 `名字.jpg` |

## 配置 JSON 格式

网页「⑤ 视频上传」可直接粘贴外部配置（支持 `douyin_*` 字段），点「解析并填充」写入同名 json：

```json
{
  "douyin_title": "10k star 的闲鱼 AI 客服：7×24 自动值守还会议价",
  "douyin_tags": ["AI客服", "闲鱼", "开源项目"],
  "douyin_desc": "正文描述…",
  "cover": "D:/other/socials/videos/demo.png"
}
```

也兼容精简字段：

```json
{
  "title": "视频标题（必填，建议 30 字内）",
  "desc": "正文描述（可选）",
  "tags": ["#话题一", "#话题二"],
  "schedule": "2026-09-03 19:30",
  "cover": ""
}
```

字段说明：
- `douyin_title` / `title`：**必填**。
- `douyin_desc` / `desc`：正文，视频用 `--desc` 传给平台。
- `douyin_tags` / `tags`：数组或逗号分隔字符串都认。
- `schedule`：定时发布时间 `YYYY-MM-DD HH:MM`，留空 = 立即发布。
- `cover`：留空 = 自动找同名封面图；填完整路径 = 用指定图。
- 只传一张封面时，会自动裁出 `名字-cover-portrait.jpg`（竖 3:4）与 `名字-cover-landscape.jpg`（横 4:3）；抖音双封面一起传，快手/小红书用竖版。

## 网页上的闭环

- 粘贴配置 →「解析并填充」→ 标题/话题/正文/封面自动写入卡片与同名 json。
- 改完也可点「保存配置」直接写回同名 json（不丢你在 json 里加的其他字段）。
- 点「运行」按当前所选平台走 `upload-video`，默认预览模式：填好一切停在发布前，由你手动点「发布」。
- 三平台 `upload-video` 统一支持 `--cdp-url` 与 `--no-publish`。
