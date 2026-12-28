# 像素小屋与 Companion v1

[Surf 引擎](../src/hakimi/sanctuary.py)负责合成实时状态、裁剪可分享的梦卡和纸条、接收互动回执。小屋按服务端的 `activity` 选动画，按 `capabilities` 显示入口。此仓提供协议和 Mac 隧道，客户端目录 `clients/sanctuary` 预留给独立项目。服务端运行无需客户端检出。

## 配对

1. 在受信任的设备上用密码管理器生成新的随机凭据。格式为 `hs1_` 加 32–96 个大小写字母、数字、下划线或短横线，建议使用 32 个随机字节做不带填充的 base64url 编码。将完整明文保存在设备钥匙串，禁止复用管理台、语音、插件或聊天令牌。
2. 在本地终端运行下方命令，按提示输入完整凭据。计算包含 `hs1_` 前缀、没有换行的 ASCII 字符串摘要。只将得到的 64 位小写十六进制摘要配置到引擎的 `HAKIMI_SANCTUARY_DEVICE_SHA256`。明文无需进入命令行参数、仓库、日志或隧道配置。
3. 引擎重新加载配置后，设备用 `Authorization: Bearer hs1_…` 访问。撤销时清空摘要，轮换时替换摘要并重新加载。服务端只接受一个有效设备摘要。若需显式点亮暖光，可设 `HAKIMI_SANCTUARY_WARMTH=true`，关闭用 `false`，未设置时为 `null`。

```sh
.venv/bin/python - <<'PY'
import getpass
import hashlib
import re

device = getpass.getpass("设备凭据（含前缀） ")
if not re.fullmatch(r"hs1_[A-Za-z0-9_-]{32,96}", device):
    raise SystemExit("凭据格式错误")
print(hashlib.sha256(device.encode("ascii")).hexdigest())
PY
```

所有路径都要求单一设备 Bearer，使用恒定时间摘要比较。不要附带查询串、Cookie 或 Origin。响应含 `Cache-Control: no-store`。未配对返回 404，摘要不合法、复用已知服务凭据或服务不可用返回 503，鉴权失败返回 401。已鉴权请求共用每分钟 120 次的进程内上限。收到 429 应退避，断连时将界面标为离线，停止显示旧状态为实时状态。

## Mac 回环隧道

[隧道脚本](../scripts/sanctuary_tunnel.py)以前台进程运行。使用已有的专用 SSH 别名、已核对的主机密钥和非交互式认证，别名不应包含其他端口转发。仅在已获准连接目标主机时运行。

```sh
.venv/bin/python scripts/sanctuary_tunnel.py --host DX4600
```

- 默认目录 `~/.hakimi-companion` 必须属于当前用户、权限为 `0700`。`--directory` 可指定其他专用绝对路径。套接字的完整路径需短于 104 字节，不能含空白、冒号或 SSH 展开符。
- 客户端通过 `companion.sock`（`0600`）发送 HTTP，目标为 SSH 主机的 `127.0.0.1:12141`。没有本机 TCP 监听。SSH 转发整个引擎端口，**不做 HTTP 路由隔离**。客户端只调用下表四个端点，每次仍需设备鉴权。不要把套接字共享给其他用户或转发到浏览器。
- `tunnel.lock` 通过 `flock` 保证同一目录单实例，锁文件保留以维持同一 inode。启动超时 15 秒。退出或收到 INT、TERM、HUP 时回收 SSH 子进程和本实例的套接字。启动时拒绝覆盖活动套接字、符号链接和非套接字文件。
- `tunnel.log` 记录启动、就绪、退出和 SSH 诊断。文件权限 `0600`，超过 256 KiB 截断，SSH 诊断每分钟限 32 KiB。就绪代表本地转发已绑定，仍需用 `GET /companion/v1/status` 确认引擎及设备授权。

## 协议

[JSON Schema](companion-v1.schema.json) 由[封闭的 Pydantic 模型](../src/hakimi/companion_protocol.py)生成。成功响应都带 `"protocol":"companion/v1"`。`x-responses` 给出各成功响应，`x-interaction-request` 为唯一写请求，`x-dream-card-catalog` 为梦卡的本地显示词表。消费端应校验版本和索引边界。

