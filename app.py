# -*- coding: utf-8 -*-
import base64
import io
import json
import os
import random
import time
import uuid
from pathlib import Path

import gradio as gr
import requests
from dotenv import load_dotenv
from local_infer_service import LocalInferService
from loguru import logger
from pydub import AudioSegment
from scipy.io import wavfile
from tab_uniaudio_demo import MingOmniTTSDemoTab


def _patch_gradio_client_bool_schema():
    """兼容 gradio_client 在 bool schema（additionalProperties: true）上的解析问题。"""
    try:
        import gradio_client.utils as client_utils

        original = client_utils._json_schema_to_python_type

        def patched(schema, defs=None):
            if isinstance(schema, bool):
                # JSON Schema 允许 additionalProperties: true/false
                return "dict" if schema else "None"
            return original(schema, defs)

        if not getattr(client_utils, "_bool_schema_patch_applied", False):
            client_utils._json_schema_to_python_type = patched
            client_utils._bool_schema_patch_applied = True
    except Exception as e:
        logger.warning(f"Failed to patch gradio_client bool schema parser: {e}")

# 加载 .secret 文件中的环境变量
load_dotenv(dotenv_path=".secret")
_patch_gradio_client_bool_schema()

blank_rate, blank_audio_data = wavfile.read("./audio/blank.wav")


