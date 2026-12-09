# Hakimi Windows 看屏直播与同机语音陪玩客户端 (`screen_client`)

面向 Windows PC 的极轻本地推屏与语音一体伴玩客户端，直连同一局域网内的 DX4600 NAS（`/ws/screen` + `/ws/voice`），无需安装 `ffmpeg` / `ffplay` / `pywin32`。

## 核心特性

- **内网直连零绕海**：自动跳过 Windows 系统代理/Clash，直连局域网 DX4600（延迟 ~1–3 ms），支持公网备选回退。
- **0-Token 帧差过滤 + 双帧因果对比**：
  - 本地 1 FPS 缩略图帧差过滤静止画面；
  - 常规每 4.5s 静默刷新服务端 15s RAM 缓存（**0 Token**），随时开口问“刚刚那波怎么回事”她都看在眼里；
  - 画面剧烈突变或按 **`F9`**（“看这波”）时，自动打包 `[突变前 3s 帧, 当前帧]` 双帧触发主动吐槽。
- **四重隐私硬隔离**：只抓选定游戏窗口、纯内存零落盘、焦点切到聊天/密码/银行/遮挡窗口自动 `watch.pause` 清空服务端缓存、支持 **`F8`** 全局老板键。
- **Windows 同机一体陪玩**：`--with-voice` 同进程拉起 PortAudio/WASAPI 零延迟语音连麦，并将哈基米的语音与看屏吐槽同步显示在**免抢焦点、鼠标穿透**的游戏角落字幕气泡里。

## 快速安装（Windows PowerShell + uv）

```powershell
uv venv --python 3.12 "$env:USERPROFILE\.local\share\hakimi-companion\venv"
uv pip install --python "$env:USERPROFILE\.local\share\hakimi-companion\venv\Scripts\python.exe" -r screen_client\requirements.txt
```

## 配置文件

1. **看屏配置** (`~/.config/hakimi-screen/.env`)：
```ini
SCREEN_WS_URL=ws://192.168.50.116:12149/ws/screen/<SECRET>
SCREEN_WS_TOKEN=<64-char-token>
SCREEN_ADAPTER_ID=win-screen
SCREEN_CLIENT_ID=boiser-win
SCREEN_OVERLAY_ENABLED=true
SCREEN_HOTKEYS_ENABLED=true
```

2. **语音配置** (`~/.config/hakimi-voice/.env`)：
```ini
VOICE_GATEWAY_URL=ws://192.168.50.116:12149/ws/voice/<SECRET>
VOICE_GATEWAY_TOKEN=<64-char-token>
VOICE_GATEWAY_OUTPUT_FORMAT=pcm_48k_stereo
COMPANION_ADAPTER_ID=win-voice
COMPANION_CLIENT_ID=boiser-win
COMPANION_MODE=owner_private
VOICE_MODE=vad
AUDIO_INPUT_DEVICE=default
TTS_STREAMING=true
```

## 常用命令

```powershell
# 1. 自检看屏与语音通道连通性（零 Token）
python -m screen_client --check-ws
python -m voice_client --check-ws

# 2. 查看当前可见窗口 / 麦克风列表
python -m screen_client --list-windows
python -m voice_client --list-devices

# 3. 启动 Windows 同机「看游戏 + 语音连麦」一键陪玩（推荐）
python -m screen_client --with-voice --game "明日方舟·卫戍协议"

# 4. 仅开静音看屏（桌面悬浮字幕气泡 + 可选 QQ 推送）
python -m screen_client --window "MuMu" --game "明日方舟"
```

## 快捷键

| 按键 | 作用域 | 功能 |
| :--- | :---: | :--- |
| **`F8`** / `[p]` | 全局 / 终端 | 老板键：立即隐私暂停并清空本地与服务端画面缓存（再按恢复） |
| **`F9`** / `[c]` | 全局 / 终端 | 呼唤哈基米立刻「看这波」（双帧因果主动吐槽） |
| **`[Space]`** | 终端 | PTT 模式下开始 / 停止录音并发送 |
| **`[m]`** | 终端 | 切换 VAD 自动自由麦 ↔ PTT 按键说话 |
| **`[x]`** | 终端 | 立即打断当前语音回复与播报 |
| **`[t]`** | 终端 | 输入一行文字发给哈基米 |
| **`[q]`** | 终端 | 优雅下播并结束连麦 |
