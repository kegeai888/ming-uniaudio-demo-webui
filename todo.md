# todo.md

## 1. 本轮二次开发总览（已完成）

本项目已从“主要依赖远端 WebGW”扩展为“可本地推理可用”的演示形态，重点完成了：

- 本地 ASR 从占位实现升级为可用的 `faster-whisper` 推理。
- 保持原有 Gradio 任务契约不变（前端无需改调用协议）。
- 修复 ASR 输出繁体问题，统一转为简体中文。
- 修复“智能编辑”中英文指令混入结果文本的问题。
- 扩展常见英文编辑指令规则（append/prepend/replace/delete/remove 等）。
- 将 worktree 开发内容合并到主干并验证运行。
- 将模型目录直接移动到主干 `models/`（规避 `cp` 双份占用导致空间不足）。
- 修复启动日志中的 Gradio 参数告警（`play_audio` 入参不匹配）。

---

## 2. 关键代码改动记录

### 2.1 本地 ASR 可用化（核心）

**目标**：替换占位 ASR 报错，实现真实转写。
**原则**：不改现有 UI/轮询契约。

**主要实现**（`local_infer_service.py`）：
- 新增 ASR 懒加载模型逻辑：`_ensure_asr_model()`
  - 使用 `faster_whisper.WhisperModel`。
  - 支持环境变量：
    - `LOCAL_ASR_MODEL`（默认 `small`）
    - `LOCAL_ASR_DEVICE`（默认 `cuda`，不可用回退 `cpu`）
    - `LOCAL_ASR_COMPUTE_TYPE`（CPU 下自动从 `float16` 回退 `int8`）
- `_run_local_asr()` 改为真实 `transcribe`。
- 新增 `_map_asr_exception()`，将底层异常统一映射为用户可读中文错误。

### 2.2 ASR 输出繁转简

**问题**：识别结果出现繁体。
**修复**：新增 OpenCC 转换（`t2s`）并在 ASR 输出后处理。

**主要实现**（`local_infer_service.py`）：
- 新增 `_to_simplified_chinese()`。
- `_run_local_asr()` 中对文本统一转简体。
- 依赖更新：`requirements.txt` 增加 `opencc-python-reimplemented`。

### 2.3 智能编辑英文指令污染输出修复

**问题**：如 `insert 'xxx' at the end` 会把 `insert/at the end` 当作内容进入结果。
**修复策略**：编辑规则优先，命中规则时直接文本编辑，不走模型自由生成。

**主要实现**（`local_infer_service.py`）：
- 新增 `_apply_rule_based_edit()`，支持：
  - 追加：`insert|append|add '...' at the end`
  - 前插：`insert|prepend|add '...' at the beginning|start`
  - 替换：`replace 'a' with 'b'`
  - 删除：`delete|remove '...'`
- `_run_local_edit()` 改为先规则后模型。

### 2.4 启动流程与日志告警修复

**问题**：`start_app.sh` 启动后出现 Gradio `UserWarning`（回调参数不匹配）。
**修复**（`app.py`）：
- `play_audio(self, content)` 改为 `play_audio(self)`，与 `inputs=[]` 事件绑定一致。

**结果**：启动日志已不再出现该告警。

### 2.5 主干模型目录同步

**问题**：`cp` 同步模型到主干时，出现空间不足（`No space left on device`/`Disk quota exceeded`）。
**处理**：改为 `mv` 直接移动 worktree 的 `models/` 到主干，避免双份占用。

---

## 3. 契约与兼容性确认

以下对外行为保持不变（前端侧兼容）：

- `start_asr`：返回 `task_id` 或 `"错误: ..."`
- `check_asr`：返回 `(status, text_or_none)`，状态语义保持 `pending/done/错误`
- Edit 仍复用 ASR；ASR 失败时保留降级逻辑
- 轮询节奏/超时策略维持原有模式

---

## 4. 运维经验与踩坑

1. **端口环境变量**
   生效项是 `GRADIO_APP_PORT`（非 `GRADIO_SERVER_PORT`）。

2. **端口占用清理**
   某些环境无 `fuser`，可使用 `ss`/`lsof` 辅助定位并结束进程。

3. **大文件同步策略**
   同盘迁移优先 `mv`，避免 `cp` 导致瞬时双倍占用。

4. **日志排查优先级**
   - 先确认是否旧进程旧日志。
   - 再区分 warning 与 error，避免误判。

5. **音频处理依赖**
   - `pydub` 依赖 ffmpeg，缺失会影响预处理链路。

---

## 5. 回归验证清单（建议每次发布前执行）

- [ ] 启动主程序，确认监听端口正常。
- [ ] ASR：上传音频，确认返回简体中文结果。
- [ ] 编辑：
  - [ ] 中文自然语言编辑可用
  - [ ] 英文规则指令（append/prepend/replace/delete）输出正确
- [ ] TTS：参考音频 + 文本合成可出音频。
- [ ] 日志中无 `Traceback`/`Exception`/`Error`。
- [ ] 模型目录完整（`models/` 下四个子目录齐全）。

---

## 6. 当前已知限制（后续可继续优化）

- 轮询超时窗口目前是固定策略。
- 音频预处理存在文件名启发式条件（仅特定命名触发）。
- 本地模型首次加载有冷启动开销。

---

## 7. 维护建议

- 任何跨 3+ 文件改动先列任务清单再改。
- 涉及接口问题时优先检查：
  1) `.secret` 配置
  2) 返回结构字段是否变化
  3) 音频 base64/gzip 解码路径
- 新增编辑规则时，优先补充规则测试样例，避免回归到“指令混入正文”问题。

---

## 8. 代码托管与发布信息

- GitHub Owner: `kegeai888`
- GitHub Repo: `ming-uniaudio-demo-webui`
- 仓库地址：`https://github.com/kegeai888/ming-uniaudio-demo-webui`
- 推送策略：过滤大文件目录（如 `models/`、运行缓存目录），仅提交代码与文档。
