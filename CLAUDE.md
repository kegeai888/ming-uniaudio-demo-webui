# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目定位

这是一个基于 Gradio 的 Ming UniAudio 演示应用，主仓库负责前端交互与 WebGW 代理调用；`Ming-omni-tts/` 目录提供模型相关实现与示例代码。

- 主应用入口：`app.py`
- 开发热重载入口：`run_dev_server.py`
- UniAudio 综合能力页签：`tab_uniaudio_demo.py`
- 可控 TTS 页签：`tab_audio_instruct.py`
- 模型/Tokenizer 相关代码：`Ming-omni-tts/`

---

## 本仓库常用命令

### 1) 环境准备

```bash
pip install -r requirements.txt
```

如需运行 `Ming-omni-tts/` 子目录示例，再安装其依赖：

```bash
pip install -r Ming-omni-tts/requirements.txt
```

### 2) 配置环境变量

先复制模板并填写：

```bash
cp .secret.example .secret
```

关键变量（来自 `.secret.example`）：
- `WEB_GW_API_URL`
- `WEB_GW_API_KEY`
- `WEB_GW_APP_ID`
- `DUMP_REQS`
- `USE_INTRANET_API`（当前仅支持 `false`）

### 3) 启动与开发

```bash
python app.py
```

开发热重载：

```bash
python run_dev_server.py
```

### 4) 模型侧示例（子项目）

```bash
python Ming-omni-tts/cookbooks/test.py
```

### 5) Docker（来自 `Ming-omni-tts/README.md`）

拉取镜像并启动：

```bash
docker pull yongjielv/ming_uniaudio:v1.1
docker run -it --gpus all yongjielv/ming_uniaudio:v1.1 /bin/bash
```

源码构建：

```bash
docker build -t Ming-omni-tts:v1.1 -f ./docker/ming_uniaudio.dockerfile .
docker run -it --gpus all Ming-omni-tts:v1.1 /bin/bash
```

---

## 关于 build/lint/test 的现状

本仓库当前**没有**显式配置以下内容：
- 无 Makefile
- 无 pytest 配置（`pytest.ini`/`tox.ini`）
- 无 lint 配置文件（如 ruff/flake8/mypy）
- 无 CI 工作流文件

因此不要臆造 `build/lint/test` 命令。当前可执行验证以应用启动与子项目示例脚本为主（见上方命令）。

---

## 高层架构（Big Picture）

### A. 主链路：Gradio UI -> SpeechService -> WebGW

`app.py` 内核心是两层：
1. `SpeechService`：
   - 统一封装 WebGW 请求 `_call_webgw_api`
   - 负责任务 submit/poll（ASR/Edit/TTS/Instruct）
   - 负责音频 base64 编解码与返回格式适配
2. `GradioInterface`：
   - 组装 Blocks + 多 Tab UI
   - 将按钮/输入事件绑定到 `SpeechService` 包装方法
   - 使用轮询计数器（每 2 秒）检查异步任务状态

### B. `tab_uniaudio_demo.py` 是独立调用栈

`MingOmniTTSDemoTab` 不走 `SpeechService` 的 submit/poll，而是自己直接发 WebGW 请求：
- `call_name=submit_task`
- `call_name=poll_task`
- `call_name=get_audio`（代理下载音频，处理 gzip+base64）

这条链路与 `app.py` 内基础 ASR/Edit/TTS 链路并行存在。

### C. `tab_audio_instruct.py` 是可控 TTS 业务层

- 负责结构化模式/专家模式/JSON 模式的参数组织
- 通过 `self.service.submit_instruct_task` / `poll_instruct_task` 与 `SpeechService` 通信
- UI 通过 `gr.Examples` 和动态可见性切换参数区

### D. `Ming-omni-tts/` 子目录定位

该目录包含模型结构、tokenizer、文本归一化和 cookbook 示例；在当前 demo 运行中，主路径偏向远程 WebGW 服务调用，而非本地直接加载大模型权重。

---

## 关键实现约束与坑位

1. **`.secret` 是运行前置条件**
   - 未配置 `WEB_GW_API_URL/KEY/APP_ID` 会直接失败。

2. **日志可能很大**
   - `DUMP_REQS=true` 会打印请求 payload（含较大字段，如音频 base64），排查问题有用，但日志膨胀明显。

3. **音频预处理是“按文件名启发式”**
   - 仅当文件名是 `audio.wav` 才自动转 16k/mono；其他上传文件默认跳过预处理。

4. **轮询超时策略固定**
   - 多处采用 `60 * 2s` 的轮询窗口，超时后给出失败提示。

5. **临时音频目录会被清理**
   - `temp_audio/` 会定期删旧文件（保留上限），调试时注意文件可用期。

6. **`GRADIO_APP_HOST/PORT` 的实际生效点**
   - `GradioInterface.launch()` 使用了环境变量，但主程序当前直接调用 `gradio_interface.demo.queue(...).launch()`；若要强制 host/port，需要统一入口调用方式。

7. **系统依赖**
   - `pydub` 依赖 ffmpeg；缺失时音频处理会报错。

---

## 对后续 Claude 的工作建议（仓库特定）

- 先确认本次改动落在哪条链路：
  - `app.py` 的 `SpeechService`/`GradioInterface`
  - `tab_uniaudio_demo.py` 的独立 WebGW 流程
  - `tab_audio_instruct.py` 的参数拼装与轮询
- 涉及接口问题优先检查：
  1) `.secret` 配置
  2) WebGW 返回结构（`resultObj.result` 是对象还是字符串）
  3) base64/gzip 音频解码路径
- 若改动超过 3 个文件，先拆任务再改。
