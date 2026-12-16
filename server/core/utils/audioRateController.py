import time
import asyncio
from collections import deque
from typing import Optional, Dict
from config.logger import setup_logging

TAG = __name__
logger = setup_logging()


class AudioRateController:
    """
    音频速率控制器 - 按照60ms帧时长精确控制音频发送
    解决高并发下的时间累积误差问题
    """

    def __init__(self, frame_duration=60, send_delay=0):
        """
        Args:
            frame_duration: 单个音频帧时长（毫秒），默认60ms
            send_delay: 自定义发送间隔（毫秒）。
                        0 = 按 frame_duration 节奏发；
                        >0 = 按 send_delay 节奏发（主线程不入队延迟，无预缓冲）
        """
        # 流控间隔（毫秒）：send_delay > 0 时用配置值，否则用 frame_duration
        self.interval_ms = send_delay if send_delay > 0 else frame_duration
        self.queue = deque()
        self.play_position = 0  # 虚拟播放位置（毫秒）
        self.start_timestamp = None  # 开始时间戳（只读，不修改）
        self.pending_send_task = None
        self.logger = logger
        self.queue_empty_event = asyncio.Event()  # 队列清空事件
        self.queue_empty_event.set()  # 初始为空状态
        self.queue_has_data_event = asyncio.Event()  # 队列数据事件
        self._last_queue_empty_time = 0  # 上次队列清空的时间（秒）
        self._sentence_events: Dict[str, asyncio.Event] = {}  # 句级完成事件字典
        self._epoch = 0  # 发送循环代次计数器，用于代次隔离
        self._sentence_epochs: Dict[str, int] = {}  # 句级所属代次字典
        self._current_sending_sid: Optional[str] = None  # 当前在途发送音频帧的句级ID

    def reset(self):
        """重置控制器状态"""
        self._epoch += 1
        if self.pending_send_task and not self.pending_send_task.done():
            self.pending_send_task.cancel()
            # 取消任务后，任务会在下次事件循环时清理，无需阻塞等待

        self.queue.clear()
        self.play_position = 0
        self.start_timestamp = None  # 由首个音频包设置
        self._last_queue_empty_time = 0  # 重置时间
        self._current_sending_sid = None
        # 相关事件处理
        self.queue_empty_event.set()
        self.queue_has_data_event.clear()
        for ev in self._sentence_events.values():
            ev.set()
        self._sentence_events.clear()
        self._sentence_epochs.clear()

    def add_audio(self, opus_packet, sentence_id=None):
        """添加音频包到队列"""
        # 如果队列之前为空，需要调整时间戳以保持播放时间连续
        # 这样工具调用等待期间，新加入的音频不会提前播放
        # 如果间隔很短（<1帧），说明是正常的流式传输，不需要重置
        if len(self.queue) == 0 and self.play_position > 0:
            elapsed_since_empty = (time.monotonic() - self._last_queue_empty_time) * 1000
            # 只有间隔超过1帧时长，才认为是真正的"暂停恢复"
            if elapsed_since_empty >= self.interval_ms:
                self.start_timestamp = time.monotonic() - (self.play_position / 1000)
                self.logger.bind(tag=TAG).debug(
                    f"队列从空恢复，重置时间戳，当前播放位置: {self.play_position}ms，间隔: {elapsed_since_empty:.0f}ms"
                )

        if sentence_id:
            self._sentence_epochs[sentence_id] = self._epoch
            if sentence_id not in self._sentence_events:
                self._sentence_events[sentence_id] = asyncio.Event()
            else:
                self._sentence_events[sentence_id].clear()

        self.queue.append(("audio", opus_packet, sentence_id))
        # 相关事件处理
        self.queue_empty_event.clear()
        self.queue_has_data_event.set()

    def _has_sentence_frames(self, sentence_id: str) -> bool:
        """检查指定句子是否仍有排队帧或在途发送帧"""
        if not sentence_id:
            return False
        if self._current_sending_sid == sentence_id:
            return True
        return any(
            item[0] == "audio" and len(item) >= 3 and item[2] == sentence_id
            for item in self.queue
        )

    def add_message(self, message_callback):
        """
        添加消息到队列（立即发送，不占用播放时间）

        Args:
            message_callback: 消息发送回调函数 async def()
        """
        if len(self.queue) == 0 and self.play_position > 0:
            elapsed_since_empty = (time.monotonic() - self._last_queue_empty_time) * 1000
            if elapsed_since_empty >= self.interval_ms:
                self.start_timestamp = time.monotonic() - (self.play_position / 1000)
                self.logger.bind(tag=TAG).debug(
                    f"队列从空恢复，重置时间戳，当前播放位置: {self.play_position}ms，间隔: {elapsed_since_empty:.0f}ms"
                )

        self.queue.append(("message", message_callback))
        # 相关事件处理
        self.queue_empty_event.clear()
        self.queue_has_data_event.set()

    def _get_elapsed_ms(self):
        """获取已经过的时间（毫秒）"""
        if self.start_timestamp is None:
            return 0
        return (time.monotonic() - self.start_timestamp) * 1000

    async def check_queue(self, send_audio_callback, epoch: Optional[int] = None):
        """
        检查队列并按时发送音频/消息

        Args:
            send_audio_callback: 发送音频的回调函数 async def(opus_packet)
            epoch: 发送任务代次，若代次失配则及时退出
        """
        while self.queue:
            if epoch is not None and self._epoch != epoch:
                break

            item = self.queue[0]
            item_type = item[0]

            if item_type == "message":
                # 消息类型：立即发送，不占用播放时间
                _, message_callback = item
                self.queue.popleft()
                try:
                    await message_callback()
                except Exception as e:
                    self.logger.bind(tag=TAG).error(f"发送消息失败: {e}")
                    raise

            elif item_type == "audio":
                if self.start_timestamp is None:
                    self.start_timestamp = time.monotonic()

                if len(item) >= 3:
                    _, opus_packet, packet_sid = item
                else:
                    _, opus_packet = item
                    packet_sid = None

                # 循环等待直到时间到达
                while True:
                    # 计算时间差
                    elapsed_ms = self._get_elapsed_ms()
                    output_ms = self.play_position

                    if elapsed_ms < output_ms:
                        # 还不到发送时间，计算等待时长
                        wait_ms = output_ms - elapsed_ms

                        # 等待后继续检查（允许被中断）
                        try:
                            await asyncio.sleep(min(wait_ms / 1000, 0.05))
                        except asyncio.CancelledError:
                            self.logger.bind(tag=TAG).debug("音频发送任务被取消")
                            raise
                        # 等待结束后重新检查时间（循环回到 while True）
                    else:
                        # 时间已到，跳出等待循环
                        break

                # 关键防护：如果在等待期间发生了 cancel_sentence、stop_sending 或 reset，
                # 队列可能已被清理或首帧已被修改，绝不能盲目 popleft() 导致下一句丢帧或抛出 IndexError
                if not self.queue or self.queue[0] is not item:
                    continue

                if epoch is not None and self._epoch != epoch:
                    break

                # 时间已到，从队列移除并记录在途发送状态
                self.queue.popleft()
                self.play_position += self.interval_ms
                self._current_sending_sid = packet_sid
                try:
                    if packet_sid is not None:
                        try:
                            await send_audio_callback(opus_packet, packet_sid)
                        except TypeError:
                            await send_audio_callback(opus_packet)
                    else:
                        await send_audio_callback(opus_packet)
                except Exception as e:
                    self.logger.bind(tag=TAG).error(f"发送音频失败: {e}")
                    raise
                finally:
                    self._current_sending_sid = None
                    if packet_sid and packet_sid in self._sentence_events:
                        # 正常完成必须同时确认该句的排队帧和在途发送均已结束
                        if not self._has_sentence_frames(packet_sid):
                            self._sentence_events[packet_sid].set()

        # 仅在当前代次且队列完全清空且无在途帧时更新全局事件
        if epoch is None or self._epoch == epoch:
            if len(self.queue) == 0 and self._current_sending_sid is None:
                self.queue_empty_event.set()
                self.queue_has_data_event.clear()
                self._last_queue_empty_time = time.monotonic()  # 记录队列清空时间
                target_epoch = epoch if epoch is not None else self._epoch
                for sid, ev in list(self._sentence_events.items()):
                    if self._sentence_epochs.get(sid, target_epoch) == target_epoch:
                        if not self._has_sentence_frames(sid):
                            ev.set()

    def start_sending(self, send_audio_callback):
        """
        启动异步发送任务

        Args:
            send_audio_callback: 发送音频的回调函数

        Returns:
            asyncio.Task: 发送任务
        """
        if self.pending_send_task and not self.pending_send_task.done():
            self.pending_send_task.cancel()

        self._epoch += 1
        my_epoch = self._epoch

        # 将当前队列中待发的现有句子所属代次更新为新代次，由新发送器接管并在取消时正确收尾
        for item in self.queue:
            if item[0] == "audio" and len(item) >= 3 and item[2]:
                self._sentence_epochs[item[2]] = my_epoch

        async def _send_loop():
            try:
                while True:
                    # 等待队列数据事件，不轮询等待占用CPU
                    await self.queue_has_data_event.wait()
                    if self._epoch != my_epoch:
                        break

                    await self.check_queue(send_audio_callback, epoch=my_epoch)
            except asyncio.CancelledError:
                self.logger.bind(tag=TAG).debug("音频发送循环已停止")
            except Exception as e:
                self.logger.bind(tag=TAG).error(f"音频发送循环异常: {e}")
            finally:
                # 仅当自己是当前活跃代次时，才置位全局排空事件
                if self._epoch == my_epoch:
                    if len(self.queue) == 0 and self._current_sending_sid is None:
                        self.queue_empty_event.set()
                # 迟到收尾：旧发送器只清理自己所属代次的事件，绝不能误置位新代次句级事件
                for sid, ev in list(self._sentence_events.items()):
                    if self._sentence_epochs.get(sid) == my_epoch:
                        ev.set()

        self.pending_send_task = asyncio.create_task(_send_loop())
        return self.pending_send_task

    def cancel_sentence(self, sentence_id: str):
        """
        取消指定句子的待发音频帧，清理余帧并更新排空事件，保留其他回合数据与发送任务
        """
        if not sentence_id:
            return

        remaining = deque()
        removed_count = 0
        for item in self.queue:
            if item[0] == "audio" and len(item) >= 3 and item[2] == sentence_id:
                removed_count += 1
            else:
                remaining.append(item)
        self.queue = remaining

        if removed_count > 0:
            self.logger.bind(tag=TAG).debug(f"已清理句子 {sentence_id} 的余帧 ({removed_count} 帧)")

        # 取消与完成分开处理：取消时唤醒该句子的等待者
        if sentence_id in self._sentence_events:
            self._sentence_events[sentence_id].set()

        # 若队列已全空且无在途发送，设置排空事件与清除有数据事件（后台发送任务休眠待命，不取消杀死发送任务）
        if len(self.queue) == 0 and self._current_sending_sid is None:
            self.queue_empty_event.set()
            self.queue_has_data_event.clear()
            self._last_queue_empty_time = time.monotonic()

    async def wait_for_sentence(self, sentence_id: str, timeout: Optional[float] = None):
        """等待指定句子的所有音频帧发送完成或被清理（确认排队帧和在途发送均已结束）"""
        if not sentence_id:
            await self.queue_empty_event.wait()
            return

        if sentence_id in self._sentence_events:
            event = self._sentence_events[sentence_id]
        else:
            if not self._has_sentence_frames(sentence_id):
                return
            event = asyncio.Event()
            self._sentence_events[sentence_id] = event
            self._sentence_epochs[sentence_id] = self._epoch

        if timeout is not None:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        else:
            await event.wait()

    def stop_sending(self, sentence_id: Optional[str] = None):
        """停止发送任务。
        若指定 sentence_id，则执行句级取消：仅清理该句余帧、更新排空事件并唤醒等待者，保留其他回合数据；
        若未指定 sentence_id，则清理所有余帧并设置排空事件，取消发送任务，防止等待者永久挂起。
        """
        if sentence_id is not None:
            self.cancel_sentence(sentence_id)
            return

        self._epoch += 1
        if self.pending_send_task and not self.pending_send_task.done():
            self.pending_send_task.cancel()
            self.logger.bind(tag=TAG).debug("已取消音频发送任务")

        self.queue.clear()
        self._current_sending_sid = None
        self.queue_empty_event.set()
        self.queue_has_data_event.clear()
        self._last_queue_empty_time = time.monotonic()

        for ev in self._sentence_events.values():
            ev.set()
