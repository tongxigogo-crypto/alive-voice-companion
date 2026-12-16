import openai
import json
from config.logger import setup_logging
from core.utils.util import check_model_key
from core.providers.vllm.base import VLLMProviderBase

TAG = __name__
logger = setup_logging()


class VLLMProvider(VLLMProviderBase):
    def __init__(self, config):
        self.model_name = config.get("model_name")
        self.api_key = config.get("api_key")
        if "base_url" in config:
            self.base_url = config.get("base_url")
        else:
            self.base_url = config.get("url")

        param_defaults = {
            "max_tokens": (500, int),
            "temperature": (0.7, lambda x: round(float(x), 1)),
            "top_p": (1.0, lambda x: round(float(x), 1)),
        }

        for param, (default, converter) in param_defaults.items():
            value = config.get(param)
            try:
                setattr(
                    self,
                    param,
                    converter(value) if value not in (None, "") else default,
                )
            except (ValueError, TypeError):
                setattr(self, param, default)

        model_key_msg = check_model_key("VLLM", self.api_key)
        if model_key_msg:
            logger.bind(tag=TAG).error(model_key_msg)

        # 安全处理 api_key：防止包含中文占位符导致 httpx 编码崩溃
        safe_key = self.api_key or ""
        try:
            safe_key.encode("ascii")
        except (UnicodeEncodeError, AttributeError):
            safe_key = "invalid_placeholder_key"

        self.client = openai.OpenAI(api_key=safe_key, base_url=self.base_url)

    def response(self, question, base64_image):
        if not self.api_key or "你的" in str(self.api_key) or not getattr(self.api_key, "isascii", lambda: False)():
            msg = "摄像头拍照成功，但视觉大模型(VLLM) API Key 尚未设置有效密钥，暂无法识别画面。"
            logger.bind(tag=TAG).warning(msg)
            return msg

        question = question + "(请使用中文回复)"
        try:
            messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": question},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/jpeg;base64,{base64_image}"
                            },
                        },
                    ],
                }
            ]

            response = self.client.chat.completions.create(
                model=self.model_name, messages=messages, stream=False
            )

            return response.choices[0].message.content

        except Exception as e:
            logger.bind(tag=TAG).error(f"Error in response generation: {e}")
            return f"摄像头已拍摄图片，但视觉大模型分析异常: {e}"
