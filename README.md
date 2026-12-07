# AI Net & Token Monitor v1.0.0

面向中国大陆开发者的 Windows 本地常驻监控与只读排障工具（系统托盘 + 零 CDN 离线简体中文 Web 仪表盘）。  
帮助你快速判断 **ChatGPT / Codex**、**反重力 (Antigravity)** 等 AI 编程工具连不上的根因，并离线核算 Token 用量与美元/人民币参考费用。

## V1.0 核心能力

- **严格只读的中文根因诊断**：区分**已确认故障（实测核实）**与**待排查线索（需人工核实）**，支持 Windows 系统代理、**OpenAI.Codex MSIX 虚拟注册表漂移检测（只读差异 + 手动 PowerShell 指引）**、多代理内核冲突、系统时间偏差（≥120s）、SSL/TLS 抓包或解密线索、DNS 异常与全通道断网检测。首版**绝不自动改写你的系统代理、MSIX 注册表或代理软件配置**。
- **双网络模式**：
  - **海外代理模式（默认）**：检测直连/TUN 与本地代理端口的 IPv4 出口地区/风控告警及海外官方 AI 端点连通性。
  - **国内直连 / 中转模式**：只读识别 `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL`（绝不读取 API Key）并支持自定义中转端点，不对大陆出口 IP 或海外官网超时误报。
- **离线 Token 与双币参考费用（北京时间 UTC+8）**：
  - 增量读取 `~/.codex/sessions`、`~/.gemini/antigravity/brain/*/transcript.jsonl` 及可选 `~/.tokentracker/tracker/queue.jsonl`（严格去重）。
  - 内置离线参考价格表 `pricing.builtin.json`（覆盖主流 OpenAI / Gemini / Claude / DeepSeek / Qwen / GLM / Kimi 模型），无需 TokenTracker 或联网即可核算 **USD + CNY** 参考估算费用（可离线调整汇率，默认 `7.25`）。
  - 断网自动进入**离线历史模式**，30 天 SQLite 历史图表与 3 类 Excel 友好（UTF-8 BOM、防公式注入）CSV 报表均可正常查看与导出。
- **隐私与脱敏**：100% 本地运行、零遥测；`mihomo.secret` 使用 Windows DPAPI 加密落盘且接口永不回显明文；运行日志自动脱敏凭据与路径；支持**截图隐私模式**与一键导出**脱敏排障报告**。

仪表盘首页会自动刷新反重力的共享模型额度。它使用本机通过 Windows 标准路径安装且已登录的官方 Antigravity CLI，每 5 分钟读取一次，按模型组显示短期与每周额度和北京时间重置时间。读取暂时失败时保留最后一次成功记录。

海外代理模式下，首页也会单独监控 Gemini 网页版。站点探测显示直连 / TUN 和各本地代理通道的 HTTP 结果、延迟及上次探测时间。

## 工具支持范围（已核实 vs 仅网络监控）

| 工具 | 网络/端口监控 | 本地 Token 解析 | 当前状态 |
|---|---|---|---|
| **ChatGPT / Codex (MSIX 桌面版)** | 支持（含 MSIX 只读差异检测） | 支持（`~/.codex/sessions`） | V1.0 已验证完整支持 |
| **反重力 (Antigravity)** | 支持 | 支持（`~/.gemini/antigravity/brain`） | V1.0 已验证完整支持 |
| **TokenTracker 历史来源** | — | 可选合并（避免与 Codex 重复计数） | V1.0 已验证 |
| **自定义应用（如 Cursor 等）** | 支持（按进程名添加） | 暂不包含（V1.1 实机核验后扩展） | V1.0 仅网络监控 |

## 免安装便携版使用与升级（推荐）

1. 下载并解压 `AI-Net-Token-Monitor-v1.0.0-win64.zip`（支持中文及空格路径，校验 `SHA256SUMS.txt`）。
2. 双击目录内的 **`AI-Monitor.exe`**，程序会无黑框常驻系统托盘并自动在浏览器打开 `http://127.0.0.1:17890`。
3. **无损覆盖升级**：打包版默认将配置、30 天数据库与日志存放在 `%LOCALAPPDATA%\AINetTokenMonitor\`；未来升级只需关闭托盘后用新版覆盖程序目录，历史数据与阈值不会丢失。
4. **便携 U 盘模式**：如需把数据放在程序目录内，只需在 `AI-Monitor.exe` 同级创建一个空文件 `portable.flag`，数据将保存在同级 `data\` 目录。
5. **开机自启**：默认关闭；在「设置与模式」或托盘菜单手动开启后，仅在当前用户 Startup 目录创建指向 `AI-Monitor.exe --background` 的快捷方式（静默进托盘，不依赖 `.vbs`）。

## 源码运行与国内镜像安装

### Windows

```powershell
# 使用清华/阿里云国内 PyPI 镜像创建 .venv 并安装依赖
.\install_cn.ps1

# 无黑框托盘启动
Start-Process ".\.venv\Scripts\pythonw.exe" -ArgumentList ".\launch.pyw"

# 或命令行调试启动
.\.venv\Scripts\python.exe .\launch.pyw --headless --open-browser
```

### macOS

```bash
# 一键创建 .venv、安装依赖并启动（自动打开 http://127.0.0.1:17890）
chmod +x start_mac.sh
./start_mac.sh

# 如需无托盘纯后台 Web 模式
./start_mac.sh --headless --open-browser
```

> macOS 版已适配 `scutil --proxy` 系统代理审计、IPv4 `utun` TUN 识别、非 `sudo` 进程连接采集、`~/Library/Application Support` 代理配置发现、macOS Antigravity/Codex CLI 实时额度与消耗速率（`%/分`）、换号自动检测、项目追踪与简历导出，以及 `LaunchAgents` 开机自启。

## 本地打包与自动化测试

```powershell
# 运行全部自动化测试
$env:PYTHONDONTWRITEBYTECODE = "1"
.\.venv\Scripts\python.exe -m pytest -v -p no:cacheprovider

# 生成 Windows 便携版 EXE + ZIP + SHA256SUMS.txt
.\build_windows.ps1
```
