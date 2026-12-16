#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
update_hardware_voiceprint.py
-----------------------------------------------------------------------------
派工单：声纹正样本采样与建库（提高采样质量，不靠降门槛）
核心功能：
1. 读取板载麦克风采集的现场音频样本 (/tmp/voice_samples/*.wav)
2. 统一转码 16000Hz 单声道 + 波形峰值归一化 (与运行时对齐)
3. 提取 CAM++ embedding 并进行同人一致性余弦自检 (两两均值 > 0.60)
4. 多样本均值融合生成高信噪比 hardware_embedding
5. 安全更新 models/master_voiceprint.pt (自动备份、保留 master_embedding 严禁裸tensor)
-----------------------------------------------------------------------------
"""

import os
import sys
import glob
import shutil
import argparse
from datetime import datetime
import numpy as np
import torch
import soundfile as sf

# 保证能加载项目内模块
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)


def parse_args():
    parser = argparse.ArgumentParser(description="板载硬件声纹自适应建库与更新工具")
    parser.add_argument(
        "--samples_dir",
        type=str,
        default="/tmp/voice_samples",
        help="现场采集的音频样本目录 (默认: /tmp/voice_samples)",
    )
    parser.add_argument(
        "--profile_path",
        type=str,
        default=os.path.join(CURRENT_DIR, "models", "master_voiceprint.pt"),
        help="目标老大声纹库路径 (默认: models/master_voiceprint.pt)",
    )
    parser.add_argument(
        "--model_dir",
        type=str,
        default=os.path.join(CURRENT_DIR, "models", "campplus"),
        help="本地 CAM++ 模型路径 (默认: models/campplus)",
    )
    parser.add_argument(
        "--min_duration",
        type=float,
        default=1.2,
        help="样本最小有效时长 (秒，默认 1.2s，过滤极短杂音碎片)",
    )
    parser.add_argument(
        "--min_consistency",
        type=float,
        default=0.60,
        help="样本同人一致性自检门槛 (两两均值，默认 0.60)",
    )
    return parser.parse_args()


def load_audio_normalized(file_path: str, target_sr: int = 16000):
    """读取音频、重采样至 16k 单声道，并做 0.95 峰值归一化"""
    data, sr = sf.read(file_path)
    if data.ndim > 1:
        data = data.mean(axis=1)

    if sr != target_sr:
        import torchaudio

        tensor_data = torch.from_numpy(data).float()
        resampler = torchaudio.transforms.Resample(orig_freq=sr, new_freq=target_sr)
        data = resampler(tensor_data).numpy()
        sr = target_sr

    duration = len(data) / float(sr)

    # 波形峰值归一化 (与 voiceprint_provider.py 运行时严格对齐)
    max_val = np.max(np.abs(data))
    if max_val > 1e-4:
        data = (data / max_val * 0.95).astype(np.float32)

    return data, duration


def main():
    args = parse_args()
    print("=" * 70)
    print("🎯 【小肥鱼】板载硬件声纹正样本建库与更新")
    print(f"  - 样本目录: {args.samples_dir}")
    print(f"  - 目标声纹: {args.profile_path}")
    print(f"  - 模型路径: {args.model_dir}")
    print(f"  - 最小有效时长: {args.min_duration}s")
    print(f"  - 一致性门槛: {args.min_consistency:.2f}")
    print("=" * 70)

    # 1. 扫描样本音频
    if not os.path.isdir(args.samples_dir):
        print(f"\n❌ 错误: 样本目录不存在: {args.samples_dir}")
        print("💡 请先开启服务端采样：COLLECT_AUDIO_DIR=/tmp/voice_samples")
        sys.exit(1)

    wav_patterns = [
        os.path.join(args.samples_dir, "*.wav"),
        os.path.join(args.samples_dir, "*.WAV"),
        os.path.join(args.samples_dir, "*.m4a"),
    ]
    raw_files = []
    for p in wav_patterns:
        raw_files.extend(glob.glob(p))
    raw_files = sorted(list(set(raw_files)))

    if not raw_files:
        print(f"\n❌ 错误: 样本目录中没有找到音频文件: {args.samples_dir}")
        print("💡 请先对着板子说话 10~20 句完成采样后重试。")
        sys.exit(1)

    print(f"\n📁 扫描到 {len(raw_files)} 个音频文件，开始有效性检查与预处理...")

    # 2. 检查并过滤样本
    valid_samples = []
    for fp in raw_files:
        try:
            data, duration = load_audio_normalized(fp, target_sr=16000)
            if duration < args.min_duration:
                print(f"  ⚠️ 跳过碎片样本 (时长 {duration:.2f}s < {args.min_duration}s): {os.path.basename(fp)}")
                continue
            valid_samples.append((fp, os.path.basename(fp), duration, data))
        except Exception as e:
            print(f"  ⚠️ 读取样本失败 ({os.path.basename(fp)}): {e}")

    if len(valid_samples) < 3:
        print(f"\n❌ 错误: 有效样本数不足 ({len(valid_samples)} < 3)，无法建立具有统计意义的声纹质心！")
        print("💡 请继续对着板子说话，建议采集 10~20 句不同距离与音量的语音。")
        sys.exit(1)

    print(f"✅ 有效样本数: {len(valid_samples)} 个 (时长范围: {min(s[2] for s in valid_samples):.1f}s ~ {max(s[2] for s in valid_samples):.1f}s)")

    # 3. 加载 CAM++ 模型并提取特征
    print(f"\n🧠 正在加载 CAM++ 模型 ({args.model_dir})...")
    from funasr import AutoModel

    model = AutoModel(model=args.model_dir, disable_update=True)

    sample_embeddings = []
    print("⏳ 正在逐句提取声纹 Embedding 并 L2 归一化...")
    for idx, (path, name, dur, data) in enumerate(valid_samples, start=1):
        res = model.generate(input=data)
        if not res or "spk_embedding" not in res[0]:
            print(f"  ❌ 样本 {name} 提取特征失败，已跳过")
            continue
        emb = torch.tensor(res[0]["spk_embedding"]).float()
        if emb.dim() == 2:
            emb = emb.squeeze(0)
        emb_norm = emb / torch.norm(emb)
        sample_embeddings.append({
            "idx": idx,
            "name": name,
            "duration": dur,
            "embedding": emb_norm,
        })
        print(f"  [{idx:02d}/{len(valid_samples):02d}] {name} (时长: {dur:.2f}s) -> Embedding 提取完成")

    N = len(sample_embeddings)
    if N < 3:
        print("\n❌ 错误: 成功提取特征的样本少于 3 个，无法继续。")
        sys.exit(1)

    # 4. 同人一致性自检 (两两余弦相似度矩阵)
    print("\n" + "=" * 70)
    print("🔍 【安全门控】样本同人两两余弦相似度矩阵分析:")
    print("=" * 70)

    sim_matrix = np.zeros((N, N))
    pairwise_sims = []
    for i in range(N):
        for j in range(N):
            sim = torch.dot(sample_embeddings[i]["embedding"], sample_embeddings[j]["embedding"]).item()
            sim_matrix[i, j] = sim
            if i < j:
                pairwise_sims.append(sim)

    # 打印前 10 个样本的对角阵缩略
    header_count = min(N, 8)
    header = "          " + " ".join([f"S{k+1:02d}  " for k in range(header_count)])
    print(header)
    for i in range(header_count):
        row = f"S{i+1:02d} ({sample_embeddings[i]['duration']:4.1f}s) "
        for j in range(header_count):
            row += f"{sim_matrix[i, j]:6.3f} "
        print(row)
    if N > header_count:
        print(f"  ... (已省略剩余 {N - header_count} 个样本的展示)")

    avg_sim = float(np.mean(pairwise_sims))
    min_sim = float(np.min(pairwise_sims))
    max_sim = float(np.max(pairwise_sims))

    print(f"\n📊 样本一致性统计 (共 {len(pairwise_sims)} 对两两比对):")
    print(f"  - 两两均值: {avg_sim:.4f} (要求 > {args.min_consistency:.2f})")
    print(f"  - 最低相似度: {min_sim:.4f}")
    print(f"  - 最高相似度: {max_sim:.4f}")

    # 检查是否有单条明显偏离的异常孤立样本 (例如旁人混入)
    for i in range(N):
        other_sims = [sim_matrix[i, j] for j in range(N) if i != j]
        sample_mean = float(np.mean(other_sims))
        if sample_mean < 0.45:
            print(f"  ⚠️ 警告: 样本 S{i+1:02d} ({sample_embeddings[i]['name']}) 均值仅 {sample_mean:.3f}，可能混入了杂音或旁人！")

    # 红线判定：均值必须大于门槛
    if avg_sim <= args.min_consistency:
        print("\n" + "!" * 70)
        print(f"❌ 【红线熔断】两两相似度均值 {avg_sim:.4f} <= {args.min_consistency:.2f}！")
        print("  - 判定结果: 样本群存在严重不一致，极可能混入了旁人发言、电视声音或高噪杂音。")
        print("  - 安全防护生效: 严禁写入声纹库，本次操作已强行中止！")
        print("💡 请清理 /tmp/voice_samples/ 目录后，由老大本人在安静环境下重新采样。")
        print("!" * 70)
        sys.exit(1)

    print(f"\n✅ 【自检通过】样本同人一致性良好 (均值 {avg_sim:.4f} > {args.min_consistency:.2f})，确认为同一说话人高纯度样本！")

    # 5. 计算多样本均值并 L2 归一化生成 hardware_embedding
    all_tensors = torch.stack([s["embedding"] for s in sample_embeddings])
    mean_tensor = all_tensors.mean(dim=0)
    new_hardware_embedding = mean_tensor / torch.norm(mean_tensor)

    print(f"\n✨ 生成硬件麦克风综合质心: 维度={new_hardware_embedding.shape}, 模长={torch.norm(new_hardware_embedding):.4f}")

    # 6. 读取并校验现有 models/master_voiceprint.pt
    if not os.path.exists(args.profile_path):
        print(f"\n❌ 错误: 原老大声纹库不存在: {args.profile_path}")
        sys.exit(1)

    old_profile = torch.load(args.profile_path)
    if not isinstance(old_profile, dict) or "master_embedding" not in old_profile:
        print("\n❌ 错误: 原声纹文件不是有效的 dict 结构（缺少 master_embedding 键）！")
        sys.exit(1)

    master_clean = old_profile["master_embedding"].squeeze()
    master_clean = master_clean / torch.norm(master_clean)

    # 计算与 Mac/iPhone clean 库的跨域相似度
    clean_vs_new_hw = torch.dot(master_clean, new_hardware_embedding).item()
    print(f"📊 新硬件质心 vs 老大 Mac Clean 库相似度: {clean_vs_new_hw:.4f}")

    if "hardware_embedding" in old_profile and old_profile["hardware_embedding"] is not None:
        old_hw = old_profile["hardware_embedding"].squeeze()
        old_hw = old_hw / torch.norm(old_hw)
        old_vs_new = torch.dot(old_hw, new_hardware_embedding).item()
        print(f"📊 新硬件质心 vs 旧硬件临时质心相似度: {old_vs_new:.4f}")

    # 7. 自动备份原文件
    ts_str = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = f"{args.profile_path}.bak-{ts_str}"
    shutil.copy2(args.profile_path, backup_path)
    print(f"\n💾 已创建原始声纹库备份: {backup_path}")

    # 8. 严格按照 dict 结构写回，绝对不动 master_embedding
    updated_profile = {
        "master_embedding": master_clean.clone(),        # 绝不改动 Mac Clean 库
        "hardware_embedding": new_hardware_embedding,   # 仅替换板载硬件质心
    }
    torch.save(updated_profile, args.profile_path)
    print(f"🎉 成功更新声纹库: {args.profile_path}")

    # 9. 存后完整性校验
    verify_data = torch.load(args.profile_path)
    assert isinstance(verify_data, dict), "校验失败: 保存后不是 dict!"
    assert "master_embedding" in verify_data, "校验失败: master_embedding 缺失!"
    assert "hardware_embedding" in verify_data, "校验失败: hardware_embedding 缺失!"
    assert verify_data["master_embedding"].shape == torch.Size([192]), "校验失败: 维度不正确!"
    assert verify_data["hardware_embedding"].shape == torch.Size([192]), "校验失败: 维度不正确!"

    print("\n" + "=" * 70)
    print("🚀 【建库成功】双原型声纹库已生效！")
    print(f"  - master_embedding (Mac/iPhone 基准): 保持完整 (维度 192)")
    print(f"  - hardware_embedding (板载多样本均值): 更新完成 (共融合 {N} 条正样本)")
    print("=" * 70)


if __name__ == "__main__":
    main()
