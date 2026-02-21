# Local GPU Inference Migration Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Replace all WebGW-based inference paths with local GPU model inference (full feature parity), add model download/runtime startup automation, and update UI branding.

**Architecture:** Introduce a local inference adapter that wraps `Ming-omni-tts` runtime (`MingAudio`) and expose async-like task APIs (`start/check`) to preserve current Gradio polling behavior. Route all tabs (`app.py`, `tab_audio_instruct.py`, `tab_uniaudio_demo.py`) through one local service. Add shell automation for model download and deterministic startup (port/GPU cleanup + fixed 7860 port).

**Tech Stack:** Python, Gradio, PyTorch/Torchaudio, Hugging Face Hub CLI, Bash

---

### Task 1: Add local inference runtime adapter

**Files:**
- Create: `local_infer_service.py`
- Modify: `app.py` (import and service wiring)
- Reference: `Ming-omni-tts/cookbooks/test.py`

**Step 1: Write the failing test**

```python
# tests/test_local_infer_service.py
from local_infer_service import LocalInferService

def test_missing_model_dirs_raise_clear_error(tmp_path):
    svc = LocalInferService(models_root=str(tmp_path / "models"), lazy_load=True)
    ok, msg = svc.validate_models()
    assert ok is False
    assert "Ming-omni-tts-0.5B" in msg
```

**Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_local_infer_service.py::test_missing_model_dirs_raise_clear_error -v`
Expected: FAIL with import/file not found.

**Step 3: Write minimal implementation**

```python
# local_infer_service.py
from pathlib import Path

REQUIRED_MODELS = [
    "Ming-omni-tts-tokenizer-12Hz",
    "Ming-omni-tts-0.5B",
    "Ming-omni-tts-16.8B-A3B",
    "Ming-omni-tta-0.5B",
]

class LocalInferService:
    def __init__(self, models_root="models", lazy_load=True):
        self.models_root = Path(models_root)
        self.lazy_load = lazy_load

    def validate_models(self):
        missing = [m for m in REQUIRED_MODELS if not (self.models_root / m).exists()]
        if missing:
            return False, f"Missing model dirs: {', '.join(missing)}"
        return True, "ok"
```

**Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_local_infer_service.py::test_missing_model_dirs_raise_clear_error -v`
Expected: PASS

**Step 5: Commit**

```bash
git add tests/test_local_infer_service.py local_infer_service.py
git commit -m "feat: add local inference service skeleton with model validation"
```

---

### Task 2: Build async-compatible task registry

**Files:**
- Modify: `local_infer_service.py`
- Create: `tests/test_task_registry.py`

**Step 1: Write the failing test**

```python
from local_infer_service import LocalTaskRegistry

def test_task_lifecycle_pending_done():
    reg = LocalTaskRegistry()
    tid = reg.create_task("tts")
    assert reg.get_status(tid) == "pending"
    reg.finish_task(tid, {"audio": "x"})
    assert reg.get_status(tid) == "done"
```

**Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_task_registry.py::test_task_lifecycle_pending_done -v`
Expected: FAIL (class/method missing)

**Step 3: Write minimal implementation**

```python
import threading
import uuid

class LocalTaskRegistry:
    def __init__(self):
        self._tasks = {}
        self._lock = threading.Lock()

    def create_task(self, task_type):
        tid = str(uuid.uuid4())
        with self._lock:
            self._tasks[tid] = {"type": task_type, "status": "pending", "result": None, "error": None}
        return tid

    def finish_task(self, tid, result):
        with self._lock:
            self._tasks[tid]["status"] = "done"
            self._tasks[tid]["result"] = result

    def fail_task(self, tid, error):
        with self._lock:
            self._tasks[tid]["status"] = "error"
            self._tasks[tid]["error"] = str(error)

    def get_status(self, tid):
        with self._lock:
            return self._tasks.get(tid, {}).get("status", "error")
```

**Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_task_registry.py::test_task_lifecycle_pending_done -v`
Expected: PASS

**Step 5: Commit**

```bash
git add tests/test_task_registry.py local_infer_service.py
git commit -m "feat: add thread-safe local task registry"
```

---

### Task 3: Migrate `SpeechService` ASR/Edit/TTS to local backend

**Files:**
- Modify: `app.py` (`SpeechService` methods currently calling `_call_webgw_api`)
- Modify: `app.py` imports
- Test: `tests/test_speech_service_local_mode.py`

**Step 1: Write the failing test**

```python
from app import SpeechService

def test_tts_start_returns_task_id_with_local_backend(monkeypatch):
    svc = SpeechService()
    monkeypatch.setattr(svc, "_start_local_tts", lambda *a, **k: "task-123")
    task_id = svc.tts_start_task("hello", "audio/x.wav", "hi")
    assert task_id == "task-123"
```

**Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_speech_service_local_mode.py::test_tts_start_returns_task_id_with_local_backend -v`
Expected: FAIL (still WebGW-dependent path)

**Step 3: Write minimal implementation**

```python
# app.py (inside SpeechService.__init__)
self.local_infer = LocalInferService(models_root="models", lazy_load=True)

# app.py (replace method internals)
def tts_start_task(self, text, prompt_wav_path, prompt_text):
    return self.local_infer.start_tts(text=text, prompt_wav_path=prompt_wav_path, prompt_text=prompt_text)

def tts_check_task(self, task_id):
    return self.local_infer.check_tts(task_id)
```

(Apply same pattern for `asr_*`, `edit_*`, `submit_instruct_task`, `poll_instruct_task`.)

**Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_speech_service_local_mode.py::test_tts_start_returns_task_id_with_local_backend -v`
Expected: PASS

**Step 5: Commit**

```bash
git add app.py tests/test_speech_service_local_mode.py
git commit -m "refactor: route SpeechService tasks to local inference backend"
```

---

### Task 4: Migrate `tab_uniaudio_demo.py` full 6-task flow to local service

**Files:**
- Modify: `tab_uniaudio_demo.py` constructor and `_submit_and_poll`
- Modify: `app.py` (`GradioInterface.__init__` tab injection)
- Test: `tests/test_uniaudio_demo_local_routing.py`

**Step 1: Write the failing test**

```python
from tab_uniaudio_demo import MingOmniTTSDemoTab

class DummyService:
    def start_uniaudio_task(self, task_type, payload):
        return "task-abc"
    def check_uniaudio_task(self, task_id):
        return "done", {"audio_file": "temp_audio/a.wav"}

def test_demo_tab_uses_local_service_for_submit_poll():
    tab = MingOmniTTSDemoTab(local_service=DummyService())
    gen = tab._submit_and_poll("TTA", "rain")
    last = None
    for item in gen:
        last = item
    assert last[2]["value"].endswith(".wav") or last[2] is not None
```

**Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_uniaudio_demo_local_routing.py::test_demo_tab_uses_local_service_for_submit_poll -v`
Expected: FAIL (constructor/signature mismatch)

**Step 3: Write minimal implementation**

```python
# tab_uniaudio_demo.py
class MingOmniTTSDemoTab:
    def __init__(self, local_service):
        self.local_service = local_service

# in _submit_and_poll
task_id = self.local_service.start_uniaudio_task(task_type, payload)
for i in range(max_polls):
    status, result = self.local_service.check_uniaudio_task(task_id)
    if status == "done":
        yield gr.update(value="✅ 成功！"), gr.update(interactive=True), gr.update(value=result["audio_file"])
        return
```

**Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_uniaudio_demo_local_routing.py::test_demo_tab_uses_local_service_for_submit_poll -v`
Expected: PASS

**Step 5: Commit**

```bash
git add tab_uniaudio_demo.py app.py tests/test_uniaudio_demo_local_routing.py
git commit -m "refactor: replace uniaudio demo WebGW calls with local task service"
```

---

### Task 5: Add model download automation with HF mirror support

**Files:**
- Create: `scripts/download_models.sh`
- Create: `tests/test_download_models_script.py`

**Step 1: Write the failing test**

```python
from pathlib import Path

def test_download_script_contains_required_model_ids():
    script = Path("scripts/download_models.sh").read_text(encoding="utf-8")
    assert "inclusionAI/Ming-omni-tts-tokenizer-12Hz" in script
    assert "inclusionAI/Ming-omni-tts-0.5B" in script
    assert "inclusionAI/Ming-omni-tts-16.8B-A3B" in script
    assert "inclusionAI/Ming-omni-tta-0.5B" in script
```

**Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_download_models_script.py::test_download_script_contains_required_model_ids -v`
Expected: FAIL (script missing)

**Step 3: Write minimal implementation**

```bash
#!/usr/bin/env bash
set -euo pipefail

export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"
mkdir -p models
pip install -U huggingface_hub

hf download inclusionAI/Ming-omni-tts-tokenizer-12Hz --local-dir models/Ming-omni-tts-tokenizer-12Hz
hf download inclusionAI/Ming-omni-tts-0.5B --local-dir models/Ming-omni-tts-0.5B
hf download inclusionAI/Ming-omni-tts-16.8B-A3B --local-dir models/Ming-omni-tts-16.8B-A3B
hf download inclusionAI/Ming-omni-tta-0.5B --local-dir models/Ming-omni-tta-0.5B
```

**Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_download_models_script.py::test_download_script_contains_required_model_ids -v`
Expected: PASS

