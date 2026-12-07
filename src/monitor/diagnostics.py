"""Read-only Chinese root-cause diagnostics engine separating confirmed issues from suspected clues."""

from __future__ import annotations

import datetime
from typing import Any, Optional

from .config import MonitorConfig
from .privacy import mask_ip, redact_proxy_url, redact_text

CLOCK_SKEW_THRESHOLD_SEC = 120.0
BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8))


def evaluate_diagnostics(
    config: MonitorConfig,
    proxy_audit: dict[str, Any],
    probe_snapshot: Optional[dict[str, Any]],
    mihomo_data: dict[str, Any],
    apps: list[dict[str, Any]],
) -> dict[str, Any]:
    """Produce a read-only diagnosis explicitly splitting confirmed_issues vs suspected_clues."""
    mode = config.network_mode
    confirmed: list[dict[str, Any]] = []
    clues: list[dict[str, Any]] = []

    conflicts = proxy_audit.get("conflicts") or []
    msix_proxies = proxy_audit.get("msix_proxies") or {}
    active_ports = proxy_audit.get("active_proxy_ports") or []
    has_tun = bool(proxy_audit.get("has_active_tun"))
    primary_port = proxy_audit.get("primary_proxy_port")

    channels = (probe_snapshot or {}).get("channels") or {}
    primary_ch_id = (probe_snapshot or {}).get("primary_channel")
    primary_ch = channels.get(primary_ch_id) if primary_ch_id else None
    offline_mode = bool((probe_snapshot or {}).get("offline_history_mode"))
    clock_skew_sec = (probe_snapshot or {}).get("clock_skew_sec")

    # ------------------------------------------------------------------
    # 1. CONFIRMED ISSUES (directly verified facts)
    # ------------------------------------------------------------------
    if offline_mode:
        confirmed.append(
            {
                "code": "OFFLINE_ALL_CHANNELS",
                "severity": "critical",
                "title": "当前所有探测通道均无法联网（已进入离线历史模式）",
                "detail": "直连与本地代理端口均无法连通外部探活地址。历史 Token 数据、图表和 30 天记录仍可离线正常查看与导出。",
                "manual_steps": [
                    "先确认本机 Wi-Fi / 有线网络是否正常（例如浏览器能否打开国内网站）。",
                    "如依赖代理上网，请确认代理客户端已启动且所选节点未过期/断流。",
                    "恢复联网后点击右上角「立即探测」刷新状态。",
                ],
            }
        )

    for c in conflicts:
        cid = c.get("id", "")
        if cid.startswith("MSIX_PROXY_DRIFT:"):
            cur_p = c.get("current_port")
            sug_p = c.get("suggested_port") or primary_port or 7890
            pkg = (msix_proxies.get("chatgpt_codex") or {}).get("package") or "OpenAI.Codex_2p2nqsd0c76g0"
            confirmed.append(
                {
                    "code": "MSIX_PROXY_DRIFT",
                    "severity": "critical",
                    "title": f"Codex MSIX 虚拟注册表代理端口不一致（当前为 127.0.0.1:{cur_p}）",
                    "detail": c.get("detail", ""),
                    "manual_steps": [
                        f"已实测核实：Windows 给商店版 Codex 单独保存了一份虚拟注册表代理 127.0.0.1:{cur_p}，会覆盖你外部改好的系统代理。",
                        "首版保持只读，不会自动改动外部注册表；如需手动修正，请先彻底退出 Codex，再在 PowerShell 中执行：",
                        f'Invoke-CommandInDesktopPackage -PackageFamilyName "{pkg}" -AppId "App" -PreventBreakaway -Command "cmd.exe" -Args \'/c reg add "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings" /v ProxyServer /t REG_SZ /d "127.0.0.1:{sug_p}" /f & reg add "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings" /v ProxyEnable /t REG_DWORD /d 1 /f\'',
                        "执行完成后重新启动 Codex，再点击本页「立即探测」确认是否恢复一致。",
                    ],
                }
            )
        elif cid == "DEAD_SYS_PROXY":
            confirmed.append(
                {
                    "code": "DEAD_SYS_PROXY",
                    "severity": "critical",
                    "title": c.get("title", "Windows 系统代理指向未监听端口"),
                    "detail": c.get("detail", ""),
                    "manual_steps": [
                        "打开 Windows「设置 → 网络和 Internet → 代理」，确认手动代理端口是否与代理客户端一致，或临时关闭系统代理。",
                        "如果已退出代理软件但系统代理未自动关闭，重新打开并正常退出一次代理软件通常会清理该设置。",
                    ],
                }
            )
        elif cid.startswith("DEAD_ENV_PROXY:") or cid.startswith("STALE_PROC_ENV:"):
            confirmed.append(
                {
                    "code": "DEAD_ENV_PROXY",
                    "severity": "warning",
                    "title": c.get("title", "代理环境变量指向未监听端口"),
                    "detail": c.get("detail", ""),
                    "manual_steps": [
                        "检查 Windows「编辑系统环境变量」中的 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY 是否残留旧端口。",
                        "修改环境变量后需彻底退出并重启对应的 AI 客户端或终端窗口才能生效。",
                    ],
                }
            )
        elif cid == "MULTI_PROXY_CONFLICT":
            # Multiple proxies running is a potential interference clue unless a port is confirmed dead
            clues.append(
                {
                    "code": "MULTI_PROXY_CLUE",
                    "severity": "warning",
                    "title": c.get("title", "检测到多个代理内核同时运行"),
                    "detail": c.get("detail", ""),
                    "manual_steps": [
                        "如果你只需要其中一个代理，建议彻底退出另一个代理客户端，避免 TUN 虚拟网卡或系统代理互相覆盖。",
                    ],
                }
            )

    if clock_skew_sec is not None and abs(float(clock_skew_sec)) >= CLOCK_SKEW_THRESHOLD_SEC:
        mins = round(abs(float(clock_skew_sec)) / 60.0, 1)
        confirmed.append(
            {
                "code": "CLOCK_SKEW",
                "severity": "critical",
                "title": f"Windows 系统时间偏差过大（与标准时间相差约 {mins} 分钟）",
                "detail": "HTTPS/TLS 证书有效期校验与 OAuth 登录令牌强依赖准确时钟，偏差超过 2 分钟常导致登录换 Token 或 API 握手失败。",
                "manual_steps": [
                    "打开 Windows「设置 → 时间和语言 → 日期和时间」，开启「自动设置时间」并点击「立即同步」。",
                    "同步后重启 AI 工具再次尝试登录或请求。",
                ],
            }
        )

    if mode == "overseas_proxy" and primary_ch and not offline_mode:
        eip = primary_ch.get("exit_ip") or {}
        if eip.get("ok") and eip.get("is_risky"):
            confirmed.append(
                {
                    "code": "RISKY_EXIT_REGION",
                    "severity": "critical",
                    "title": f"当前公网出口位于受限地区（{eip.get('country')}）",
                    "detail": f"实测通道「{primary_ch['label']}」的 IPv4 出口归属 {eip.get('country')}（{eip.get('city') or ''} {eip.get('isp') or ''}），命中你的风控地区清单，极易导致 ChatGPT / Codex / Antigravity 拒绝服务或账号受限。",
                    "manual_steps": [
                        "在你的代理软件中将 OpenAI / Google 相关分流组切换到支持地区节点（如日本、美国、新加坡等）。",
                        "切换后点击本页「立即探测」确认出口地区已变更。",
                    ],
                }
            )

    # Endpoint probe failures & SSL/TLS / direct-block clues
    failed_eps_primary: list[dict[str, Any]] = []
    ssl_errors: list[dict[str, Any]] = []
    dns_errors: list[dict[str, Any]] = []
    timeout_errors: list[dict[str, Any]] = []

    if primary_ch and not offline_mode:
        for ep in primary_ch.get("endpoints") or []:
            if not ep.get("ok"):
                failed_eps_primary.append(ep)
                ek = ep.get("error_kind") or ""
                if ek == "ssl_tls":
                    ssl_errors.append(ep)
                elif ek == "dns":
                    dns_errors.append(ep)
                elif ek == "timeout":
                    timeout_errors.append(ep)

    if failed_eps_primary:
        names = "、".join(e.get("target_name") or e.get("target_id") for e in failed_eps_primary)
        first_err = redact_text(failed_eps_primary[0].get("error") or "请求失败")
        confirmed.append(
            {
                "code": "RELAY_ENDPOINT_DOWN" if mode == "domestic_relay" else "ENDPOINT_UNREACHABLE",
                "severity": "critical",
                "title": (
                    f"国内中转 / 自定义端点不可达（{len(failed_eps_primary)} 项）"
                    if mode == "domestic_relay"
                    else f"关键 AI 端点探活失败（{len(failed_eps_primary)} 项）"
                ),
                "detail": f"实测通道「{primary_ch['label']}」访问失败：{names}（首个错误：{first_err}）。",
                "manual_steps": (
                    [
                        "检查中转站服务是否正在维护或更换了域名，核对「设置」页里的自定义中转地址是否正确。",
                        "若在公司内网，请确认内网防火墙未拦截该中转域名。",
                    ]
                    if mode == "domestic_relay"
                    else [
                        "先在下方「多通道连通性」对比「直连 / TUN」和「代理端口」哪一条通：若代理通而工具不通，说明工具没走代理。",
                        "若两条通道都失败，优先在代理软件更换可用节点后点击「立即探测」。",
                    ]
                ),
            }
        )

    # ------------------------------------------------------------------
    # 2. SUSPECTED CLUES (inferred hypotheses requiring manual check)
    # ------------------------------------------------------------------
    if ssl_errors:
        clues.append(
            {
                "code": "TLS_CERT_OR_MITM_CLUE",
                "severity": "warning",
                "title": "探活出现 SSL/TLS 握手失败（疑似抓包工具、企业解密代理或节点异常）",
                "detail": f"共 {len(ssl_errors)} 个端点报 TLS/证书类错误。常见诱因包括 Fiddler/Charles/Reqable 等 HTTPS 抓包工具、公司内网 SSL 解密网关，或代理节点被干扰。",
                "manual_steps": [
                    "排查是否开启了 Fiddler、Charles、Burp 或代理软件的 MitM/HTTPS 解密功能，建议先关闭重试。",
                    "如处于公司内网，确认是否需要配置企业根证书或改用合规中转网关。",
                ],
            }
        )

    if dns_errors:
        clues.append(
            {
                "code": "DNS_RESOLVE_CLUE",
                "severity": "warning",
                "title": "部分域名解析失败（疑似 DNS 配置或 Fake-IP 异常）",
                "detail": f"共 {len(dns_errors)} 个端点遇到 DNS 解析异常。",
                "manual_steps": [
                    "检查代理软件的 DNS / Fake-IP 设置是否正常，或在终端运行 `nslookup auth.openai.com` 确认解析结果。",
                ],
            }
        )

    if mode == "overseas_proxy" and not active_ports and not has_tun and (offline_mode or failed_eps_primary or timeout_errors):
        clues.append(
            {
                "code": "DIRECT_OVERSEAS_BLOCKED_CLUE",
                "severity": "warning",
                "title": "未检测到活跃代理或 TUN 网卡（若使用国内中转站可切换模式）",
                "detail": "当前处于「海外代理模式」，但本机未检测到常见的本地代理端口或 TUN 虚拟网卡，大陆直连海外官方 API 通常会超时或被重置。",
                "manual_steps": [
                    "如果你平时使用国内中转站/国产兼容 API，请在「设置」页将网络模式切换为「国内直连 / 中转模式」并填写中转地址。",
                    "如果你访问海外官方账号，请先启动你的代理工具并确认端口或 TUN 模式已开启。",
                ],
            }
        )

    if mihomo_data and not mihomo_data.get("connected") and mode == "overseas_proxy":
        if any(d.get("name") == "FlClash" for d in []) or (mihomo_data.get("status") == "not_configured" and active_ports):
            clues.append(
                {
                    "code": "MIHOMO_NOT_ENABLED_CLUE",
                    "severity": "info",
                    "title": "未连接代理软件外部控制接口（仅影响域名与节点名展示）",
                    "detail": mihomo_data.get("hint") or "当前使用纯系统级 TCP + 出口 IP 监控；不影响排障与 Token 统计。",
                    "manual_steps": [
                        "如希望看到每条连接命中的真实域名和代理节点名，可在 FlClash 设置开启 External Controller 后在「设置」页填写地址。",
                    ],
                }
            )

    if apps and not any(a.get("running") for a in apps):
        clues.append(
            {
                "code": "NO_AI_APP_RUNNING_CLUE",
                "severity": "info",
                "title": "当前未检测到监控列表中的 AI 应用在运行",
                "detail": "启动 Codex、Antigravity 或你自定义添加的 AI 客户端后，页面会自动实时显示其进程端口和外网连接。",
                "manual_steps": [],
            }
        )

    # ------------------------------------------------------------------
    # 3. Top-level Chinese one-sentence headline
    # ------------------------------------------------------------------
    if any(x["severity"] == "critical" for x in confirmed):
        sev = "critical"
        headline = f"发现 {len(confirmed)} 项已确认故障：{confirmed[0]['title']}"
    elif confirmed:
        sev = "warning"
        headline = f"发现 {len(confirmed)} 项需关注问题：{confirmed[0]['title']}"
    elif any(x["severity"] == "warning" for x in clues):
        sev = "warning"
        headline = f"未发现确定性断连，但有 {len(clues)} 条待排查线索：{clues[0]['title']}"
    elif probe_snapshot is None:
        sev = "healthy"
        headline = "正在完成首轮网络探活与代理审计，请稍候数秒…"
    else:
        sev = "healthy"
        if mode == "domestic_relay":
            headline = "国内直连 / 中转模式正常，已配置的自定义端点均可正常连通。"
        else:
            eip = (primary_ch or {}).get("exit_ip") or {}
            loc = eip.get("country") or "正常"
            ch_lbl = (primary_ch or {}).get("label") or "当前通道"
            headline = f"网络与代理状态健康：{ch_lbl} 出口归属 {loc}，全部关键 AI 端点均可正常连通。"

    return {
        "severity": sev,
        "network_mode": mode,
        "offline_history_mode": offline_mode,
        "clock_skew_sec": clock_skew_sec,
        "headline": headline,
        "confirmed_issues": confirmed,
        "suspected_clues": clues,
    }


