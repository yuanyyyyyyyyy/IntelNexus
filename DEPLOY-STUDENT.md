# IntelNexus 学生免费上线指南（Azure for Students 路线）

> 与 [DEPLOY.md](DEPLOY.md) 的关系：本指南是它的「学生免卡补丁」——宿主机从
> 「买的云主机」换成 Azure for Students 免费额度 VM，其余步骤（htpasswd、
> certbot、compose）与 DEPLOY.md 完全一致，仅做差异说明，不重复全文。

## 路线总览

| 角色 | 平台 | 用途 | 成本 |
|------|------|------|------|
| **主站** | Azure for Students VM | 24/7 定时简报推送 + 数据持久化，国内可达 | 免卡，$100/年额度 |
| 门面（可选） | Streamlit Community Cloud | 简历/README 上的公开作品集链接 | 免费 |
| 兜底 | 家里电脑 + Cloudflare Tunnel | VM 翻车时临时切换 | 免费 |

**为什么选 Azure for Students 而不是 Oracle 免费套餐**：Oracle 注册要求
信用卡（借记卡基本过不了验证）且对新用户风控严格；Azure for Students
只需**学校邮箱/学生身份验证**，不发 $300 试用那种一次性额度，而是
**每年 $100、毕业前每年自动续**，且额度用尽服务即停、**不会产生扣费**。

---

## 1. 申请 GitHub Student Developer Pack

1. 打开 https://education.github.com/pack ，用 GitHub 账号登录；
2. 填写学校信息，用 **学校邮箱**（edu.cn 或学校域名邮箱）验证学生身份，
   没有学校邮箱可上传学生证/在读证明照片；
3. 审核一般 1-7 天（高峰期更久），通过后 Pack 页面会出现全部权益。

在 Pack 里点 **Microsoft Azure** → 激活 Azure for Students（会跳到
Azure 学生订阅注册页，**全程不要求信用卡**）。

## 2. 激活 Azure for Students 与花费护栏

1. https://azure.microsoft.com/free/students → 「免费开始使用」→ 用学校邮箱注册；
2. 进入 https://portal.azure.com ，确认订阅列表出现 **Azure for Students**；
3. **花费护栏**（建议立即做，防止配置失误烧额度）：
   - Cost Management + Billing → **预算 (Budgets)** → 新建预算 $50/月，
     阈值 80%/100% 邮件告警；
   - 订阅默认**额度用尽即停**（不扣费不追缴），但提前告警能避免网站突然下线。

## 3. 创建 VM

| 配置项 | 推荐值 | 说明 |
|--------|--------|------|
| 区域 | **Japan East**（日本东部） | 国内访问延迟低、可达性好；热门区缺货就换 Korea Central / Southeast Asia |
| 镜像 | Ubuntu Server 22.04 LTS - Gen2 | 与 DEPLOY.md 一致 |
| 规格 | **B1ms**（2 vCPU / 4 GiB） | 核心栈（无 transformers）1 GiB 的 B1s 会紧张；B1ms 约 $16/月，$100 可撑半年 |
| 身份验证 | SSH 密钥对 | 本地生成公钥粘贴，别用密码 |
| 磁盘 | 标准 SSD 30 GiB | 够用，省额度 |

**网络（NSG）入站规则**：开放 `22`（装环境阶段用）、`80`、`443`；
**不要**开放 8501（Streamlit 端口，由 nginx 反代）。

> 记下公网 IP。DNS 解析先指向它（见第 5 节域名）。

## 4. 部署应用（差异步骤）

SSH 登录后：

```bash
# 装 Docker（同 DEPLOY.md 第 1 节）
curl -fsSL https://get.docker.com | sh
sudo systemctl enable --now docker
sudo usermod -aG docker $USER   # 重登生效

# 拉代码
git clone https://github.com/yuanyyyyyyyyy/IntelNexus.git /opt/intelnexus
cd /opt/intelnexus

# 准备 .env（同 DEPLOY.md，但注意下方「学生部署必改项」）
cp .env.example .env
nano .env
```

### 学生部署必改项（.env）

| 变量 | 值 | 原因 |
|------|----|----|
| `INTELNEXUS_CLOUD_MODE` | **`true`** | 云端强制严格 SSRF 校验：自定义模型/供应商 base_url 拒绝回环/私网/云元数据端点，校验异常 fail-close |
| `INTELNEXUS_ACCESS_PASSWORD` | **强口令** | 应用层口令门（auth_gate），口令通过前不渲染页面不预热缓存；nginx basic auth 之外的第二道防线 |
| `OLLAMA_BASE_URL` | 留空 | VM 上不装 Ollama（2核4G 跑不动本地模型），定时简报用 API Key 模型 |
| `ENABLE_DARKWEB` / `USE_TOR` | 保持 `false` | 云厂商对 Tor 出网不友好，且 `tools/tor` 不入 git，公网部署不需要暗网源 |
| `SMTP_*` | 专用邮箱 + **应用授权码** | 不要用主邮箱密码；QQ/163 邮箱在设置里生成授权码 |

> LLM 额度建议：OpenRouter 有免费模型档，或 Google AI Studio 免费额度，
> 填入 `OPENROUTER_API_KEY` / `GOOGLE_API_KEY`——口令门 + basic auth 已挡住
> 匿名滥用，但**不要把主用高额度 Key 放公网站点上**。

