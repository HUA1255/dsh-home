# 独立摘要

`text.summarize@1` 为已有的文字稿、正文和图片文字生成摘要，只依赖 Brew。它与转写、图文和链接整理互相独立：摘要失败不影响已交付的内容，换类型或重做时也不会重新转写。[会议纪要](minutes.md)保持原有流程。

## 授权

核准 Brew 的 `text.summarize`，按[操作授权](minutes.md#服务端接入与授权)核对材料和 `OpenCode Go / <型号>` 后单独授权。型号变化时须重新核准。

## 设备调用

1. 把材料写成一个 UTF-8 JSON 文件，最多 8 MiB。`materials` 为 1 至 8 项，`kind` 取 `transcript`、`text` 或 `ocr`。`background` 可省略，标题和作者各最多 500 字。

   ```json
   {"materials":[{"kind":"transcript","content":"…"}],"background":{"title":"…","author":"…"}}
   ```

2. 向 `POST /v1/plans` 提交文件的字节数和 SHA-256。`type` 可取 `会议`、`口述灵感`、`课程讲座`、`视频`、`图文`，为 `null` 或省略时由节点判断。

   ```json
   {
     "operation":"text.summarize", "major":1, "offer_revision":"<本操作修订>", "delivery_target":"work",
     "input":{"kind":"material.bundle","bytes":123,"sha256":"<文件摘要>"}, "options":{"type":null}
   }
   ```

3. 确认后按[原样收件](inbox.md)上传文件，再用返回的 `file_id` 提交运行。材料格式不符时，上传返回 422 `INVALID_MATERIAL`。
4. 步骤固定为 `summary`。`failed` 且 `retryable=true` 时可重试原任务。节点拒绝型号时进入 `waiting/approval_required`。

成果只有 `summary.md`。清单 `source` 为 `{"kind":"material.bundle","file_id":"…","type":"视频"}`，`type` 是节点实际使用的类型。客户端按 `file_id` 或 `run_id` 关联原素材。材料文件不归档到 NAS，按收件目录的策略保留。

## 验证和回退

运行 `uv run --frozen --offline pytest -q tests/test_summary.py`。回退要求与[视频转写](video.md#验证和回退)相同。
