import os
import io
import time
import asyncio
import threading
import aiohttp
import requests
import torch
import soundfile as sf
from urllib.parse import urlparse, parse_qs
from typing import Optional, Dict
from config.logger import setup_logging
from core.utils.cache.manager import cache_manager
from core.utils.cache.config import CacheType

TAG = __name__
logger = setup_logging()

# 全局单例模型与主声纹缓存，避免重复加载和多连接内存浪费
_local_campplus_model = None
_local_master_embedding = None
_local_hardware_embedding = None
_local_voiceprint_meta = {}
_local_model_lock = threading.Lock()

# 访客声纹库路径与全局缓存（轻量在线访客余弦分桶）
GUEST_PROFILE_PATH = "models/guest_voiceprints.pt"
_local_guest_embeddings = None
_last_master_spoken_time = 0.0
_guest_lock = threading.RLock()


def _load_guest_embeddings() -> dict:
    global _local_guest_embeddings
    if _local_guest_embeddings is not None:
        return _local_guest_embeddings
    with _guest_lock:
        if _local_guest_embeddings is None:
            if os.path.exists(GUEST_PROFILE_PATH):
                try:
                    _local_guest_embeddings = torch.load(GUEST_PROFILE_PATH)
                    logger.bind(tag=TAG).info(
                        f"已加载访客声纹库 [{GUEST_PROFILE_PATH}], 现有访客数: {len(_local_guest_embeddings)}"
                    )
                except Exception as e:
                    logger.bind(tag=TAG).error(f"加载访客声纹库失败: {e}")
                    _local_guest_embeddings = {}
            else:
                _local_guest_embeddings = {}
    return _local_guest_embeddings


def _save_guest_embeddings():
    with _guest_lock:
        try:
            os.makedirs(os.path.dirname(GUEST_PROFILE_PATH), exist_ok=True)
            torch.save(_local_guest_embeddings, GUEST_PROFILE_PATH)
        except Exception as e:
            logger.bind(tag=TAG).error(f"保存访客声纹库失败: {e}")


def _match_or_cluster_guest(emb_norm: torch.Tensor, duration: float, sim_master: float) -> str:
    """轻量级在线访客余弦分桶（耗时 < 0.1ms）"""
    global _last_master_spoken_time
    if emb_norm is None:
        return "未知说话人"

    # 防老大污染保护：若与老大相似度 >= 0.28，判定为疑似老大的低音/边缘音频，绝不新建访客桶
    if sim_master >= 0.28:
        return "旁人"

    guests = _load_guest_embeddings()
    today_str = time.strftime("%Y-%m-%d")

    # 1. 尝试与已有访客桶匹配（同人归并阈值优化为 0.45）
    best_gid = None
    best_sim = -1.0
    for gid, info in guests.items():
        centroid = info["centroid"]
        sim = torch.dot(centroid, emb_norm).item()
        if sim > best_sim:
            best_sim = sim
            best_gid = gid

    if best_gid and best_sim >= 0.45:
        # 命中已有访客桶，使用 EMA 平滑更新质心
        with _guest_lock:
            c_old = guests[best_gid]["centroid"]
            c_new = 0.85 * c_old + 0.15 * emb_norm
            guests[best_gid]["centroid"] = c_new / torch.norm(c_new)
            guests[best_gid]["hits"] = guests[best_gid].get("hits", 0) + 1
            guests[best_gid]["last_seen"] = today_str
        _save_guest_embeddings()
        logger.bind(tag=TAG).info(
            f"👤 [访客声纹归并] 命中【旁人#{best_gid}】(相似度: {best_sim:.4f} >= 0.45, 累计发言: {guests[best_gid]['hits']}次)"
        )
        return f"旁人#{best_gid}"

    # 2. 短于 1.5s 的句子只匹配已有桶，绝对不新建访客桶
    if duration < 1.5:
        logger.bind(tag=TAG).debug(
            f"短句 ({duration:.2f}s < 1.5s) 未匹配已有访客桶 (最高分 {best_sim:.4f} < 0.45)，不新建桶，判定为【旁人】"
        )
        return "旁人"

    # 3. 新建访客桶门槛：清晰有效长句 (duration >= 1.5s)、与现有访客 < 0.45、与老大 < 0.28
    if best_sim < 0.45 and sim_master < 0.28:
        now = time.time()
        # 防电视污染机制：3分钟内必须有老大发言（证明是真实社交现场，非电视独响）
        if now - _last_master_spoken_time <= 180.0:
            with _guest_lock:
                if len(guests) < 20:
                    existing_nums = [
                        int(k[1:]) for k in guests.keys() if k.startswith("G") and k[1:].isdigit()
                    ]
                    next_num = 1
                    while next_num in existing_nums:
                        next_num += 1
                    new_gid = f"G{next_num:02d}"
                    guests[new_gid] = {
                        "centroid": emb_norm.clone(),
                        "hits": 1,
                        "first_seen": today_str,
                        "last_seen": today_str,
                        "alias": "",
                    }
                    _save_guest_embeddings()
                    logger.bind(tag=TAG).info(
                        f"✨ [新建访客声纹桶] 分配【旁人#{new_gid}】(时长: {duration:.2f}s, 现有访客数: {len(guests)})"
                    )
                    return f"旁人#{new_gid}"
                else:
                    sorted_g = sorted(
                        guests.items(), key=lambda x: (x[1].get("last_seen", ""), x[1].get("hits", 0))
                    )
                    evict_gid = sorted_g[0][0]
                    del guests[evict_gid]
                    guests[evict_gid] = {
                        "centroid": emb_norm.clone(),
                        "hits": 1,
                        "first_seen": today_str,
                        "last_seen": today_str,
                        "alias": "",
                    }
                    _save_guest_embeddings()
                    logger.bind(tag=TAG).info(
                        f"✨ [访客桶淘汰轮替] 淘汰 {evict_gid} 并替换为新声纹 (时长: {duration:.2f}s)"
                    )
                    return f"旁人#{evict_gid}"
        else:
            logger.bind(tag=TAG).debug(
                f"🛡️ [防电视污染] 距离老大上次发言已过 {now - _last_master_spoken_time:.1f}s > 180s，不建立新访客桶"
            )

    # 3. 未命中且未达到新建门槛（短句或电视或模糊带），统一返回 "旁人"
    return "旁人"


