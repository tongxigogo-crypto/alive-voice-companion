# 四层示例表情资源说明（AmeDisplay 默认示例）

本目录为开源版自带的 **默认四层合成表情示例形象**（320×240 画布，角色胸像 200×200，支持 12 个标准表情 × 4 档实时口型联动，相比传统全屏帧动画节省约 90% Flash 空间）。

## 12 个标准表情标识
`neutral` / `happy` / `laughing` / `winking` / `confident` / `thinking` / `surprised` / `embarrassed` / `confused` / `sad` / `sleepy` / `cool`

## 如何换成你自己的形象
1. 准备四层透明底 PNG，替换 `src/layers/` 下的对应图层：
   - **基底**：固定胸像底图（不含眼/嘴/配饰）
   - **眼睛**：不同情绪眼型
   - **配饰/眼镜**：如墨镜、眼罩、眼镜等（可选）
   - **口型 + 符号**：`closed / open_s / o / open_l` 四档口型及气泡符号
2. 在 `src/ame_emotions.json` 中核对或调整图层相对坐标。
3. 在 `firmware/` 目录下执行打包脚本重新生成 `ame_assets.bin` 与 C 头文件：
   ```bash
   python scripts/build_ame_pack.py
   ```
4. 重新触发 GitHub Actions 云端编译（或本地 ESP-IDF 编译）并烧录即可生效。