**Step 5: Commit**

```bash
git add scripts/download_models.sh tests/test_download_models_script.py
git commit -m "chore: add model download script for required local models"
```

---

### Task 6: Add startup automation (`start_app.sh`) with port/GPU cleanup

**Files:**
- Create: `start_app.sh`
- Create: `tests/test_start_script.py`

**Step 1: Write the failing test**

```python
from pathlib import Path

def test_start_script_enforces_port_7860_and_cleanup_steps():
    s = Path("start_app.sh").read_text(encoding="utf-8")
    assert "7860" in s
    assert "HF_ENDPOINT" in s
    assert "nvidia-smi" in s
    assert "sleep 2" in s
```

**Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_start_script.py::test_start_script_enforces_port_7860_and_cleanup_steps -v`
Expected: FAIL (file missing)

**Step 3: Write minimal implementation**

```bash
#!/usr/bin/env bash
set -euo pipefail

export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"

# kill process occupying 7860
PIDS=$(lsof -ti:7860 || true)
if [[ -n "${PIDS}" ]]; then
  kill -9 ${PIDS}
fi

# clear current-user GPU processes
USER_NAME=$(id -un)
GPU_PIDS=$(nvidia-smi --query-compute-apps=pid,process_name --format=csv,noheader,nounits | awk -F',' '{print $1}' | xargs -r ps -o pid= -o user= -p | awk -v u="$USER_NAME" '$2==u {print $1}')
if [[ -n "${GPU_PIDS}" ]]; then
  kill -9 ${GPU_PIDS}
fi

sleep 2
export GRADIO_APP_PORT=7860
python app.py
```

**Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_start_script.py::test_start_script_enforces_port_7860_and_cleanup_steps -v`
Expected: PASS

**Step 5: Commit**

```bash
git add start_app.sh tests/test_start_script.py
git commit -m "chore: add deterministic startup script with port and GPU cleanup"
```

---

### Task 7: Update UI title/subtitle and gradient background

**Files:**
- Modify: `app.py` (header HTML/CSS block in `GradioInterface._create_interface`)
- Test: `tests/test_header_branding.py`

**Step 1: Write the failing test**

```python
from pathlib import Path

def test_header_contains_required_subtitle_copy():
    content = Path("app.py").read_text(encoding="utf-8")
    assert "webUI二次开发 by 科哥 | 技术微信：312088415 公众号：科哥玩AI" in content
    assert "承诺永远开源使用 但是需要保留本人版权信息！" in content
    assert "linear-gradient" in content
```

**Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_header_branding.py::test_header_contains_required_subtitle_copy -v`
Expected: FAIL

**Step 3: Write minimal implementation**

```python
# app.py header HTML/CSS (example)
<div style="... background: linear-gradient(135deg,#6a5cff,#4a7dff); ...">
  <h1>Ling 系列 Ming-omni-tts 语音模型演示</h1>
  <p>webUI二次开发 by 科哥 | 技术微信：312088415 公众号：科哥玩AI<br/>承诺永远开源使用 但是需要保留本人版权信息！</p>
</div>
```

**Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_header_branding.py::test_header_contains_required_subtitle_copy -v`
Expected: PASS

**Step 5: Commit**

```bash
git add app.py tests/test_header_branding.py
git commit -m "feat: update UI header branding with required subtitle and gradient"
```

---

### Task 8: Final integration verification

**Files:**
- Modify (if needed): `app.py`, `tab_uniaudio_demo.py`, `local_infer_service.py`, scripts

**Step 1: Run focused test suite**

Run: `python -m pytest tests/test_local_infer_service.py tests/test_task_registry.py tests/test_speech_service_local_mode.py tests/test_uniaudio_demo_local_routing.py tests/test_download_models_script.py tests/test_start_script.py tests/test_header_branding.py -v`
Expected: all PASS

**Step 2: Run model download flow**

Run: `bash scripts/download_models.sh`
Expected: four model directories present in `models/`

**Step 3: Run startup flow**

Run: `bash start_app.sh`
Expected: previous 7860 process terminated, current-user GPU tasks cleared, app starts on 7860

**Step 4: Manual smoke tests in WebUI**

- 基础能力：ASR / Edit / TTS 各 1 次
- 可控TTS：结构化、自由输入、JSON 各 1 次
- 综合能力：Instruct TTS、Zero-shot、Podcast、Speech+BGM、BGM、TTA 各 1 次

Expected: all features return local inference outputs without WebGW dependency.

**Step 5: Commit**

```bash
git add app.py tab_uniaudio_demo.py tab_audio_instruct.py local_infer_service.py scripts/download_models.sh start_app.sh tests/
git commit -m "feat: migrate all inference flows to local GPU models with startup automation"
```