# 模型服务类 ===========================================================
class SpeechService:
    def __init__(self):
        self.dump_reqs = os.environ.get("DUMP_REQS", "false").lower() == "true"
        self.sample_rate = 16000
        worktree_root = Path(__file__).resolve().parent
        self.local_infer = LocalInferService(models_root=str(worktree_root / "models"), lazy_load=True)

        ok, msg = self.local_infer.validate_models()
        if ok:
            logger.info("SpeechService initialized in local inference mode.")
        else:
            logger.warning(f"SpeechService initialized but local models not ready: {msg}")

    def _call_webgw_api(
        self, call_name: str, call_args: dict, api_project: str = "251220-ming-uniaudio"
    ) -> dict:
        """
        Calls the central WebGW proxy API and transforms the response to match the intranet format.
        """
        if not self.WEB_GW_API_URL or not self.WEB_GW_API_KEY or not self.WEB_GW_APP_ID:
            error_msg = "WebGW API URL, Key, or App ID is not configured in .secret file."
            logger.error(error_msg)
            return {"success": False, "errorMessage": error_msg}

        api_url = self.WEB_GW_API_URL
        request_body = {
            "api_key": self.WEB_GW_API_KEY,
            "api_project": api_project,
            "call_name": call_name,
            "call_token": "token",  # Placeholder
            "call_args": call_args,
        }
        headers = {
            "Content-Type": "application/json",
            "x-webgw-appid": self.WEB_GW_APP_ID,
            "x-webgw-version": "2.0",
        }

        try:
            if self.dump_reqs:
                try:
                    payload_str = json.dumps(request_body, indent=2, ensure_ascii=False)
                    log_message = (
                        f"---- DUMP_REQS (WebGW): Start Request ----\n"
                        f"URL         : {api_url}\n"
                        f"Headers     : {json.dumps(headers, indent=2)}\n"
                        # payload_str may be large, consider truncating if necessary (4KB)
                        f"Payload     : {payload_str[:4096]}{'... [truncated]' if len(payload_str) > 4096 else ''}\n"
                        f"---- DUMP_REQS (WebGW): End Request ----"
                    )
                    logger.info(log_message)
                except Exception as e:
                    logger.warning(
                        f"DUMP_REQS: Failed to serialize WebGW request data for logging: {e}"
                    )

            response = requests.post(api_url, headers=headers, json=request_body, timeout=20)
            response.raise_for_status()

            response_data = response.json()

            # response_data may be large, consider truncating if necessary (4KB)
            logger.info(
                f"WebGW API response data: {json.dumps(response_data, indent=2)[:4096]}{'... [truncated]' if len(json.dumps(response_data)) > 4096 else ''}"
            )

            # response headers
            resp_headers = response.headers
            logger.info(f"WebGW API response headers: {resp_headers}")

            # Transform the WebGW response to mimic the intranet response structure.
            if response_data.get("success"):
                result_obj = response_data.get("resultObj", {})
                inner_result_str = result_obj.get("result", "{}")  # Default to empty JSON string
                return {
                    "success": True,
                    "resultMap": {"result": inner_result_str},
                    "errorMessage": result_obj.get("result_message", ""),
                }
            else:
                # Handle WebGW level errors or model errors proxied through WebGW
                trace_msg = response_data.get("traceMsg")
                error_msg = trace_msg or response_data.get(
                    "errorMessage", "Unknown WebGW API error"
                )
                logger.error(f"WebGW API call failed: {error_msg}")
                return {"success": False, "errorMessage": error_msg}

        except requests.exceptions.RequestException as e:
            logger.error(f"WebGW API request failed: {e}")
            return {"success": False, "errorMessage": f"API request failed: {e}"}
        except json.JSONDecodeError as e:
            logger.error(
                f"Failed to decode WebGW API response JSON: {e}, Response content: {response.text}"
            )
            return {"success": False, "errorMessage": f"Failed to decode API response JSON: {e}"}

    def _preprocess_audio(self, audio_path: str) -> str:
        """
        Conditionally converts an audio file to a 16kHz, single-channel WAV file using pydub.
        Only processes files identified as microphone recordings (e.g., 'audio.wav').
        Returns the path to the converted file, or original path if not processed, or None on failure.
        """
        if not audio_path or not os.path.exists(audio_path):
            logger.error(f"Audio file not found or path is empty: {audio_path}")
            return None

        # Heuristic: Only process if it's a generic recording filename.
        # Assuming 'audio.wav' is the default name for microphone recordings from Gradio.
        if os.path.basename(audio_path) == "audio.wav":
            try:
                logger.info(
                    f"Detected microphone recording: {audio_path}. Starting preprocessing..."
                )
                audio = AudioSegment.from_file(audio_path)

                audio = audio.set_frame_rate(16000).set_channels(1)

                # Export to a new file in the same directory (or a temp one if preferred)
                # Using a distinct name to avoid overwriting original if it's not a temp file
                output_path = f"{os.path.splitext(audio_path)[0]}_16k_mono.wav"
                audio.export(output_path, format="wav")

                logger.info(f"Successfully preprocessed microphone recording to: {output_path}")
                return output_path
            except Exception as e:
                logger.error(f"Failed to preprocess microphone recording '{audio_path}': {e}")
                return None
        else:
            logger.info(
                f"Detected uploaded file: {audio_path}. Skipping preprocessing as per user instruction."
            )
            return audio_path

    def _submit_tts_task(self, payload: dict) -> dict:
        """
        Submits the TTS task to the async endpoint.
        Returns the initial response which should contain the task_id.
        """
        return self._call_webgw_api(call_name="call-non-edit-model", call_args=payload)

    def _poll_tts_result(self, task_id: str) -> dict:
        """Polls the TTS task result."""
        payload = {"task_id": task_id}
        return self._call_webgw_api(call_name="call-non-edit-model", call_args=payload)

    def _submit_edit_task(self, payload: dict) -> dict:
        """
        Submits the Edit task to the async endpoint.
        Returns the initial response which should contain the task_id.
        """
        return self._call_webgw_api(call_name="call-edit-model", call_args=payload)

    def _poll_edit_result(self, task_id: str) -> dict:
        """Polls the Edit task result."""
        payload = {"task_id": task_id}
        return self._call_webgw_api(call_name="call-edit-model", call_args=payload)

    def tts_start_task(self, text: str, prompt_wav_path: str, prompt_text: str | None = None) -> str:
        return self.local_infer.start_tts(text=text, prompt_wav_path=prompt_wav_path, prompt_text=prompt_text)

    def tts_check_task(self, task_id: str) -> (str, tuple or None):
        return self.local_infer.check_tts(task_id)

    def asr_start_task(self, audio_path: str) -> str:
        processed_path = self._preprocess_audio(audio_path)
        if not processed_path:
            return "错误: 音频预处理失败"
        return self.local_infer.start_asr(processed_path)

    def asr_check_task(self, task_id: str) -> (str, str or None):
        return self.local_infer.check_asr(task_id)

    def edit_start_task(self, audio_path: str, instruction_text: str) -> str:
        processed_path = self._preprocess_audio(audio_path)
        if not processed_path:
            return "错误: 音频预处理失败"
        return self.local_infer.start_edit(processed_path, instruction_text)

    def edit_check_task(self, task_id: str) -> (str, str or None, tuple or None):
        return self.local_infer.check_edit(task_id)

    # Instruct Model Methods ===========================================
    def submit_instruct_task(self, payload: dict) -> str:
        """提交可控TTS任务（本地推理）"""
        local_payload = dict(payload)
        prompt_audio = local_payload.get("prompt_audio")
        if prompt_audio and os.path.isfile(prompt_audio):
            processed_path = self._preprocess_audio(prompt_audio)
            if not processed_path:
                return "错误: 音频文件处理失败"
            local_payload["prompt_audio"] = processed_path

        return self.local_infer.start_instruct(local_payload)

    def poll_instruct_task(self, task_id: str) -> (str, tuple or None):
        """轮询可控TTS任务结果（本地推理）"""
        return self.local_infer.check_instruct(task_id)

