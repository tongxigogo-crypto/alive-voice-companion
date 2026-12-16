# 本地语音/声纹模型目录说明

为保持代码仓库轻量与隐私安全，本目录不包含大体积权重文件与个人声纹特征。按需放置以下模型：

1. **VAD 语音活动检测**：`models/snakers4_silero-vad/`（Silero VAD 模型）
2. **ASR 本地语音识别**：`models/SenseVoiceSmall/`（FunASR SenseVoiceSmall 模型）
3. **可选・本地声纹白名单**：`models/campplus/`（CAM++ 声纹提取模型）及你自己录制的 `models/master_voiceprint.pt`

若暂不使用本地声纹白名单，保持 `server/data/.config.yaml` 中 `voiceprint.enabled: false` 即可直接启动对话。