def _run_campplus_safe(model, audio_data):
    """安全执行声纹特征提取"""
    return model.generate(input=audio_data)


def _save_voiceprint_profile(profile_path: str, master_emb, hw_emb, meta: dict) -> None:
    """在线迭代后原子持久化声纹库；首次覆盖前保留 .seed.bak 种子备份。"""
    try:
        path = profile_path if os.path.isabs(profile_path) else os.path.abspath(profile_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        seed_bak = path + ".seed.bak"
        if os.path.exists(path) and not os.path.exists(seed_bak):
            import shutil
            shutil.copy2(path, seed_bak)
        payload = {
            "master_embedding": master_emb.detach().cpu().float(),
            "hardware_embedding": (
                hw_emb.detach().cpu().float() if hw_emb is not None else None
            ),
        }
        payload.update(meta or {})
        tmp = path + ".tmp"
        torch.save(payload, tmp)
        os.replace(tmp, path)
        logger.bind(tag=TAG).info(
            f"💾 [声纹在线迭代] 已持久化更新声纹库: {path} "
            f"(online_updates={int((meta or {}).get('online_updates', 0))})"
        )
    except Exception as e:
        logger.bind(tag=TAG).warning(f"声纹库持久化失败(仅内存生效): {e}")


class VoiceprintProvider:
    """声纹识别服务提供者（支持远程 HTTP 与本地 CAM++ 模型）"""

    def __init__(self, config: dict):
        self.config = config
        self.provider_type = config.get("type", "remote")
        self.similarity_threshold = float(config.get("similarity_threshold", 0.65))
        self.speakers = config.get("speakers", [])
        self.speaker_map = self._parse_speakers()

        # 本地模式初始化 (CAM++)
        if self.provider_type == "local":
            self.is_local = True
            self.master_name = config.get("master_name", "老大")
            self.profile_path = config.get("profile_path", "models/master_voiceprint.pt")
            self.model_dir = config.get("model_dir", "models/campplus")

            global _local_campplus_model, _local_master_embedding, _local_hardware_embedding, _local_voiceprint_meta
            try:
                with _local_model_lock:
                    if _local_master_embedding is None:
                        if os.path.exists(self.profile_path):
                            emb_data = torch.load(self.profile_path)
                            if isinstance(emb_data, dict):
                                _local_voiceprint_meta = {
                                    k: v
                                    for k, v in emb_data.items()
                                    if k not in ("master_embedding", "hardware_embedding")
                                }
                                if "master_embedding" in emb_data:
                                    emb = emb_data["master_embedding"]
                                    if emb.dim() == 2:
                                        emb = emb.squeeze(0)
                                    _local_master_embedding = emb / torch.norm(emb)
                                if "hardware_embedding" in emb_data and emb_data["hardware_embedding"] is not None:
                                    hw = emb_data["hardware_embedding"]
                                    if hw.dim() == 2:
                                        hw = hw.squeeze(0)
                                    _local_hardware_embedding = hw / torch.norm(hw)
                                    logger.bind(tag=TAG).info(
                                        "成功加载板载硬件麦克风自适应声纹特征 (hardware_embedding)"
                                    )
                            else:
                                if emb_data.dim() == 2:
                                    emb_data = emb_data.squeeze(0)
                                _local_master_embedding = emb_data / torch.norm(emb_data)
                            logger.bind(tag=TAG).info(
                                f"成功加载本地老大声纹特征: {self.profile_path}"
                            )
                            if _local_voiceprint_meta:
                                logger.bind(tag=TAG).info(
                                    "声纹档案信息: seed={} , online_updates={} , last_update={}".format(
                                        _local_voiceprint_meta.get("seed", "manual"),
                                        _local_voiceprint_meta.get("online_updates", 0),
                                        _local_voiceprint_meta.get("last_update", "无"),
                                    )
                                )
                        else:
                            logger.bind(tag=TAG).error(
                                f"老大声纹文件不存在: {self.profile_path}"
                            )

                    if _local_campplus_model is None:
                        from funasr import AutoModel

                        model_path = self.model_dir
                        if not os.path.exists(model_path):
                            fallback_path = os.path.expanduser(
                                "~/.cache/modelscope/models/damo--speech_campplus_sv_zh-cn_16k-common/snapshots/master"
                            )
                            if os.path.exists(fallback_path):
                                model_path = fallback_path
                            else:
                                model_path = "damo/speech_campplus_sv_zh-cn_16k-common"

                        logger.bind(tag=TAG).info(f"正在加载本地 CAM++ 声纹模型: {model_path}...")
                        _local_campplus_model = AutoModel(
                            model=model_path, disable_update=True
                        )
                        logger.bind(tag=TAG).info("本地 CAM++ 声纹模型加载完成")

                if _local_master_embedding is not None and _local_campplus_model is not None:
                    self.enabled = True
                    logger.bind(tag=TAG).info(
                        f"本地声纹识别已就绪: 目标说话人=【{self.master_name}】, 相似度阈值={self.similarity_threshold}"
                    )
                else:
                    self.enabled = False
                    logger.bind(tag=TAG).error("本地声纹初始化未完成（缺少特征或模型）")
            except Exception as e:
                logger.bind(tag=TAG).error(f"本地声纹初始化异常: {e}")
                self.enabled = False
        else:
            # 远程模式初始化
            self.is_local = False
            self.original_url = config.get("url", "")
            self.api_url = None
            self.api_key = None
            self.speaker_ids = []

            if not self.original_url:
                logger.bind(tag=TAG).warning("声纹识别URL未配置，声纹识别将被禁用")
                self.enabled = False
            else:
                parsed_url = urlparse(self.original_url)
                base_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
                query_params = parse_qs(parsed_url.query)
                self.api_key = query_params.get("key", [""])[0]

                if not self.api_key:
                    logger.bind(tag=TAG).error("URL中未找到key参数，声纹识别将被禁用")
                    self.enabled = False
                else:
                    self.api_url = f"{base_url}/voiceprint/identify"
                    for speaker_str in self.speakers:
                        try:
                            parts = speaker_str.split(",", 2)
                            if len(parts) >= 1:
                                speaker_id = parts[0].strip()
                                self.speaker_ids.append(speaker_id)
                        except Exception:
                            continue

                    if not self.speaker_ids:
                        logger.bind(tag=TAG).warning(
                            "未配置有效的说话人，声纹识别将被禁用"
                        )
                        self.enabled = False
                    else:
                        if self._check_server_health():
                            self.enabled = True
                            logger.bind(tag=TAG).info(
                                f"声纹识别已启用: API={self.api_url}, 说话人={len(self.speaker_ids)}个, 相似度阈值={self.similarity_threshold}"
                            )
                        else:
                            self.enabled = False
                            logger.bind(tag=TAG).warning(
                                f"声纹识别服务器不可用，声纹识别已禁用: {self.api_url}"
                            )

    def _parse_speakers(self) -> Dict[str, Dict[str, str]]:
        """解析说话人配置"""
        speaker_map = {}
        for speaker_str in self.speakers:
            try:
                parts = speaker_str.split(",", 2)
                if len(parts) >= 2:
                    speaker_id, name = parts[0].strip(), parts[1].strip()
                    desc = parts[2].strip() if len(parts) >= 3 else ""
                    speaker_map[speaker_id] = {"name": name, "description": desc}
            except Exception as e:
                logger.bind(tag=TAG).warning(f"解析说话人配置失败: {speaker_str}, 错误: {e}")
        return speaker_map

    def _check_server_health(self) -> bool:
        """检查声纹识别服务器健康状态"""
        if not self.api_url or not self.api_key:
            return False

        cache_key = f"{self.api_url}:{self.api_key}"
        cached_result = cache_manager.get(CacheType.VOICEPRINT_HEALTH, cache_key)
        if cached_result is not None:
            return cached_result

        try:
            parsed_url = urlparse(self.api_url)
            health_url = f"{parsed_url.scheme}://{parsed_url.netloc}/voiceprint/health?key={self.api_key}"
            response = requests.get(health_url, timeout=3)
            if response.status_code == 200:
                result = response.json()
                is_healthy = result.get("status") == "healthy"
            else:
                is_healthy = False
        except Exception:
            is_healthy = False

        cache_manager.set(CacheType.VOICEPRINT_HEALTH, cache_key, is_healthy)
        return is_healthy

    async def identify_speaker(
        self, audio_data: bytes, session_id: str
    ) -> Optional[str]:
        """识别说话人"""
        if not self.enabled:
            return None

        if self.is_local:
            return await self._identify_speaker_local(audio_data)
        else:
            return await self._identify_speaker_remote(audio_data, session_id)

    async def _identify_speaker_local(self, audio_data: bytes) -> Optional[str]:
        """使用本地 CAM++ 提取声纹并比对 master_embedding"""
        start_time = time.monotonic()
        try:
            def _extract_and_match():
                data, sr = sf.read(io.BytesIO(audio_data))
                if data.ndim > 1:
                    data = data.mean(axis=1)

                # 采样率检查与重采样防护（CAM++ 严格要求 16000Hz 输入，严禁未重采样直接送入）
                if sr != 16000:
                    logger.bind(tag=TAG).warning(f"本地声纹输入采样率 {sr}Hz != 16000Hz，自动重采样到 16000Hz")
                    import torchaudio
                    tensor_data = torch.from_numpy(data).float()
                    resampler = torchaudio.transforms.Resample(orig_freq=sr, new_freq=16000)
                    tensor_data = resampler(tensor_data)
                    data = tensor_data.numpy()
                    sr = 16000
                assert sr == 16000, f"CAM++ 输入采样率必须为 16000Hz，当前为 {sr}Hz"

                duration = len(data) / float(sr)

                # 现场真实链路音频自动采集（运行时完全一致：16k + AEC + Opus 解码）
                collect_dir = os.environ.get("COLLECT_AUDIO_DIR")
                if collect_dir and len(data) >= 16000:
                    try:
                        os.makedirs(collect_dir, exist_ok=True)
                        ts = int(time.time() * 1000)
                        wav_path = os.path.join(collect_dir, f"{ts}_{duration:.1f}s.wav")
                        with open(wav_path, "wb") as f:
                            f.write(audio_data)
                        logger.bind(tag=TAG).info(
                            f"🎙️ [现场链路采集] 保存现场音频: {wav_path} (时长: {duration:.2f}s)"
                        )
                    except Exception as e_col:
                        logger.bind(tag=TAG).warning(f"现场链路采集保存失败: {e_col}")

                if len(data) < 3200:
                    return None, duration, None, -1.0, -1.0

                # 音频波形峰值归一化 (防低音量/远距离导致特征坍缩)
                import numpy as np
                max_val = np.max(np.abs(data))
                if max_val > 1e-4:
                    data = (data / max_val * 0.95).astype(np.float32)

                res = _local_campplus_model.generate(input=data)
                if not res or "spk_embedding" not in res[0]:
                    return None, duration, None, -1.0, -1.0

                emb = torch.tensor(res[0]["spk_embedding"]).float()
                if emb.dim() == 2:
                    emb = emb.squeeze(0)
                emb_norm = emb / torch.norm(emb)

                sim_clean = torch.dot(_local_master_embedding, emb_norm).item()
                sim_hardware = (
                    torch.dot(_local_hardware_embedding, emb_norm).item()
                    if _local_hardware_embedding is not None
                    else -1.0
                )
                sim = max(sim_clean, sim_hardware)
                return sim, duration, emb_norm, sim_clean, sim_hardware

            sim, duration, emb_norm, sim_clean, sim_hardware = await asyncio.to_thread(_extract_and_match)
            elapsed = time.monotonic() - start_time

            if sim is None:
                logger.bind(tag=TAG).debug(
                    f"音频片段过短 ({duration:.2f}s)，无法提取有效声纹 (耗时: {elapsed:.3f}s)"
                )
                return "未知说话人"

            # 动态门槛补偿机制：
            # 1. 短句 / 语速快补偿: CAM++ 在帧数偏少时余弦分降低，时长 < 2.0s 补偿 0.03
            # 2. 连续会话上下文补偿: 20s 内老大刚说过话，当前处于连续交互中，补偿 0.03
            eff_threshold = self.similarity_threshold
            if duration < 2.0:
                eff_threshold -= 0.03
            global _last_master_spoken_time
            if time.time() - _last_master_spoken_time <= 20.0:
                eff_threshold -= 0.03
            eff_threshold = max(0.29, eff_threshold)

            logger.bind(tag=TAG).info(
                f"🎯 [声纹比对] 时长: {duration:.2f}s, 综合相似度: {sim:.4f} (基准: {self.similarity_threshold}, 动态门槛: {eff_threshold:.2f}, Clean分: {sim_clean:.4f}, 硬件分: {sim_hardware:.4f})"
            )

            if sim >= eff_threshold:
                _last_master_spoken_time = time.time()
                # 高置信度在线自适应：硬件声纹 EMA 0.95:0.05；主质心更慢 EMA 0.97:0.03 并持久化，
                # 让阿美在和已验证用户的日常对话中迭代声纹（越聊越贴合），重启后不丢失。
                global _local_hardware_embedding, _local_master_embedding, _local_voiceprint_meta
                adapt_threshold = max(0.52, self.similarity_threshold + 0.05)
                profile_updated = False
                with _local_model_lock:
                    _local_voiceprint_meta["online_accepts"] = int(
                        _local_voiceprint_meta.get("online_accepts", 0)
                    ) + 1
                    # Short or borderline matches may speak but cannot seed or drift either centroid.
                    if duration >= 1.2 and sim >= adapt_threshold and _local_master_embedding is not None:
                        if _local_hardware_embedding is None:
                            _local_hardware_embedding = emb_norm.clone()
                        else:
                            hw_new = 0.95 * _local_hardware_embedding + 0.05 * emb_norm
                            _local_hardware_embedding = hw_new / torch.norm(hw_new)
                        m_new = 0.97 * _local_master_embedding + 0.03 * emb_norm
                        _local_master_embedding = m_new / torch.norm(m_new)
                        _local_voiceprint_meta["online_updates"] = int(
                            _local_voiceprint_meta.get("online_updates", 0)
                        ) + 1
                        _local_voiceprint_meta["last_similarity"] = round(float(sim), 4)
                        _local_voiceprint_meta["last_update"] = time.strftime(
                            "%Y-%m-%d %H:%M:%S"
                        )
                        profile_updated = True
                    if profile_updated:
                        _save_voiceprint_profile(
                            self.profile_path,
                            _local_master_embedding,
                            _local_hardware_embedding,
                            _local_voiceprint_meta,
                        )
                logger.bind(tag=TAG).info(
                    f"✅ 声纹确认为【{self.master_name}】本人 (相似度: {sim:.4f} >= 门槛 {eff_threshold:.2f})"
                    + (f" | 已在线迭代（第 {_local_voiceprint_meta.get('online_updates', 0)} 次）" if profile_updated else "")
                )
                return self.master_name
            else:
                # 保护机制：若相似度已达到 0.28，判定为疑似老大的轻微低音/边缘音频，绝不新建访客桶污染
                guest_tag = _match_or_cluster_guest(emb_norm, duration, sim)
                logger.bind(tag=TAG).info(
                    f"⛔ 声纹不匹配: 相似度 {sim:.4f} < 门槛 {eff_threshold:.2f}，判定为【{guest_tag}】"
                )
                return guest_tag

        except Exception as e:
            elapsed = time.monotonic() - start_time
            logger.bind(tag=TAG).error(f"本地声纹识别失败 ({elapsed:.3f}s): {e}")
            return None

    async def _identify_speaker_remote(
        self, audio_data: bytes, session_id: str
    ) -> Optional[str]:
        """使用远程声纹识别服务"""
        if not self.api_url or not self.api_key:
            return None

        try:
            api_start_time = time.monotonic()
            headers = {
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            }
            data = aiohttp.FormData()
            data.add_field("speaker_ids", ",".join(self.speaker_ids))
            data.add_field(
                "file", audio_data, filename="audio.wav", content_type="audio/wav"
            )

            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    self.api_url, headers=headers, data=data
                ) as response:
                    if response.status == 200:
                        result = await response.json()
                        speaker_id = result.get("speaker_id")
                        score = result.get("score", 0)
                        total_elapsed_time = time.monotonic() - api_start_time

                        logger.bind(tag=TAG).info(
                            f"声纹识别耗时: {total_elapsed_time:.3f}s"
                        )
                        if score < self.similarity_threshold:
                            logger.bind(tag=TAG).warning(
                                f"声纹识别相似度{score:.3f}低于阈值{self.similarity_threshold}"
                            )
                            return "未知说话人"

                        if speaker_id and speaker_id in self.speaker_map:
                            result_name = self.speaker_map[speaker_id]["name"]
                            logger.bind(tag=TAG).info(
                                f"声纹识别成功: {result_name} (相似度: {score:.3f})"
                            )
                            return result_name
                        else:
                            return "未知说话人"
                    else:
                        logger.bind(tag=TAG).error(
                            f"声纹识别API错误: HTTP {response.status}"
                        )
                        return None
        except Exception as e:
            logger.bind(tag=TAG).error(f"远程声纹识别失败: {e}")
            return None