def build_redacted_diagnostic_report(
    snapshot: dict[str, Any],
    config: MonitorConfig,
    recent_log_lines: Optional[list[str]] = None,
) -> str:
    """Build a safe-to-share Markdown diagnostic report with all sensitive details stripped/masked."""
    now_bj = datetime.datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S (UTC+8)")
    diag = snapshot.get("diagnostics") or {}
    audit = snapshot.get("proxy_audit") or {}
    probes = snapshot.get("probes") or {}
    apps = snapshot.get("apps") or []
    daemons = [d for d in (snapshot.get("proxy_daemons") or []) if d.get("running")]

    lines: list[str] = [
        "# AI Net & Token Monitor 脱敏排障报告",
        "",
        f"- 生成时间：{now_bj}",
        f"- 网络模式：{'国内直连 / 中转模式' if config.network_mode == 'domestic_relay' else '海外代理模式'}",
        f"- 总体结论：{redact_text(diag.get('headline') or '未知')}",
        f"- 脱敏说明：本报告已自动抹除本地 Windows 用户名、公网 IP 后两段、代理账号密码、API Key、登录令牌与会话标题。",
        "",
        "## 一、已确认故障（实测核实）",
    ]
    confirmed = diag.get("confirmed_issues") or []
    if confirmed:
        for i, item in enumerate(confirmed, 1):
            lines.append(f"{i}. **[{item.get('severity', '').upper()}] {redact_text(item.get('title', ''))}**")
            lines.append(f"   - 事实：{redact_text(item.get('detail', ''))}")
    else:
        lines.append("- 无已确认故障。")

    lines.append("")
    lines.append("## 二、待排查线索（基于现象推断，需人工核实）")
    clues = diag.get("suspected_clues") or []
    if clues:
        for i, item in enumerate(clues, 1):
            lines.append(f"{i}. **[{item.get('severity', '').upper()}] {redact_text(item.get('title', ''))}**")
            lines.append(f"   - 说明：{redact_text(item.get('detail', ''))}")
    else:
        lines.append("- 无待排查线索。")

    lines.append("")
    lines.append("## 三、本机代理层状态（已脱敏）")
    wininet = audit.get("wininet") or {}
    lines.append(f"- Windows 系统代理：{'已开启' if wininet.get('enabled') else '关闭'}（{redact_proxy_url(wininet.get('server') or '未设置')}）")
    msix_codex = (audit.get("msix_proxies") or {}).get("chatgpt_codex") or {}
    if msix_codex.get("installed"):
        lines.append(f"- Codex MSIX 虚拟注册表：{'已开启' if msix_codex.get('enabled') else '关闭'}（{redact_proxy_url(msix_codex.get('server') or '空')}）")
    else:
        lines.append("- Codex MSIX 虚拟注册表：未安装或未检测到")
    lines.append(f"- 活跃代理内核：{', '.join(d['name'] + ':' + ','.join(map(str, d.get('proxy_ports') or [])) for d in daemons) or '无'}")
    lines.append(f"- TUN 虚拟网卡：{'已开启' if audit.get('has_active_tun') else '未检测到'}")
    envs = audit.get("env_vars") or {}
    env_summary = []
    for scope in ("user", "machine"):
        for k, v in (envs.get(scope) or {}).items():
            env_summary.append(f"{scope}.{k}={redact_proxy_url(v)}")
    lines.append(f"- 全局代理环境变量：{'; '.join(env_summary) or '未设置'}")
    if diag.get("clock_skew_sec") is not None:
        lines.append(f"- 系统时钟偏差：约 {round(float(diag['clock_skew_sec']), 1)} 秒")

    lines.append("")
    lines.append("## 四、多通道探活结果（IP 已打码）")
    for ch in (probes.get("channels") or {}).values():
        eip = ch.get("exit_ip") or {}
        if eip.get("ok"):
            ip_str = f"{mask_ip(eip.get('ip', ''))} ({eip.get('country') or '?'} / {eip.get('isp') or eip.get('provider') or '-'})"
        else:
            ip_str = f"失败（{redact_text(eip.get('error') or '未知')}）"
        lines.append(f"- **{ch.get('label')}** | 出口：{ip_str}")
        for ep in ch.get("endpoints") or []:
            st = f"HTTP {ep.get('status_code')} ({ep.get('latency_ms')}ms)" if ep.get("ok") else f"FAIL ({redact_text(ep.get('error') or '')}, {ep.get('latency_ms')}ms)"
            lines.append(f"  - {ep.get('target_name')}: {st}")

    lines.append("")
    lines.append("## 五、目标应用运行概况")
    for a in apps:
        lines.append(
            f"- {a.get('name')} ({a.get('support_level', 'network_only')}): "
            f"{'运行中' if a.get('running') else '未运行'} | 进程数 {a.get('process_count', 0)} | "
            f"外部连接 {a.get('external_conn_count', 0)} | 监听端口 {len(a.get('listening_ports') or [])}"
        )

    if recent_log_lines:
        lines.append("")
        lines.append("## 六、最近运行日志（最后 30 行，已脱敏）")
        lines.append("```text")
        for ln in recent_log_lines[-30:]:
            lines.append(redact_text(ln.rstrip()))
        lines.append("```")

    return "\n".join(lines) + "\n"
