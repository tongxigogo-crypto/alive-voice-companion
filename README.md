# Alive Voice Companion（活人感 AI 桌面语音伴侣）

一个**改一段人设就能上线**的开源 ESP32-S3 桌面 AI 语音伴侣方案，同时面向**学生伴学**（外语口语、启发式辅导、桌面陪伴）与**成年人日常陪伴**（英语搭子、情绪树洞、电脑协同）。

核心设计原则：**硬件固件与人设、模型、记忆完全解耦**——板子只负责收音、放音、触控互动与四层表情联动；人设提示词、大模型、TTS 音色、声纹与记忆全在服务端，**无需反复重编固件，换一份人设文本 3 分钟即可上线新角色**。

---

## 核心特性

- **活人感声情同步协议**：单字符流式门控 `[T:场景|表情]` 与静默指令 `[S]`，旁人聊天不乱插嘴，控制标记 3 层清洗绝不念出声。
- **12 套四层合成表情 + 实时口型联动**：内置默认示例形象（320×240，基底/眼睛/配饰/口型四层合成 + 4 档音量包络口型），相比传统全屏帧动画节省约 90% Flash 空间，可按说明轻松替换为你的原创角色。
- **分钟级主动搭话与静默时段**：仅在识别到用户本人开过口后才会在静默期主动轻声搭话，支持按分钟设定禁止打扰时段、连续无回应收敛与每日硬上限。
- **断网持续自愈重连 + 局域网零配置自动发现（UDP 8004）**：默认 `websocket: auto` 动态跟随电脑最新局域网 IP；电脑带出门再回家重新分配 IP 后，ESP32 无需固定 IP 即可通过局域网 UDP 广播自动追上新地址重连。连续聆听模式下遇到短暂断网会以 1s → 30s 指数退避持续重连，手动停止即刻取消。
- **本地长短记忆 + 情绪关怀留痕**：支持 Markdown 事件流沉淀、定期记忆提炼与称呼改名持久化；高关注情绪表达静默记录于独立 `01-情绪关怀记录.md`，不在对话中生硬说教。
- **支持 Gemini 3.5 Flash-Lite / DeepSeek 等主流模型**：内置 `generativelanguage.googleapis.com` OpenAI 兼容适配，自动读取环境变量密钥并剥离已废弃采样参数。

---

## 目录结构

```text
alive-voice-companion/
├── firmware/                 # ESP32-S3 端侧固件（立创·实战派 lckfb/szpi-esp32s3）
│   └── main/assets/ame/      # 默认四层示例表情资源与换图说明（README.md）
├── server/                   # Python 服务端（LLM / TTS / ASR / 声纹 / 记忆 / 工具）
│   ├── data/config.example.yaml  # 开箱即用配置模板
│   └── models/README.md      # 可选本地 VAD / ASR / 声纹模型说明
├── personas/                 # 4 套开箱即用人设模板（改人设即上线）
│   ├── 01-english-study-buddy.txt     # 学生美式英语伴学示例（CH 美利坚）
│   ├── 02-adult-english-partner.txt   # 成年人口语搭子示例
│   ├── 03-warm-daily-companion.txt    # 温柔中文日常陪伴 / 树洞示例
│   └── 04-custom-persona-template.txt # 3 分钟自定义人设填空模板
├── .env.example              # API 密钥环境变量模板
└── .github/workflows/        # GitHub Actions 云端固件编译工作流
```

---

## 3 分钟快速上手（换人设即上线）

### 第一步：准备环境变量与配置文件

```bash
git clone https://github.com/tongxigogo-crypto/alive-voice-companion.git
cd alive-voice-companion

# 1. 复制环境变量模板并填入你的 API Key（如 GEMINI_API_KEY 或 DEEPSEEK_API_KEY）
cp .env.example .env

# 2. 复制服务端配置模板
cp server/data/config.example.yaml server/data/.config.yaml
```

只需在 `server/data/.config.yaml` 里把人设换掉即可（`server.websocket` 与 `server.vision_explain` 默认 `auto`，会自动跟踪这台电脑的局域网 IP，无需固定 IP）：
- 从 `personas/` 挑一份人设模板（或按 `04-custom-persona-template.txt` 自己写一段），整段粘贴覆盖到 `prompt:` 字段下。
- （仅当你将服务端部署在公网域名 / VPS 上时，才需要把 `websocket` 和 `vision_explain` 改为 `wss://...` / `https://...`。）

> 想用免费零配置 TTS，保持默认 `TTS: EdgeTTS` 即可；想用情感更丰富的流式语音，可切换为 `DoubaoV3` 并在 `.env` 填入 `DABAO_TTS_API_KEY`。

### 第二步：启动服务端

```bash
cd server
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 加载根目录 .env 后启动
set -a && source ../.env && set +a
python app.py
```

### 第三步：云端编译并烧录固件（无需本地安装 ESP-IDF）

1. Fork 本仓库后，在 GitHub 仓库页打开 **Actions → `Build LCKFB Firmware` → `Run workflow`**（无需本地配置庞大的编译环境）。
2. 构建完成后，从 Artifacts 下载 `xiaozhi-lckfb-lichuang-dev` 压缩包并解压。
3. 使用 `esptool` 烧录到立创·实战派 ESP32-S3 开发板：
   - **首次全量烧录**（按 `flash-args.txt`）：烧写 `bootloader` / `partition-table` / `ota_data` / `xiaozhi.bin@0x20000` / `expression_assets.bin@0x800000`。
   - **日常更新应用**（保留 Wi-Fi 配网与屏幕基础资源）：
     ```bash
     esptool --chip esp32s3 -p /dev/cu.usbmodemXXXX -b 460800 write-flash 0x20000 xiaozhi.bin
     ```
4. 首次配网时，填写电脑当前的局域网 OTA 地址（例如 `http://<你的电脑IP>:8003/xiaozhi/ota/`）即可连线对话；之后就算电脑出门回家重新分到新 IP，板子也会通过局域网自动发现（UDP `8004`）追上新地址，无需重新配网或固定 IP。

---

## 自定义形象与隐私设计

- **替换表情形象**：参考 [firmware/main/assets/ame/README.md](firmware/main/assets/ame/README.md) 替换 4 层 PNG 后执行 `python scripts/build_ame_pack.py`，即可将你自己的 IP 形象打包进固件。
- **隐私零泄露**：所有 API 密钥（`.env`）、运行时配置（`server/data/.config.yaml`）、本地声纹（`*.pt`）与记忆记录（`server/data/memory/`）均已加入 `.gitignore`，不会跟随开源代码上传。

---

## 开源许可

- 固件端及本整合项目遵循 **CC BY-NC-SA 4.0**（个人学习与非商业 DIY 自由使用，禁止未经授权的商业量产预装或付费倒卖），详见 [LICENSE](LICENSE)。
- 致谢上游开源项目：`78/xiaozhi-esp32` 与 `xinnan-tech/xiaozhi-esp32-server`（`server/` 遵循原仓库 MIT 协议，见 [server/LICENSE](server/LICENSE)）。
