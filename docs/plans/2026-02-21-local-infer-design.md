# 本地GPU推理改造设计（Ming UniAudio Demo）

日期：2026-02-21
范围：将当前项目从 WebGW 远程调用改为本地 GPU 模型推理，保持现有功能与交互行为不变。

## 1. 背景与目标

当前仓库（主目录）在 `app.py` 与 `tab_uniaudio_demo.py` 中主要通过 WebGW 接口进行任务提交与轮询。目标是：

1. 将 `app.py` 及相关推理链路改造为本地 GPU 推理（不走 WebGW）。
2. 模型统一下载到项目根目录 `models/`（不存在则创建）。
3. 启动前支持 HF 镜像加速环境设置（`HF_ENDPOINT=https://hf-mirror.com`）。
4. 修改项目标题与副标题样式（紫蓝渐变背景，指定文案）。
5. 新增 `start_app.sh`：自动处理 7860 端口冲突、清理当前用户 GPU 占用、延迟后启动 WebUI。

## 2. 关键约束（已确认）

- 覆盖范围：**全部功能**（基础能力 + 可控TTS + 综合能力 Tab）。
- 本地推理实现：**复用 `Ming-omni-tts/` 现有推理代码**。
- 模型来源：按 `Ming-omni-tts/README.md` 指定模型：
  - `Ming-omni-tts-tokenizer-12Hz`
  - `Ming-omni-tts-0.5B`
  - `Ming-omni-tts-16.8B-A3B`
  - `Ming-omni-tta-0.5B`
- 启动前 GPU 清理策略：**仅清理当前用户的 GPU 进程**。

## 3. 总体架构设计

### 3.1 本地推理适配层

新增统一本地推理服务层（可在 `app.py` 内定义，或拆分为独立模块），对外暴露与现有 UI 兼容的方法签名：

- 基础能力：
  - `asr_start_task` / `asr_check_task`
  - `edit_start_task` / `edit_check_task`
  - `tts_start_task` / `tts_check_task`
- 可控TTS：
  - `submit_instruct_task` / `poll_instruct_task`
- 综合能力（`tab_uniaudio_demo.py` 原 6 类任务）：
  - instruct TTS / zero-shot TTS / podcast / speech_with_bgm / bgm / tta

### 3.2 保留“提交+轮询”语义

尽管改成本地推理，前端 Gradio 交互保持异步任务语义：

- start 接口返回 `task_id`
- check 接口返回 `pending/done/error`

以此避免大规模改动现有 `every=2` 的轮询事件绑定。

### 3.3 本地任务注册表

在服务层维护内存任务表（`dict`）：

- 字段：`task_id`、`status`、`result`、`error`
- start 时：
  - 生成 task_id
  - 启动后台执行线程（或轻量队列）
  - 立即返回 task_id
- check 时：按 task_id 查询并返回状态

## 4. 文件级改动设计

### 4.1 `app.py`

1. `SpeechService` 从 WebGW 调用器改为本地推理任务编排器。
2. 将 `_call_webgw_api` 相关路径替换为本地推理调用。
3. 保持已有 UI wrapper 方法不变，降低界面层改动。
4. 统一启动入口，确保端口配置可控：使用 `GradioInterface.launch()` 或显式 `server_port=7860`。
5. 更新页面头部 HTML/CSS：
   - 标题区域改为紫蓝渐变背景。
   - 副标题使用指定两行文案。

### 4.2 `tab_uniaudio_demo.py`

1. `MingOmniTTSDemoTab` 构造改为依赖本地服务对象，而非 `webgw_url/api_key/app_id`。
2. `_submit_and_poll` 内部逻辑改为：
   - 调用本地 start
   - 轮询本地 check
   - 成功后直接读取本地音频结果（不再通过 URL+代理下载）
3. 保持现有参数拼装与 UI 结构，确保功能行为一致。

### 4.3 `tab_audio_instruct.py`

保持 UI 层基本不变，继续调用：

- `self.service.submit_instruct_task`
- `self.service.poll_instruct_task`

但其后端已切换为本地推理。

### 4.4 新增脚本

1. `start_app.sh`
   - 设置 HF 镜像环境变量。
   - 检测并结束占用 7860 的进程（无交互）。
   - 清理当前用户 GPU 进程。
   - `sleep 2`。
   - 启动主程序并固定 7860。

2. `scripts/download_models.sh`（建议）
   - 创建 `models/`。
   - 安装/检查 `huggingface_hub`。
   - 下载四个模型到 `models/` 下固定目录。
   - 支持重复执行。

## 5. 模型目录与下载规范

- 根目录：`/root/ming-uniaudio-demo/models`
- 每个模型单独子目录，命名与模型 ID 对齐。
- 启动时模型加载优先读取本地 `models/`。
- 若缺失模型目录，返回明确错误提示并指导执行下载脚本。

## 6. 错误处理与鲁棒性

1. 模型缺失：提示缺少的具体模型目录。
2. 音频预处理失败：返回“音频处理失败”并记录日志。
3. 推理异常：任务状态置为失败，轮询返回错误消息。
4. 轮询超时：保持既有 2 分钟策略（或配置化）。
5. 端口冲突：由 `start_app.sh` 在启动前自动处理。

## 7. 启动脚本行为细则

`start_app.sh` 预期流程：

1. `export HF_ENDPOINT=https://hf-mirror.com`
2. 检测 7860 占用 PID，仅结束该端口占用进程。
3. 通过 `nvidia-smi` 清理当前用户 GPU 进程（仅当前用户）。
4. `sleep 2`
5. 启动 `python app.py`（端口固定 7860）

## 8. UI 标题/副标题设计

- 标题与副标题容器共用紫蓝渐变背景（CSS linear-gradient）。
- 副标题精确替换为：
  - `webUI二次开发 by 科哥 | 技术微信：312088415 公众号：科哥玩AI`
  - `承诺永远开源使用 但是需要保留本人版权信息！`

## 9. 验证方案

基于仓库现状（无标准化 test/lint 配置），采用功能验证：

1. 执行模型下载脚本（首次）。
2. 执行 `start_app.sh`，确认 7860 可访问。
3. 逐项冒烟：
   - 基础能力：ASR/Edit/TTS 各 1 次。
   - 可控TTS：结构化/专家/JSON 至少各 1 次。
   - 综合能力：6 个任务类型各 1 次。
4. 重启验证：端口回收、GPU 清理流程、模型本地复用均正常。

## 10. 非目标

- 不新增与需求无关的功能重构。
- 不改变用户可见的核心交互流程（仍为提交+轮询体验）。
- 不引入额外远程依赖替代本地推理。
