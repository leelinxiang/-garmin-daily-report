# Garmin Personal API 每日健康日报（国际区）

每天自动调用 Garmin Connect Personal API（`https://personal.connectapi.garmin.com`），生成高清健康日报 PNG，并通过邮件（标题含 `[GarminDaily]`）发给你，方便 Gemini 每天早上 8:00 自动读取并在对话里推送解读卡片。

## 3 步部署

1. **在 GitHub 新建私有仓库**（推荐命名为 `garmin-daily-report`），把本目录所有文件上传进去。
2. **添加 GitHub Secrets**（`Settings → Secrets and variables → Actions → New repository secret`）：
   - `GARMIN_PERSONAL_API_KEY`：你在 Garmin Connect 国际版网页端生成的 Personal API Key（**不要发给任何人或写进代码**）
   - `GMAIL_USER`：你的 Gmail 邮箱地址
   - `GMAIL_APP_PASSWORD`：你的 Gmail 应用专用密码（16位，需开启两步验证）
   - `MAIL_TO`：接收邮箱（通常填你自己的 Gmail）
3. **手动测试一次**：打开仓库 `Actions → Garmin Daily Health Report → Run workflow`。成功后你会收到带 PNG 和 JSON 附件的 `[GarminDaily]` 邮件，之后每天定时自动跑。
