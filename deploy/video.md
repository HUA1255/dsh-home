# 视频链接转写

`video.transcribe@1` 接受一条 B 站、YouTube 或知乎视频链接，只依赖 BeeBox，不需要 Brew。X 和小红书的视频仍由[链接整理](mixed.md)处理。

## 授权

1. 按[连接管理](catalog.md)核准 BeeBox 的 `speech.transcribe`。节点的 `accepts` 须含 `media.link`，`platforms` 须含上述站点中的至少一个。
2. 按[操作授权](minutes.md#服务端接入与授权)核对 `video.transcribe` 的站点和目的地，为应用和目标单独授权。它不继承录音转写或链接整理的授权。
3. 节点清单的 `link_readiness` 只影响当前能否提交，不改变 `offer_digest` 和 `offer_revision`，就绪状态波动不需要重新授权。

## 设备调用

从 `GET /v1/capabilities` 读取 `input.platforms`。`input.unavailable` 列出暂时不能用的站点，例如 `[{"platform":"youtube","reason":"site_unready"}]`。原因 `subtitles_only` 表示只能取平台字幕，须把 `prefer_subtitles` 设为 `true` 才能提交。

```json
{
  "operation":"video.transcribe", "major":1, "offer_revision":"<本操作修订>", "delivery_target":"work",
  "input":{"kind":"link.url","url":"https://www.bilibili.com/video/BV1xx411c7mD"},
  "options":{"prefer_subtitles":false}
}
```

- 试算、确认、提交和查询的顺序与[研究短文](essay.md)相同，不上传文件。链接不受支持时返回 400 `UNSUPPORTED_LINK`，站点暂不可用时返回 409 `PLATFORM_UNAVAILABLE`。不接受带端口、用户信息、分享文案或嵌套网址的输入，由客户端先取出链接。
- `prefer_subtitles` 默认为 `false`，由节点本地识别。设为 `true` 时先用平台字幕，没有再本地识别。
- 步骤固定为 `transcription`。`failed` 的原因包括 `link_rejected`、`video_unavailable`、`login_required`、`subtitles_unavailable`、`site_failed`、`download_failed`、`node_tool_missing`、`no_audio`、`file_too_large`、`no_speech` 和 `transcription_failed`。只有 `retryable=true` 时可重试，重试沿用原任务号。
- 取消、受理未知和授权失效的处理与短文相同。临时故障见[自动续查](delivery.md#自动续查和重新核对)。

## 成果

必需文件为 `source.json` 和 `transcript.md`，字幕 `subtitles.srt` 缺失时列入 `missing`。`source.json` 与清单 `source` 一致，含 `kind=link.url`、`content_kind=video`、原提交 `url`、`platform`、`title`、`author`、`duration_ms`、`text_source`、`part`、`part_title` 和 `verified=true`。`text_source` 为 `asr`、`platform_manual` 或 `platform_auto`。时长、分集可空，标题和作者最多 500 字。网关核对节点回传的链接和平台与提交一致，不一致时进入 `waiting/node_unverified`，不交付。

## 验证和回退

运行 `uv run --frozen --offline pytest -q tests/test_video.py`。部署后用获准的长链和短链按上述顺序验收。回退前撤销本操作授权并核对在途运行。新增表 `home_jobs` 须保留，旧版不会续查其中的任务。