# Gradio界面构建 =======================================================
class GradioInterface:
    def __init__(self, speech_service: SpeechService):
        self.service = speech_service

        # 初始化 UniAudio 综合演示 Tab（本地推理）
        self.uniaudio_demo_tab = MingOmniTTSDemoTab(local_service=self.service.local_infer)

        self.custom_css = """
            .equal-height-group {
                height: 100%;
                min-height: 400px;          /* 最小高度 */
                border: 1px solid #e0e0e0;  /* 扁平化边框 */
                border-radius: 4px;         /* 轻微圆角 */
                padding: 16px;
                background-color: transparent; /* 适配深色模式 */
                box-shadow: none;           /* 去掉阴影，保持扁平风格 */
                display: flex;
                flex-direction: column;
                justify-content: space-between; /* 整齐分布 */
                gap: 10px;
            }
            .audio-md {
                background: transparent !important; /* 适配深色模式 */
                border: unset !important;
                padding-bottom: 10px;
            }
            input, textarea {
                font-family: SFMono-Regular, Consolas, "Liberation Mono", Menlo, Courier, monospace !important;
            }
            """
        self.demo = self._create_interface()

    def play_audio(self, content):
        # 功能方法：播放音频。输入 gr.Audio
        logger.info(f"Playing audio from content: {content}")
        return gr.update(autoplay=True)

    def _create_interface(self) -> gr.Blocks:
        """构建Gradio界面"""

        theme = gr.themes.Soft(
            primary_hue=gr.themes.colors.blue,
            secondary_hue=gr.themes.colors.blue,
            neutral_hue=gr.themes.colors.gray,
            font=["PingFang SC", "SF Pro", "Microsoft YaHei", "Segoe UI", "sans-serif"],
        )
        with gr.Blocks(
            title="Ming-omni-tts 演示",
            analytics_enabled=False,
            css=self.custom_css,
            theme=theme,
            fill_width=True,
        ) as demo:
            image_path = "figures/ant_bailing2.png"
            try:
                with open(image_path, "rb") as image_file:
                    encoded_string = base64.b64encode(image_file.read()).decode("utf-8")
                base64_src = f"data:image/png;base64,{encoded_string}"
            except Exception:
                base64_src = "data:image/gif;base64,R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs="

            with gr.Row(variant="panel", elem_id="header-row"):
                gr.HTML(
                    f"""
                    <div style="position: relative; width: 100%; display: flex; align-items: center; justify-content: center; padding: 14px 18px; border-radius: 10px; background: linear-gradient(135deg, #6a5cff, #4a7dff); color: #ffffff;">
                        <div style="position: absolute; left: 20px; top: 50%; transform: translateY(-50%);">
                            <img src="{base64_src}" alt="Logo" style="height: 60px;">
                        </div>
                        <div style="text-align: center;">
                            <h1 style="margin: 0; font-size: 1.8em; color: #ffffff;">Ling 系列 Ming-omni-tts 语音模型演示</h1>
                            <p style="margin: 8px 0 0 0; font-size: 1em; color: #eef2ff; line-height: 1.6;">
                                webUI二次开发 by 科哥 | 技术微信：312088415 公众号：科哥玩AI<br/>
                                承诺永远开源使用 但是需要保留本人版权信息！
                            </p>
                        </div>
                    </div>
                    """
                )

            with gr.Tabs():
                # 引入 UniAudio V4 MOE 综合演示标签页
                self.uniaudio_demo_tab.create_tab()

                with gr.Tab("基础能力 (ASR/Edit/TTS)"):
                    with gr.Row(equal_height=True):
                        with gr.Column(scale=1, min_width="300px"):
                            with gr.Group(elem_classes="equal-height-group"):
                                gr.Markdown(
                                    "### 🎤 语音转写（ASR）\n将您上传的音频文件自动转写为文字。",
                                    elem_classes="audio-md",
                                )
                                asr_task_id_state = gr.State(None)
                                asr_polling_counter = gr.Number(value=0, visible=False)
                                input_audio = gr.Audio(
                                    sources=["upload", "microphone"],
                                    type="filepath",
                                    label="原始音频",
                                    elem_id="input_audio_player",
                                )
                                btn_input = gr.Button(
                                    "播放音频", elem_id="btn_input_play", variant="secondary"
                                )
                                btn_input.click(
                                    fn=self.play_audio,
                                    inputs=[],
                                    outputs=[],
                                    js="""() => { const playBtn = document.querySelector('#input_audio_player [aria-label=\"Play\"]'); if (playBtn) { playBtn.click(); } }""",
                                )
                                transcription_box = gr.Textbox(label="识别结果", interactive=False)

                        with gr.Column(scale=1, min_width="300px"):
                            with gr.Group(elem_classes="equal-height-group"):
                                gr.Markdown(
                                    "### ✏️ 智能编辑（Editing）\n通过简单的自然语言指令，对音频和文本进行修改。",
                                    elem_classes="audio-md",
                                )
                                edit_task_id_state = gr.State(None)
                                edit_polling_counter = gr.Number(value=0, visible=False)
                                continuous_edit = gr.Checkbox(label="启用连续编辑")
                                instruction_box = gr.Textbox(
                                    label="编辑指令", placeholder="例如: '给音频降噪'"
                                )
                                submit_btn = gr.Button("执行编辑", variant="primary")
                                output_text = gr.Textbox(label="编辑后文本", interactive=False)
                                output_audio = gr.Audio(
                                    label="编辑后音频",
                                    autoplay=True,
                                    interactive=False,
                                    elem_id="output_audio_player",
                                )
                                btn_edit = gr.Button("播放音频", variant="secondary")
                                btn_edit.click(
                                    fn=self.play_audio,
                                    inputs=[],
                                    outputs=[],
                                    js="""() => { const playBtn = document.querySelector('#output_audio_player [aria-label=\"Play\"]'); if (playBtn) { playBtn.click(); } }""",
                                )
                                continuous_btn = gr.Button("连续编辑", visible=False)

                        with gr.Column(scale=1, min_width="300px"):
                            with gr.Group(elem_classes="equal-height-group"):
                                gr.Markdown(
                                    "### 🔊 语音合成（TTS）\n上传参考音频，克隆其音色，将任意文本合成为自然的语音。",
                                    elem_classes="audio-md",
                                )
                                prompt_asr_task_id_state = gr.State(None)
                                prompt_asr_polling_counter = gr.Number(value=0, visible=False)
                                task_id_state = gr.State(None)
                                polling_counter = gr.Number(value=0, visible=False)
                                prompt_audio = gr.Audio(
                                    type="filepath", label="参考音频", elem_id="prompt_audio_player"
                                )
                                btn_prompt = gr.Button("播放音频", variant="secondary")
                                btn_prompt.click(
                                    fn=self.play_audio,
                                    inputs=[],
                                    outputs=[],
                                    js="""() => { const playBtn = document.querySelector('#prompt_audio_player [aria-label=\"Play\"]'); if (playBtn) { playBtn.click(); } }""",
                                )
                                prompt_text = gr.Textbox(label="参考文本", interactive=False)
                                tts_box = gr.Textbox(
                                    label="合成文本", placeholder="输入需要合成的文本"
                                )
                                tts_btn = gr.Button("合成语音", variant="primary")
                                synthesized_audio = gr.Audio(
                                    label="合成音频", interactive=False, autoplay=True
                                )
                                btn_tts = gr.Button("播放音频", variant="secondary")
                                btn_tts.click(
                                    fn=self.play_audio,
                                    inputs=[],
                                    outputs=[],
                                    js="""() => { const playBtn = document.querySelector('#synthesized_audio [aria-label=\"Play\"]'); if (playBtn) { playBtn.click(); } }""",
                                )

                    with gr.Row():
                        with gr.Column(scale=2, min_width="600px"):
                            gr.Examples(
                                examples=self._get_examples(),
                                inputs=[input_audio, instruction_box],
                                outputs=[
                                    input_audio,
                                    instruction_box,
                                    transcription_box,
                                    output_text,
                                    output_audio,
                                ],
                                fn=self.process_edit_example,
                                label="语音编辑示例",
                                run_on_click=True,
                                cache_examples="lazy",
                            )
                        with gr.Column(scale=1, min_width="300px"):
                            gr.Examples(
                                examples=self._get_tts_examples(),
                                inputs=[prompt_audio, tts_box],
                                outputs=[prompt_audio, tts_box],
                                fn=self.fill_tts_example,
                                label="语音合成示例",
                                run_on_click=False,
                                cache_examples="lazy",
                            )

            # 事件绑定
            input_audio.change(
                self.asr_start_wrapper,
                inputs=[input_audio],
                outputs=[asr_task_id_state, transcription_box, asr_polling_counter],
            )
            asr_polling_counter.change(
                self.asr_check_wrapper,
                inputs=[asr_task_id_state, asr_polling_counter],
                outputs=[transcription_box, asr_polling_counter],
                every=2,
            )

            submit_btn.click(
                self.edit_start_wrapper,
                inputs=[input_audio, instruction_box],
                outputs=[edit_task_id_state, edit_polling_counter, output_text, output_audio],
            )
            edit_polling_counter.change(
                self.edit_check_wrapper,
                inputs=[edit_task_id_state, edit_polling_counter],
                outputs=[output_text, output_audio, edit_polling_counter],
                every=2,
            )

            continuous_edit.change(
                self.toggle_continuous, inputs=continuous_edit, outputs=continuous_btn
            )
            continuous_btn.click(
                self.chain_edit,
                inputs=[output_audio],
                outputs=[input_audio, instruction_box, output_text, output_audio],
            )

            prompt_audio.change(
                self.prompt_asr_start_wrapper,
                inputs=[prompt_audio],
                outputs=[prompt_asr_task_id_state, prompt_text, prompt_asr_polling_counter],
            )
            prompt_asr_polling_counter.change(
                self.prompt_asr_check_wrapper,
                inputs=[prompt_asr_task_id_state, prompt_asr_polling_counter],
                outputs=[prompt_text, prompt_asr_polling_counter],
                every=2,
            )

            tts_btn.click(
                self.tts_start_wrapper,
                inputs=[tts_box, prompt_audio, prompt_text],
                outputs=[task_id_state, synthesized_audio, polling_counter],
            )
            polling_counter.change(
                self.tts_check_wrapper,
                inputs=[task_id_state, polling_counter],
                outputs=[synthesized_audio, polling_counter],
                every=2,
            )

            with gr.Accordion("麦克风权限不工作？点我查看解决方案", open=False):
                gr.Markdown(
                    """
                    如果你在使用 Chrome 浏览器时，麦克风权限无法正常工作，且本应用部署在非 HTTPS 站点上，请尝试以下步骤：

                    1.  在 Chrome 地址栏中输入 `chrome://flags/#unsafely-treat-insecure-origin-as-secure`
                    2.  将该标志的状态改为 **Enabled**。
                    3.  在出现的“Enabled domains”或“启用的域名”输入框中，输入本应用的域名。
                    4.  **重要：** 彻底关闭并重新启动 Chrome 浏览器。

                    完成这些步骤后，你应该就能成功授予该页面麦克风权限了。
                """
                )

        return demo

    def _get_tts_examples(self) -> list:
        """获取示例数据"""
        return [
            [
                "audio/日常女声.wav",
                "我们发现，大约三分之二的猫更偏好左侧睡眠姿势，这样它们的左侧视野、也就是右脑控制的视野，可以更好地观察接近的动物，不会被自己的身体遮挡。",
            ],
            [
                "audio/日常男声.wav",
                "大语言模型通过学习海量的文本数据，掌握了人类语言的复杂规律。它不仅能精准理解你的指令，还能像真人一样流畅地协助你写作或编程。",
            ],
            ["audio/罗翔.wav", "真正的勇敢，不是无所畏惧，而是明知恐惧仍选择做正确的事。"],
            ["audio/阿洛娜.wav", "老师，我跟你讲哦，今天天气超~好的！"],
        ]

    def _get_examples(self) -> list:
        """获取示例数据"""
        return [
            ["audio/天气预报.wav", "substitute '需要做好防暑工作' with '大家躲在空调房里就好了。'"],
            ["audio/土豆能算主食吗.wav", "insert '还有各种菠萝汉堡等离谱食物。' at the end"],
            ["audio/高尔夫.wav", "insert '然后' before the character or word at index 12"],
            ["audio/可持续发展.wav", "delete the characters or words from index 3 to index 10"],
            ["audio/珠三角城市.wav", "delete '珠三角城市群'"],
            ["audio/小说朗读.wav", "substitute '提升' with '削弱自己的'"],
        ]

    # 包装器函数 =======================================================

    def edit_start_wrapper(self, audio_path: str, instruction: str):
        """语音编辑异步任务启动包装器"""
        logger.info(
            f"Edit start wrapper called with audio: {audio_path}, instruction: {instruction}"
        )
        if not audio_path or not instruction:
            # 返回值需要对应 UI outputs: task_id, polling_counter, output_text, output_audio
            return None, 0, "错误: 请提供音频和编辑指令", (blank_rate, blank_audio_data)

        task_id = self.service.edit_start_task(audio_path, instruction)
        if task_id.startswith("错误:"):
            return None, 0, task_id, (blank_rate, blank_audio_data)

        status_message = f"编辑任务已提交 (ID: ...{task_id[-6:]})，等待结果..."
        # 返回 task_id, 启动轮询计数器, 更新文本输出框为状态信息, 清空音频输出
        return task_id, 1, status_message, gr.update(value=None)

    def edit_check_wrapper(self, task_id: str, polling_counter: int):
        """语音编辑异步任务状态检查包装器"""
        if not task_id or polling_counter == 0:
            # 没有任务或轮询未启动，直接返回，不更新任何内容
            return gr.update(), gr.update(), polling_counter

        logger.info(f"Polling Edit task {task_id}, counter: {polling_counter}")
        status, text_result, audio_result = self.service.edit_check_task(task_id)

        if status == "pending":
            elapsed = polling_counter * 2
            status_message = f"编辑中... (已用时 {elapsed}s)"
            # 更新文本输出框为状态信息, 音频不变, 轮询计数器+1
            return status_message, gr.update(), polling_counter + 1
        elif status == "done":
            # 返回最终结果, 停止轮询
            return text_result, audio_result, 0
        else:  # 发生错误
            # 在文本框显示错误信息, 返回空白音频, 停止轮询
            return text_result, audio_result or (blank_rate, blank_audio_data), 0

    def tts_start_wrapper(self, text: str, prompt_wav_path: str, prompt_text: str):
        """语音合成任务启动包装器"""
        prompt_len = len(prompt_text) if prompt_text else 0
        logger.info(
            f"TTS start wrapper called with text length: {len(text)}, prompt_wav_path: {prompt_wav_path}, prompt_text length: {prompt_len}"
        )
        if not text or not prompt_wav_path:
            # outputs: [task_id_state, synthesized_audio, polling_counter]
            return None, gr.update(label="错误：缺少合成文本或参考音频。", value=None), 0

        task_id = self.service.tts_start_task(text, prompt_wav_path, prompt_text)
        if task_id.startswith("错误:"):
            return None, gr.update(label=task_id, value=None), 0

        status_message = f"任务已提交 (ID: ...{task_id[-6:]})，开始轮询..."
        return task_id, gr.update(label=status_message, value=None), 1

    def tts_check_wrapper(self, task_id: str, polling_counter: int):
        """语音合成任务状态检查包装器"""
        if not task_id or polling_counter == 0:
            # outputs: [synthesized_audio, polling_counter]
            return gr.update(), 0

        logger.info(f"Polling TTS task {task_id}, counter: {polling_counter}")
        status, result = self.service.tts_check_task(task_id)

        if status == "pending":
            elapsed = polling_counter * 2  # Approx. 2s per check
            status_message = f"合成中... ({elapsed}s)"
            return gr.update(label=status_message), polling_counter + 1
        elif status == "done":
            return gr.update(label="合成成功！", value=result), 0
        else:  # Error case
            return gr.update(label=status, value=None), 0

    def asr_start_wrapper(self, audio_path: str):
        """ASR 异步任务启动包装器"""
        logger.info(f"ASR start wrapper called with audio_path: {audio_path}")
        if not audio_path:
            return None, "错误：请先上传一个音频文件。", 0

        task_id = self.service.asr_start_task(audio_path)
        if task_id.startswith("错误:"):
            return None, task_id, 0

        status_message = f"识别任务已提交 (ID: ...{task_id[-6:]})，等待结果..."
        # 返回 task_id 到 state, 更新状态信息, 启动轮询计数器
        return task_id, status_message, 1

    def asr_check_wrapper(self, task_id: str, polling_counter: int):
        """ASR 异步任务状态检查包装器"""
        if not task_id or polling_counter == 0:
            # 没有任务或轮询未启动，直接返回
            return gr.update(), 0

        logger.info(f"Polling ASR task {task_id}, counter: {polling_counter}")
        status, result = self.service.asr_check_task(task_id)

        if status == "pending":
            elapsed = polling_counter * 2  # 假设轮询间隔为2秒
            status_message = f"识别中... (已用时 {elapsed}s)"
            # 更新状态信息，并递增轮询计数器以继续轮询
            return status_message, polling_counter + 1
        elif status == "done":
            status_message = "识别成功！"
            # 停止轮询 (polling_counter=0)，并返回最终识别文本
            # 注意：这里我们将最终结果（result）和状态信息（status_message）都更新到同一个文本框中。
            # Gradio 会将 result 设置为文本框的值。
            return result, 0
        else:  # 发生错误
            status_message = f"识别失败: {status}"
            # 停止轮询，并显示错误信息
            return status_message, 0

    def prompt_asr_start_wrapper(self, audio_path: str):
        """专门用于TTS参考音频的ASR异步任务启动包装器"""
        logger.info(f"Prompt ASR start wrapper called with audio_path: {audio_path}")
        if not audio_path:
            # outputs: [task_id_state, output_textbox, polling_counter]
            return None, "错误：请先上传参考音频。", 0

        task_id = self.service.asr_start_task(audio_path)
        if task_id.startswith("错误:"):
            return None, task_id, 0

        status_message = f"参考音频识别任务已提交，等待结果..."
        return task_id, status_message, 1

    def prompt_asr_check_wrapper(self, task_id: str, polling_counter: int):
        """专门用于TTS参考音频的ASR异步任务状态检查包装器"""
        if not task_id or polling_counter == 0:
            return gr.update(), 0

        logger.info(f"Polling Prompt ASR task {task_id}, counter: {polling_counter}")
        status, result = self.service.asr_check_task(task_id)

        if status == "pending":
            elapsed = polling_counter * 2
            status_message = f"识别中... (已用时 {elapsed}s)"
            return status_message, polling_counter + 1
        elif status == "done":
            return result, 0
        else:  # 发生错误
            return f"识别失败: {result}", 0

    # 界面交互函数 =====================================================
    @staticmethod
    def toggle_continuous(is_checked: bool):
        """切换连续编辑按钮可见性"""
        return gr.update(visible=is_checked)

    @staticmethod
    def chain_edit(current_audio):
        """链式编辑处理"""
        if not current_audio:
            return gr.update(), gr.update(), gr.update(), gr.update()
        return (
            gr.update(value=current_audio),  # 更新input_audio
            gr.update(value=""),  # 清空instruction
            gr.update(value=""),  # 清空output_text
            gr.update(value=None),  # 清空output_audio
        )

    def fill_tts_example(self, audio_path: str, text: str) -> tuple:
        """填充TTS示例数据"""
        # This is for run_on_click=False, it just populates the fields
        return audio_path, text

    def process_edit_example(self, audio_path: str, instruction: str) -> tuple:
        # Populate input fields
        updated_input_audio = gr.update(value=audio_path)
        updated_instruction_box = gr.update(value=instruction)

        # ASR
        transcription = self.service.asr_start_task(audio_path)
        updated_transcription_box = gr.update(value=transcription)

        # Editing
        edited_text, (rate, audio_data) = self.service.edit_voice(
            audio_path, instruction, transcription
        )
        updated_output_text = gr.update(value=edited_text)
        updated_output_audio = gr.update(value=(rate, audio_data))

        return (
            updated_input_audio,
            updated_instruction_box,
            updated_transcription_box,
            updated_output_text,
            updated_output_audio,
        )

    @staticmethod
    def chain_edit(current_audio):
        """链式编辑处理"""
        if not current_audio:
            return gr.update(), gr.update(), gr.update(), gr.update()
        return (
            gr.update(value=current_audio),  # 更新input_audio
            gr.update(value=""),  # 清空instruction
            gr.update(value=""),  # 清空output_text
            gr.update(value=None),  # 清空output_audio
        )

    def fill_example(self, audio_path: str, instruction: str) -> tuple:
        """填充示例数据"""
        return (
            audio_path,
            instruction,
            gr.update(value=""),
            gr.update(value=""),
            gr.update(value=None),
        )

    def process_edit_example(self, audio_path: str, instruction: str):
        # Populate input fields
        yield gr.update(value=audio_path), gr.update(
            value=instruction
        ), "正在提交识别任务...", gr.update(), gr.update()

        # --- ASR Task ---
        asr_task_id = self.service.asr_start_task(audio_path)
        if asr_task_id.startswith("错误:"):
            yield gr.update(), gr.update(), asr_task_id, gr.update(), gr.update()
            return

        yield gr.update(), gr.update(), "识别任务已提交，等待结果...", gr.update(), gr.update()

        transcription = ""
        for i in range(30):  # Timeout after 60s
            time.sleep(2)
            status, result = self.service.asr_check_task(asr_task_id)
            if status == "pending":
                yield gr.update(), gr.update(), f"识别中... ({(i+1)*2}s)", gr.update(), gr.update()
            elif status == "done":
                transcription = result
                yield gr.update(), gr.update(), transcription, gr.update(), gr.update()
                break
            else:  # Error
                yield gr.update(), gr.update(), f"识别失败: {result}", gr.update(), gr.update()
                return

        if not transcription:
            yield gr.update(), gr.update(), "识别超时或未返回结果", gr.update(), gr.update()
            return

        # --- Edit Task ---
        yield gr.update(), gr.update(), transcription, "正在提交编辑任务...", gr.update(value=None)

        edit_task_id = self.service.edit_start_task(audio_path, instruction)
        if edit_task_id.startswith("错误:"):
            yield gr.update(), gr.update(), transcription, f"编辑任务提交失败: {edit_task_id}", (
                blank_rate,
                blank_audio_data,
            )
            return

        yield gr.update(), gr.update(), transcription, "编辑任务已提交，等待结果...", gr.update(
            value=None
        )

        for i in range(60):  # Timeout after 120s
            time.sleep(2)
            status, text_result, audio_result = self.service.edit_check_task(edit_task_id)
            if status == "pending":
                yield gr.update(), gr.update(), transcription, f"编辑中... ({(i+1)*2}s)", gr.update()
            elif status == "done":
                yield gr.update(), gr.update(), transcription, text_result, audio_result
                return
            else:  # Error
                yield gr.update(), gr.update(), transcription, f"编辑失败: {text_result}", audio_result or (
                    blank_rate,
                    blank_audio_data,
                )
                return

        yield gr.update(), gr.update(), transcription, "编辑任务超时", (
            blank_rate,
            blank_audio_data,
        )

    def launch(self):
        """启动Gradio应用"""
        server_name = os.getenv("GRADIO_APP_HOST", "127.0.0.1")
        server_port = int(os.getenv("GRADIO_APP_PORT", "7860"))
        self.demo.launch(share=False, server_name=server_name, server_port=server_port)


# 主程序 ==============================================================
if __name__ == "__main__":
    # 初始化服务
    speech_service = SpeechService()

    # 创建并启动Gradio界面
    gradio_interface = GradioInterface(speech_service)
    gradio_interface.demo.queue(default_concurrency_limit=10).launch(
        server_name=os.getenv("GRADIO_APP_HOST", "127.0.0.1"),
        server_port=int(os.getenv("GRADIO_APP_PORT", "7860")),
        share=os.getenv("GRADIO_SHARE", "false").lower() == "true",
        show_api=False,
    )
