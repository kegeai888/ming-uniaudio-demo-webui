# -*- coding: utf-8 -*-
import json
import os
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from loguru import logger
from scipy.io import wavfile


REQUIRED_MODELS = [
    "Ming-omni-tts-tokenizer-12Hz",
    "Ming-omni-tts-0.5B",
    "Ming-omni-tts-16.8B-A3B",
    "Ming-omni-tta-0.5B",
]


class LocalTaskRegistry:
    def __init__(self):
        self._tasks: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def create_task(self, task_type: str) -> str:
        task_id = str(uuid.uuid4())
        with self._lock:
            self._tasks[task_id] = {
                "type": task_type,
                "status": "pending",
                "result": None,
                "error": None,
            }
        return task_id

    def finish_task(self, task_id: str, result: Dict[str, Any]):
        with self._lock:
            if task_id in self._tasks:
                self._tasks[task_id]["status"] = "done"
                self._tasks[task_id]["result"] = result

    def fail_task(self, task_id: str, error: Exception):
        with self._lock:
            if task_id in self._tasks:
                self._tasks[task_id]["status"] = "error"
                self._tasks[task_id]["error"] = str(error)

    def get(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._tasks.get(task_id, {"status": "error", "error": "task not found"}))


class LocalInferService:
    def __init__(self, models_root: str = "models", lazy_load: bool = True):
        self.models_root = Path(models_root)
        self.lazy_load = lazy_load
        self.registry = LocalTaskRegistry()
        self._model_lock = threading.Lock()
        self._tts_model = None
        self._tta_model = None
        self._asr_model = None
        self._opencc_converter = None
        self.output_dir = Path("outputs")
        self.output_dir.mkdir(parents=True, exist_ok=True)

        if not self.lazy_load:
            self._ensure_tts_model()
            self._ensure_tta_model()

    def validate_models(self) -> Tuple[bool, str]:
        missing = [name for name in REQUIRED_MODELS if not (self.models_root / name).exists()]
        if missing:
            return False, f"Missing model dirs: {', '.join(missing)}"
        return True, "ok"

    def _import_ming_audio(self):
        import importlib.util
        import sys

        default_dir = Path("Ming-omni-tts")
        fallback_dir = Path("/root/ming-uniaudio-demo/Ming-omni-tts")
        base_dir = default_dir if default_dir.exists() else fallback_dir

        cookbook_path = base_dir / "cookbooks" / "test.py"
        if not cookbook_path.exists():
            raise FileNotFoundError(f"Cannot find MingAudio source: {cookbook_path}")

        if str(base_dir) not in sys.path:
            sys.path.insert(0, str(base_dir))

        spec = importlib.util.spec_from_file_location("ming_cookbook_test", str(cookbook_path))
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(module)
        return module.MingAudio

    def _ensure_tts_model(self):
        with self._model_lock:
            if self._tts_model is None:
                MingAudio = self._import_ming_audio()
                model_name = os.getenv("LOCAL_TTS_MODEL", "Ming-omni-tts-0.5B")
                model_path = str(self.models_root / model_name)
                logger.info(f"Loading local TTS model from {model_path}")
                self._tts_model = MingAudio(model_path)
        return self._tts_model

    def _ensure_tta_model(self):
        with self._model_lock:
            if self._tta_model is None:
                MingAudio = self._import_ming_audio()
                model_name = os.getenv("LOCAL_TTA_MODEL", "Ming-omni-tta-0.5B")
                model_path = str(self.models_root / model_name)
                logger.info(f"Loading local TTA model from {model_path}")
                self._tta_model = MingAudio(model_path)
        return self._tta_model

    def _ensure_asr_model(self):
        with self._model_lock:
            if self._asr_model is None:
                try:
                    from faster_whisper import WhisperModel
                except Exception as e:
                    raise RuntimeError("faster-whisper 未安装，请先安装依赖") from e

                model_name = os.getenv("LOCAL_ASR_MODEL", "small")
                requested_device = os.getenv("LOCAL_ASR_DEVICE", "cuda").strip().lower()
                compute_type = os.getenv("LOCAL_ASR_COMPUTE_TYPE", "float16").strip().lower()

                device = requested_device
                if requested_device == "cuda":
                    try:
                        import torch

                        if not torch.cuda.is_available():
                            logger.warning("LOCAL_ASR_DEVICE=cuda 但当前不可用，回退到 cpu")
                            device = "cpu"
                    except Exception:
                        logger.warning("无法检测 CUDA 可用性，ASR 回退到 cpu")
                        device = "cpu"

                if device == "cpu" and compute_type == "float16":
                    compute_type = "int8"

                logger.info(
                    f"Loading local ASR model from faster-whisper: model={model_name}, device={device}, compute_type={compute_type}"
                )
                self._asr_model = WhisperModel(
                    model_size_or_path=model_name,
                    device=device,
                    compute_type=compute_type,
                )
        return self._asr_model

    def _map_asr_exception(self, exc: Exception) -> str:
        msg = str(exc) if exc else ""
        lower_msg = msg.lower()

        if "no such file" in lower_msg or "not found" in lower_msg:
            return "ASR 音频文件不存在"
        if "ffmpeg" in lower_msg:
            return "ASR 依赖 ffmpeg 不可用"
        if "faster-whisper" in lower_msg or "ctranslate2" in lower_msg:
            return "ASR 依赖缺失或版本不兼容，请检查 faster-whisper/CTranslate2"
        if "cuda" in lower_msg:
            return "ASR CUDA 初始化失败，请改用 CPU 或检查 CUDA 环境"

        return msg or "ASR 推理失败"

    def _to_simplified_chinese(self, text: str) -> str:
        if not text:
            return text

        if self._opencc_converter is None:
            with self._model_lock:
                if self._opencc_converter is None:
                    try:
                        from opencc import OpenCC

                        self._opencc_converter = OpenCC("t2s")
                    except Exception as e:
                        logger.warning(f"OpenCC not available, keep ASR text unchanged: {e}")
                        self._opencc_converter = False

        if self._opencc_converter:
            try:
                return self._opencc_converter.convert(text)
            except Exception as e:
                logger.warning(f"OpenCC convert failed, keep original ASR text: {e}")

        return text

    def _run_async(self, task_type: str, fn):
        task_id = self.registry.create_task(task_type)

        def runner():
            try:
                result = fn()
                self.registry.finish_task(task_id, result)
            except Exception as e:
                logger.exception(f"Local task failed: {task_type} {task_id}")
                self.registry.fail_task(task_id, e)

        t = threading.Thread(target=runner, daemon=True)
        t.start()
        return task_id

    def _new_output_path(self, prefix: str = "task") -> str:
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        file_path = self.output_dir / f"outputs_{timestamp}_{uuid.uuid4().hex[:8]}.wav"
        return str(file_path)

    def _check_audio_task(self, task_id: str):
        task = self.registry.get(task_id)
        status = task.get("status")
        if status == "pending":
            return "pending", None
        if status == "done":
            audio_path = task.get("result", {}).get("audio_file")
            if not audio_path or not os.path.exists(audio_path):
                return "错误: 任务成功但未找到音频文件", None
            rate, audio_data = wavfile.read(audio_path)
            return "done", (rate, audio_data)
        return f"错误: {task.get('error', '任务失败')}", None

    def start_tts(self, text: str, prompt_wav_path: str, prompt_text: Optional[str] = None):
        if not text or not prompt_wav_path:
            return "错误: 缺少合成参数"

        def run():
            model = self._ensure_tts_model()
            out_path = self._new_output_path("tts")
            kwargs: Dict[str, Any] = {
                "prompt": "Please generate speech based on the following description.\n",
                "text": text,
                "use_spk_emb": True,
                "prompt_wav_path": prompt_wav_path,
                "max_decode_steps": 200,
                "output_wav_path": out_path,
            }
            if prompt_text:
                kwargs["prompt_text"] = prompt_text

            model.speech_generation(**kwargs)
            return {"audio_file": out_path}

        return self._run_async("tts", run)

    def check_tts(self, task_id: str):
        return self._check_audio_task(task_id)

    def _run_local_asr(self, audio_path: str) -> str:
        if not audio_path or not os.path.isfile(audio_path):
            raise RuntimeError("ASR 音频文件不存在或不可读")

        try:
            model = self._ensure_asr_model()

            beam_size_str = os.getenv("LOCAL_ASR_BEAM_SIZE", "5").strip()
            try:
                beam_size = int(beam_size_str)
            except ValueError:
                beam_size = 5

            segments, _info = model.transcribe(audio_path, beam_size=beam_size)
            text = "".join((seg.text or "") for seg in segments).strip()
            text = self._to_simplified_chinese(text).strip()

            if not text:
                raise RuntimeError("ASR 返回空文本")

            return text
        except Exception as e:
            raise RuntimeError(self._map_asr_exception(e)) from e

    def _apply_rule_based_edit(self, source_text: str, instruction_text: str) -> Optional[str]:
        instruction = (instruction_text or "").strip()

        # append / insert at end
        m_end = re.match(
            r"^(insert|append|add)\s+['\"](.+?)['\"]\s+(at\s+)?(the\s+)?end$",
            instruction,
            flags=re.IGNORECASE,
        )
        if m_end:
            return f"{source_text}{m_end.group(2).strip()}"

        # prepend / insert at beginning
        m_start = re.match(
            r"^(insert|prepend|add)\s+['\"](.+?)['\"]\s+(at\s+)?(the\s+)?(beginning|start)$",
            instruction,
            flags=re.IGNORECASE,
        )
        if m_start:
            return f"{m_start.group(2).strip()}{source_text}"

        # replace text
        m_replace = re.match(
            r"^replace\s+['\"](.+?)['\"]\s+with\s+['\"](.*?)['\"]$",
            instruction,
            flags=re.IGNORECASE,
        )
        if m_replace:
            old_text = m_replace.group(1)
            new_text = m_replace.group(2)
            return source_text.replace(old_text, new_text)

        # delete / remove text
        m_delete = re.match(r"^(delete|remove)\s+['\"](.+?)['\"]$", instruction, flags=re.IGNORECASE)
        if m_delete:
            target = m_delete.group(2)
            return source_text.replace(target, "")

        return None

    def _run_local_edit(self, audio_path: str, instruction_text: str) -> Dict[str, Any]:
        model = self._ensure_tts_model()
        out_path = self._new_output_path("edit")

        # 优先尝试将编辑指令作用于识别文本；若本地 ASR 不可用，降级为直接朗读编辑指令。
        try:
            source_text = self._run_local_asr(audio_path)

            # 对常见英文编辑指令先走规则路径，避免模型把指令词拼进结果。
            rule_edited = self._apply_rule_based_edit(source_text, instruction_text)
            if rule_edited is not None:
                edited_text = rule_edited.strip()
            else:
                edit_prompt = (
                    "请根据编辑指令对文本进行修改，仅输出修改后的文本。\n"
                    f"原始文本：{source_text}\n"
                    f"编辑指令：{instruction_text}"
                )
                edited_text = model.generation(
                    prompt="Please edit the following text according to the instruction.\n",
                    text=edit_prompt,
                    max_decode_steps=200,
                )
        except Exception as asr_or_edit_text_error:
            logger.warning(
                f"Local ASR or text-edit generation unavailable, fallback to instruction as target text: {asr_or_edit_text_error}"
            )
            edited_text = instruction_text.strip()

        if not edited_text:
            raise RuntimeError("编辑文本为空，无法生成编辑后音频")

        model.speech_generation(
            prompt="Please generate speech based on the following description.\n",
            text=edited_text,
            use_spk_emb=True,
            prompt_wav_path=audio_path,
            max_decode_steps=200,
            output_wav_path=out_path,
        )
        return {"text": edited_text, "audio_file": out_path}

    def start_asr(self, audio_path: str):
        if not audio_path or not os.path.isfile(audio_path):
            return "错误: 音频文件不存在或不可读"

        def run():
            text = self._run_local_asr(audio_path)
            if not isinstance(text, str):
                raise RuntimeError("ASR 返回结果格式错误")
            text = text.strip()
            if not text:
                raise RuntimeError("ASR 返回空文本")
            return {"text": text}

        return self._run_async("asr", run)

    def check_asr(self, task_id: str):
        task = self.registry.get(task_id)
        status = task.get("status")
        if status == "pending":
            return "pending", None
        if status == "done":
            text = task.get("result", {}).get("text")
            if text is None:
                return "错误: 任务成功但未返回识别文本", None
            return "done", text
        return f"错误: {task.get('error', '任务失败')}", None

    def start_edit(self, audio_path: str, instruction_text: str):
        if not audio_path or not os.path.isfile(audio_path):
            return "错误: 音频文件不存在或不可读"
        if not instruction_text or not str(instruction_text).strip():
            return "错误: 编辑指令不能为空"

        def run():
            return self._run_local_edit(audio_path=audio_path, instruction_text=str(instruction_text))

        return self._run_async("edit", run)

    def check_edit(self, task_id: str):
        task = self.registry.get(task_id)
        status = task.get("status")
        if status == "pending":
            return "pending", None, None
        if status == "done":
            result = task.get("result") or {}
            text = result.get("text")
            audio_path = result.get("audio_file")
            if text is None:
                return "错误: 任务成功但未返回编辑文本", "任务成功但未返回编辑文本", None
            if not audio_path or not os.path.exists(audio_path):
                return "错误: 任务成功但未找到音频文件", "任务成功但未找到音频文件", None
            try:
                rate, audio_data = wavfile.read(audio_path)
            except Exception as e:
                return f"错误: 编辑音频读取失败: {e}", f"编辑音频读取失败: {e}", None
            return "done", text, (rate, audio_data)

        err_msg = task.get("error", "任务失败")
        return f"错误: {err_msg}", err_msg, None


    def start_instruct(self, payload: Dict[str, Any]):
        text = payload.get("text")
        prompt_audio = payload.get("prompt_audio")
        caption = payload.get("caption")
        if not text:
            return "错误: text 不能为空"

        def run():
            model = self._ensure_tts_model()
            out_path = self._new_output_path("instruct")
            instruction_obj = None
            if caption:
                if isinstance(caption, str):
                    instruction_obj = json.loads(caption)
                elif isinstance(caption, dict):
                    instruction_obj = caption

            kwargs: Dict[str, Any] = {
                "prompt": "Please generate speech based on the following description.\n",
                "text": text,
                "max_decode_steps": 200,
                "output_wav_path": out_path,
            }
            if instruction_obj is not None:
                seq = instruction_obj.get("audio_sequence", []) if isinstance(instruction_obj, dict) else []
                kwargs["instruction"] = seq[0] if seq else instruction_obj

            if prompt_audio:
                kwargs["use_spk_emb"] = True
                kwargs["prompt_wav_path"] = prompt_audio

            model.speech_generation(**kwargs)
            return {"audio_file": out_path}

        return self._run_async("instruct", run)

    def check_instruct(self, task_id: str):
        return self._check_audio_task(task_id)

    def start_uniaudio_task(self, task_type: str, payload: Dict[str, Any]):
        def run():
            if task_type == "TTA":
                model = self._ensure_tta_model()
                out_path = self._new_output_path("tta")
                model.speech_generation(
                    prompt="Please generate audio events based on given text.\n",
                    text=payload["text"],
                    max_decode_steps=200,
                    cfg=4.5,
                    sigma=0.3,
                    temperature=2.5,
                    output_wav_path=out_path,
                )
                return {"audio_file": out_path}

            model = self._ensure_tts_model()
            out_path = self._new_output_path(task_type.lower())

            if task_type == "zero_shot_TTS":
                model.speech_generation(
                    prompt="Please generate speech based on the following description.\n",
                    text=payload["text"],
                    use_spk_emb=True,
                    prompt_wav_path=payload["prompt_wav_path"],
                    max_decode_steps=200,
                    output_wav_path=out_path,
                )
            elif task_type == "podcast":
                model.speech_generation(
                    prompt="Please generate speech based on the following description.\n",
                    text=payload["text"],
                    use_spk_emb=True,
                    prompt_wav_path=payload["prompt_wav_paths"],
                    prompt_text=payload.get("prompt_text"),
                    max_decode_steps=200,
                    output_wav_path=out_path,
                )
            elif task_type == "bgm":
                model.speech_generation(
                    prompt="Please generate music based on the following description.\n",
                    text=payload["text"],
                    max_decode_steps=400,
                    output_wav_path=out_path,
                )
            elif task_type == "speech_with_bgm":
                model.speech_generation(
                    prompt="Please generate speech based on the following description.\n",
                    text=payload["text"],
                    use_spk_emb=True,
                    prompt_wav_path=payload["prompt_wav_path"],
                    instruction={"BGM": payload["bgm"]},
                    max_decode_steps=200,
                    output_wav_path=out_path,
                )
            elif task_type == "TTS":
                kwargs: Dict[str, Any] = {
                    "prompt": "Please generate speech based on the following description.\n",
                    "text": payload["text"],
                    "max_decode_steps": 200,
                    "output_wav_path": out_path,
                }
                details = payload.get("details") or {}
                if payload.get("prompt_wav_path"):
                    kwargs["use_spk_emb"] = True
                    kwargs["prompt_wav_path"] = payload["prompt_wav_path"]
                else:
                    kwargs["use_zero_spk_emb"] = True
                if details:
                    kwargs["instruction"] = details
                if payload.get("prompt_text"):
                    kwargs["prompt_text"] = payload["prompt_text"]

                model.speech_generation(**kwargs)
            else:
                raise ValueError(f"Unsupported task type: {task_type}")

            return {"audio_file": out_path}

        return self._run_async(task_type, run)

    def check_uniaudio_task(self, task_id: str):
        task = self.registry.get(task_id)
        status = task.get("status")
        if status == "pending":
            return "pending", None
        if status == "done":
            return "done", task.get("result")
        return "error", {"error": task.get("error", "任务失败")}
