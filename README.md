# Garmin Personal API 每日健康日报（Google Drive 无邮箱版）

每天北京时间 **08:00** 由 GitHub Actions 自动拉取 Garmin Connect Personal API 数据，渲染高清个人健康日报长图（PNG），并通过 **rclone** 自动上传至你的 **Google Drive** 指定文件夹（同时保留每日归档 `garmin_report_YYYY-MM-DD.png`、`garmin_report_YYYY-MM-DD.json` 及固定入口 `latest.png`）。

---

## 快速配置（2 个 Secret 即可全自动运行）

打开本仓库 `Settings → Secrets and variables → Actions → New repository secret`，添加以下两项：

### 1. `GARMIN_PERSONAL_API_KEY`
1. 登录 Garmin Connect 网页版（国际区：`https://connect.garmin.com/app/settings/personalApiToken`）
2. 点击 **Create Key**（有效期可选最长 1 年），复制生成的 Key（仅展示一次）
3. 填入 GitHub Secret：`GARMIN_PERSONAL_API_KEY`

### 2. `RCLONE_CONF`（Google Drive 无邮箱自动上传）
1. 在本机安装 [rclone](https://rclone.org/downloads/)，终端执行：
   ```bash
   rclone config
   ```
2. 按提示依次选择：
   - `n`（新建 remote）→ 名称填 **`gdrive`**
   - Storage 类型输入 **`drive`**（Google Drive）
   - `client_id` / `client_secret` 直接回车留空
   - `scope` 选 **`1`**（Full access）
   - `Edit advanced config?` 选 `n`
   - `Use web browser to automatically authenticate?` 选 **`y`**，在弹出的浏览器里登录你的 Google 账号授权
   - 其余一路回车确认完成
3. 查看生成的配置文件内容并完整复制：
   - Windows PowerShell：`Get-Content (rclone config file | Select-Object -Last 1)`
   - macOS / Linux：`cat "$(rclone config file | tail -n 1)"`
4. 将完整内容粘贴到 GitHub Secret：`RCLONE_CONF`

---

## 可选自定义变量（`Settings → Variables → Actions`）

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `PROFILE_TAG` | `健身 · 网球 · 日常健康` | 日报右上角个人标签 |
| `GDRIVE_FOLDER` | `GarminDailyReport` | Google Drive 目标文件夹名 |
| `GARMIN_BASE_URL` | `https://personal.connectapi.garmin.com` | 国际区默认，中国区可改为 `https://personal.connectapi.garmin.cn` |

---

## 手动测试

打开仓库 **Actions → Garmin Daily Health Report → Run workflow**：
- 勾选 **`demo_mode`** 可以在不填 Garmin Key 的情况下先测试出图与 Google Drive 上传；
- 取消勾选即拉取你的真实佳明数据并生成当日报告。