def get_guest_profile(guest_tag: str) -> Optional[dict]:
    """获取指定访客的声纹熟悉度档案（基于日期跨度与累计发言次数）"""
    if not guest_tag:
        return None
    gid = guest_tag
    if "#" in gid:
        gid = gid.split("#")[-1].strip()
    elif gid.startswith("旁人"):
        gid = gid.replace("旁人", "").strip()

    guests = _load_guest_embeddings()
    if gid in guests:
        info = guests[gid]
        hits = info.get("hits", 1)
        first_seen = info.get("first_seen", "")
        last_seen = info.get("last_seen", "")
        alias = info.get("alias", "")

        is_cross_day = bool(first_seen and last_seen and first_seen != last_seen)
        if hits >= 10 or bool(alias):
            level = "高频常客"
        elif hits >= 3 or is_cross_day:
            level = "半熟相识"
        else:
            level = "初见生客"

        return {
            "gid": gid,
            "hits": hits,
            "first_seen": first_seen,
            "last_seen": last_seen,
            "alias": alias,
            "level": level,
        }
    return None


def format_guest_label(guest_tag: Optional[str]) -> str:
    """将旁人标签扩展为带声纹熟悉度档案的完整标签，供 LLM 每轮实时感知且不破坏 System Prefix Cache"""
    base = (guest_tag or "旁人").strip()
    profile = get_guest_profile(base)
    if not profile:
        return base
    alias_part = f"，备注：{profile['alias']}" if profile.get("alias") else ""
    return (
        f"{base}｜{profile['level']}"
        f"（首次：{profile['first_seen']}，最近：{profile['last_seen']}，累计发言：{profile['hits']}次{alias_part}）"
    )


