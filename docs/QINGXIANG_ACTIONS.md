# 轻享AI：GitHub Actions 自动签到与企业微信通知

适用站点：`https://gogo.aiqingxiang.xyz/check-in`。

本分支基于 `TheFloodDragon/auto-checkin` 的提交
`68bdeb934715f45cb9528a243c99bcb73735c0e8` 改进，保留 MIT 许可证。
轻享专用入口为根目录 `qingxiang_checkin.py`，只需要 Python 3.11 或更新版本的标准库。
GitHub 托管的 Ubuntu runner 已有 Python，无需常驻服务器、浏览器、代理、模型 API Key 或付费打码服务。

## 配置与启用

1. 将本分支代码放进你自己的 GitHub 仓库，公开或私有均可。工作流文件必须在仓库默认分支上。
   请保留隐藏目录 `.github/workflows`；上传压缩包本身不会启用 Actions，需要先解压并上传代码。
2. 在仓库 **Settings → Secrets and variables → Actions → New repository secret** 添加：

   | Secret 名称 | 内容 |
   |---|---|
   | `QINGXIANG_EMAIL` | 轻享AI的登录邮箱 |
   | `QINGXIANG_PASSWORD` | 该账号的登录密码 |
   | `WECOM_WEBHOOK_URL` | 企业微信群机器人的完整 webhook URL |

3. 在企业微信支持群机器人的群中添加机器人，复制形如
   `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...` 的地址。
   这是群机器人 webhook，不是企业应用的 CorpID/Secret；机器人地址本身就是凭据。
4. 打开仓库 **Actions → 轻享AI签到与企业微信通知 → Run workflow**，手动执行一次。
   核对 Actions 摘要、群内通知和轻享网站的当日签到状态。
5. 后续默认每天北京时间 **09:17、15:17** 执行。两轮都会通知；第二轮发现已签到时不会再次提交。
   如果只希望每天一条通知，可把工作流 cron 改成 `17 1 * * *`。

GitHub 定时执行可能延迟；首次使用 fork 时需要在 Actions 页面启用工作流。
公开仓库长时间无活动可能被 GitHub 停用定时任务，请留意 Actions 状态。

## 执行与通知

每轮使用邮箱密码登录，访问 Token 只在内存里使用；不读取浏览器登录态、不把 Token 写入文件、缓存或构建产物。
脚本不需要 `ACCOUNTS` Secret，不需要 `sk-...` 模型调用密钥。

执行顺序：登录 → 查询当日状态 → 必要时提交一次签到 → 回读确认 → 企业微信通知。
提交超时、HTTP 错误或服务端拒绝后，仍尝试回读状态；本轮不重复提交签到。
只有登录后的状态接口明确返回 `checked_in_today=true` 才报告当日签到已确认。

企业微信通知包含北京时间、签到结果、有效数值格式的奖励/余额及 Actions 运行链接。
Actions 日志和摘要只记录时间、结果、运行链接和通知状态，不包含奖励或余额；通知失败时也不会将金额输出到日志。
不会发送邮箱、密码、访问/刷新 Token、Cookie、webhook 地址、原始响应或完整异常。
企业微信返回 `errcode=0` 才视为通知成功；签到或通知失败都会使工作流显示失败。
若通知失败，签到操作不会因此重试；可先在网站核对结果。

公开仓库的代码、提交历史、运行日志和摘要可被其他人查看，签到时间和成功/失败状态也会公开。
Secrets 的值不会因为仓库公开而直接对外展示，但读取 Secrets 的工作流仍有能力将其发出；
合并外部提交前应审查脚本和工作流，特别是网络请求、日志输出及 Secrets 的使用。
专用工作流仅接受定时或有写入权限用户的手动触发，没有 PR 触发器；fork 不会获得原仓库的 Secrets。
请仅在 Actions Secrets 中配置登录邮箱、密码和 webhook，不要把它们提交到源码或填写到普通 Variables 中。

账号要求验证码或二次验证时，脚本会报告需要处理，无法保证这些账号全自动运行。
GitHub runner 被站点拒绝访问时会失败并尽可能通知，不会自动切换到未知代理。
未提供真实账号和机器人地址前，验证范围为离线协议测试及本地网络安全测试，不能代替账号实测。
runner 无法启动、检出失败或任务被强制取消时，Python 通知步骤可能没有机会执行；这类故障需查看 GitHub Actions 自身通知。

## 安全改动

- 专用入口固定轻享域名和三个 API 路径，拒绝所有 HTTP 重定向，验证 HTTPS 证书，不读取隐式代理设置。
- 企业微信仅允许官方 `qyapi.weixin.qq.com` 的 HTTPS 群机器人地址；使用独立客户端，不带轻享的认证头和 Cookie。
- 通用 HTTP 客户端拒绝跨域、换端口及 HTTPS 降级跳转，也拒绝绑定账号向其他站点的绝对 URL 发请求。
- 通用接口正文日志默认关闭；凭据整体隐藏，邮箱也会脱敏。专用入口只输出预先定义的结果信息。
- 所有运行账号状态停止从 Actions Cache 恢复或上传；通用工作流结束时清理凭据文件与浏览器状态。
- 工作流设为 `contents: read`，checkout 不持久化 GitHub 凭据，第三方 Actions 固定到提交 SHA。
- 专用工作流不安装第三方 Python 包。通用工作流使用锁定依赖及固定 uv 版本；可选 mihomo 下载固定版本并校验 SHA-256。

### 从旧工作流迁移

如果之前运行过原版，请在 **Actions → Caches** 删除旧的 `*-checkin-results-*` 缓存。
新工作流不会恢复它们，但改代码不会自动删除 GitHub 已保存的旧缓存。
若旧缓存或日志曾暴露给不应访问的人，应在站点撤销旧登录态或刷新相关凭据。

通用多站点工作流默认跳过。只有显式把仓库 Variable `ENABLE_GENERIC_CHECKIN` 设为 `true` 才会运行，
仍使用原有 `ACCOUNTS` Secret；它不会调用本专用入口的企微通知。
由于不再跨轮保存登录态，**不能依赖通用工作流维持轮换的 refresh token 或 OAuth Cookie**：
应配置可每轮重新登录的凭据，或在受控的本机环境运行原框架。轻享专用工作流每轮密码登录，不受此限制。
本机运行通用框架时，`ACCOUNTS.json` 和 `.cache-checkin` 仍属于本机敏感文件，请限制访问权限。

## 离线验证

专用脚本的测试仅需标准库，不读取真实账号或发送真实企微通知：

```sh
python3 -m unittest discover -s tests -p test_qingxiang_standalone.py -v
```

原框架回归建议使用 Python 3.14，并按项目依赖运行 pytest。不要把真实 Secrets 注入测试进程。

## 资源

专用工作流只有一次代码检出和短时 Python 进程，没有常驻服务，不需要自行租服务器。
实际耗时取决于站点网络响应和 GitHub 调度；Actions 额度以你的 GitHub 套餐为准。