| 方法和路径 | 行为 |
| --- | --- |
| `GET /companion/v1/status` | 返回活动、自然中文 `status_line`、能力列表、精力、社交电量、心情、节律、作息、暖光与 MC 状态 |
| `GET /companion/v1/dreams` | 已开启分享时返回 `cards`，可能为空。未开启时返回 404 |
| `GET /companion/v1/keepsake` | 返回 `kind` 和 `text`。按休息、练习、冒险、陪伴选择预写短句，同类每六小时轮换 |
| `POST /companion/v1/interaction` | 只记录互动回执，返回 `accepted`、`duplicate`。不发消息，不下动作，不写聊天或现实记忆 |

### 画出当下

活动按可验证信号选取。优先显示正在输出的歌声、正在进行的语音会话或播报、活跃聊天，再看 MC、B 站巡逻和学习。学习信号来自阅读时段或正在运行且未超时的训练和翻唱任务。仅连接语音通道、排队作业或暂停游戏不算正在进行这些活动。

无高优先级信号时，缺少世界记录用 `unknown`，有其他工作用 `busy`。休息中真实成篇后的五分钟内可显示 `dreaming`，随后按夜睡或小憩显示 `sleeping` / `napping`。空闲时只有显式暖光开关开启才显示 `warmth`，否则为 `idle`。`rest` 表示作息窗口，`sleeping` 和 `dreaming` 表示当前实际展示状态。私密模式只允许看到做梦状态，不提供梦卡。

| MC 字段 | 取值依据 |
| --- | --- |
| `online`、`stage` | 连接和桥均就绪，模块状态不足 40 秒，且世界有有效任务心跳才判在线。明确断开为 `false`，证据不足为 `null`。当前阶段只取在线白名单值 |
| `last_public_stage`、`highlight` | 近七天最近 24 条相关事件再走公开投影，只取允许的阶段和 `progression`、`rare_find`、`session` 类别 |
| `today_minutes`、`deaths` | 只认上海自然日匹配的公开当日累计分钟。没有可信阵亡累计来源时回 `null` |

`null` 表示未知，界面可显示“暂无数据”。不要把历史阶段当成当前游戏进度，或用默认精力、小时数和阵亡数填空。状态和纸条不回传用户名、会话、聊天内容、坐标、日记或事件原文。

### 梦卡

只有[梦境日记](dreams.md)启用且 `sharing="spontaneous"` 时才有 `dreams` 能力。最多三张，不含噩梦。每张含 `reality="fiction"`、`kind`、`world`、两个 `motifs`、从零开始的 `fragment_index` 和 `ending_index`、`age_days`（0–6）。片段为情节名，结局取安全短句。无梦册 ID、原始来源、标题或模型正文。客户端按每次返回替换整组，关闭能力、404 或断开连接时清空，避免撤回后继续展示。

### 互动

请求使用 `application/json`，正文不超过 512 字节，只含规范小写 UUIDv4 的 `id` 和 `kind`。例如轻拍一次后重试时应复用同一 ID。

```json
{"id":"8d3248f9-0eba-44ab-8610-b48d53a71e74","kind":"pet"}
```

`kind` 只允许 `pet`、`focus_complete`。重复字段、额外字段或格式错误返回 400，超长返回 413，媒体类型不符返回 415。引擎只保存命名空间内的带密钥摘要、种类和接收时间。七天内同 ID 同种类重试返回 `duplicate=true`，同 ID 不同种类返回 409。新增上限为每分钟 12 次、滚动 24 小时 256 次，超限返回 429。幂等记录跨重启生效。

## 服务端发布边界和离线复验

[Docker 上下文](../.dockerignore)和[发布归档](../scripts/archive_release.sh)排除 `clients/sanctuary`。其他服务端子模块按父提交固定版本导出。[发布脚本](../scripts/release.sh)的远端同步、更新、遍历和状态检查只处理服务端路径。将来登记 Mac gitlink 后，本地需确保初始化完整、工作区干净、父子提交及声明的 origin 对齐。预演只读本地跟踪引用。正式发布前另查远端分支并证明目标提交可达，无法证明就中止。主仓不会代发 Mac 仓库。

```sh
~/.local/bin/with-ramtmp .venv/bin/pytest -q tests/test_sanctuary*.py
```

专项覆盖真实 ASGI 请求、临时 SQLite、并发与重启、离线信号、配对和撤回。隧道用替身子进程将真实 Unix 套接字转给本机临时引擎。发布隔离使用临时本地 Git 树，不依赖线上设备。