其余步骤（htpasswd、certbot、nginx 域名占位符、compose up、数据迁移、
界面配置）**逐字照 DEPLOY.md 第 2 节后半到第 7 节执行**，不再重复。

## 5. 域名与 TLS（免费来源）

| 方案 | 费用 | 说明 |
|------|------|------|
| **Namecheap .me 域名** | 免费 1 年 | GitHub Student Pack 自带（embed 里搜 Namecharm/Namecheap 优惠券），域名托管到 Cloudflare 免费套餐管 DNS |
| DuckDNS 子域 | 永久免费 | `yourname.duckdns.org`，Let's Encrypt HTTP-01 可用，适合不想注册域名的场景 |

拿到域名后：A 记录指向 VM 公网 IP → 按 DEPLOY.md 第 3-4 节 certbot webroot
签发证书 → `sed` 替换 nginx.conf 占位符 → compose up。

## 6. 上线验证清单

```bash
# 服务器侧
docker compose ps                      # app(healthy) + nginx(up)
curl -u admin:密码 https://你的域名/_stcore/health   # 应返回 ok
```

- [ ] 浏览器访问 `https://域名` → 先弹 **nginx basic auth**，再弹 **应用口令门**（两层都过才见界面）
- [ ] 国内网络直连打开（不开代理验证一遍；Japan East 一般秒开）
- [ ] 定时简报：界面确认「定时推送运行中（N 个任务）」横幅，次日核对是否按时收到
- [ ] 数据落盘：`docker volume inspect intelnexus_intelnexus_data` 存在

## 7. 费用守护（长期）

- 每月瞄一眼 **Cost analysis**；预算告警邮件不要忽略；
- 长期不用时：VM **停止(Deallocate)** —— 释放计算计费（磁盘保留小额费用）；
  注意「已停止(Stopped)」≠ Deallocate，前者照样计费；
- 额度耗尽 → 服务自动停 → 次年续期后重启 VM 即可恢复（数据在磁盘与卷里）；
- 换绑公网 IP：把 IP 改成 **静态**（免费额度内的 Standard 静态 IP 也计小额费用，
  学生额度内可忽略），避免重启后 IP 变化导致 DNS 失效。

## 8. 门面：Streamlit Community Cloud（可选）

给简历/README 一个海外可达的公开链接（国内打开不稳定，仅作海外展示）：

1. https://share.streamlit.io → 用部署本仓库的 GitHub 账号登录 → New app；
2. 选择仓库/分支，主文件路径填 `ui.py`，高级设置 Python 3.11+；
3. **Secrets 面板**填（TOML 格式）：

   ```toml
   INTELNEXUS_ACCESS_PASSWORD = "你的口令"
   INTELNEXUS_CLOUD_MODE = "true"
   OPENROUTER_API_KEY = "sk-or-xxxx"   # 免费 Key，别放主额度 Key
   ```

   （st.secrets 会把顶层标量键提升为环境变量，与 .env 注入等价。）

4. SCC 的特性要心里有数：`main.py ui` 的调度器线程**不会**启动（SCC 直接
   `streamlit run ui.py`）→ 定时简报不可用，简报按钮手动触发；文件系统临时
   （重启丢搜索历史/简报存档）；闲置约 12 小时休眠，访问时唤醒。

## 9. 兜底：家里电脑 + Cloudflare Tunnel

VM 缺货/额度见底时的零成本过渡：

1. 本机正常 `python main.py ui`（口令门同样生效，本地口令留空即直通）；
2. 一个域名托管到 Cloudflare（免费套餐）→ Zero Trust → Tunnels → 创建隧道，
   按 Windows 提示安装 `cloudflared` 并映射 `http://localhost:8501` →
   绑定子域名（如 `intel.你的域名`）；
3. 国内对 CF 托管域名一般可达。电脑关机=下线，适合临时演示而非 24/7。

## 10. 上线前安全自查（对应本轮代码整改）

- [x] 应用层口令门 `INTELNEXUS_ACCESS_PASSWORD`（`intelnexus/ui/auth_gate.py`，ui.py 在预热缓存前先过门）
- [x] 云端严格 SSRF 校验 `INTELNEXUS_CLOUD_MODE=true`（`intelnexus/core/llm/models.py` 拒绝云元数据/内网端点）
- [x] 依赖 CVE 清零（pip-audit 2026-11-15 复扫通过；requirements.txt 已锁版本 + 传递依赖安全下限）
- [ ] nginx basic auth 密码非弱口令，`htpasswd` 文件不提交入库
- [ ] SMTP 用专用邮箱 + 应用授权码（泄露可随时吊销）
- [ ] LLM Key 用免费/低额度专用 Key
- [ ] `data/` 不随任何分发外带（含订阅者邮箱、简报历史）

## 常见问题

| 问题 | 处理 |
|------|------|
| Japan East 缺货 | 换 Korea Central / Southeast Asia；VM 规格缺货时 B2ats_v2 也是 2核4G 级别 |
| 国内偶发打不开 | Azure 海外 IP 一般可达；若 IP 被墙，重新分配公网 IP 或换区域 |
| 注册时卡在学生验证 | 换学校邮箱重试；再不行走学生证人工申诉（Pack 页面有入口） |
| certbot 续期 | 同 DEPLOY.md 第 8 节 crontab 方案 |
