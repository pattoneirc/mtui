# 漫画翻译项目修改文档

本次修改围绕 **翻译速度与准确度提升**、**安全加固**、**资源泄漏修复**、**翻译器 Bug 修复**、**配置与构建改进** 五个方向展开，共修改 30+ 个文件。所有修改均针对本地 LMStudio 模型使用场景优化。

---

## 一、翻译速度与准确度提升（核心目标）

针对本地 LMStudio 模型偶发超时频繁、译文语言混杂的问题，做了两项关键改进。

### 1.1 重试策略升级 — 指数退避 + 抖动

**文件**: [manga_translator/translators/openai.py](file:///d:/mtui/manga_translator/translators/openai.py)

**问题**: 原重试逻辑使用固定 sleep，LMStudio 本地模型在并发或冷启动时偶发超时频繁，固定间隔重试容易撞上同一波拥塞；且质量校验失败时也会重建 curl_cffi 会话，无谓消耗。

**修改**:
- 新增 `import random` 和 `from ..utils.retry import is_retryable_api_error`
- 新增 `_should_rebuild_client(error) -> bool` 方法：仅在网络层错误（连接重置/TLS 握手失败等）时重建 curl_cffi 会话，质量校验失败不重建
- 新增 `_retry_backoff_sleep(attempt) -> float` 方法：实现指数退避 + 抖动
  - 基础退避：`min(base * 2^attempt, max_delay)`
  - 抖动：`+ random.uniform(0, base)`
  - 本地模型默认参数：base=1s, max_delay=30s
- 替换 5 处重试点（`translate` / `_translate_with_split` / `_translate_completion` 等路径）的固定 sleep 为新策略

**收益**: 本地模型超时重试更平滑，避免雪崩；质量校验失败时省去会话重建开销。

### 1.2 语言占比校验修复

**文件**: [manga_translator/manga_translator.py](file:///d:/mtui/manga_translator/manga_translator.py)

**问题**: `_check_target_language_ratio` 方法存在两个 Bug：
1. `len(text) <= 10` 的区域门槛 — 短文本直接跳过校验，导致短句译文语言错误也能通过
2. `min_ratio` 配置项未实际使用 — 配置了 `post_check_target_lang_threshold` 但代码里用的是硬编码阈值

**修改**:
- 重写 `_check_target_language_ratio` 方法：
  - 移除 `<= 10` 阈值，所有译文（长度 ≥ 3）都参与校验
  - 接入 `config.translator.post_check_target_lang_threshold` 作为 `min_ratio`
  - 按 region 逐条统计目标语言占比（用 py3langid 检测）
  - 返回 per-region 的统计结果，便于上层精确定位失败区域
- 修改 5 个调用点，统一使用 `config.translator.post_check_target_lang_threshold`

**配套配置**（用户需确认）:
- `enable_post_translation_check` 必须为 `true`，否则校验不生效
- `post_check_target_lang_threshold` 建议值 `0.7`（目标语言占比 ≥ 70% 才通过）

**收益**: 译文语言错误（如 LMStudio 偶发输出日文/英文）能被准确捕获并触发重试。

---

## 二、安全加固

### 2.1 pickle 反序列化 RCE 防护

**文件**: [manga_translator/server/streaming.py](file:///d:/mtui/manga_translator/server/streaming.py), [manga_translator/server/sent_data_internal.py](file:///d:/mtui/manga_translator/server/sent_data_internal.py)

**问题**: `sent_data_internal.py` 的 `fetch_data` 用 `pickle.loads(await response.read())` 反序列化服务端返回的字节流。pickle 可执行任意代码，若 executor 被攻破或流量被篡改，直接 RCE。

**修改**:
- `streaming.py` 新增 `_RestrictedUnpickler(pickle.Unpickler)` 类：
  - 重写 `find_class(module, name)`，仅放行基础内置类型（dict/list/tuple/str/int 等）和 `PIL.Image.Image`
  - 其他全局类抛出 `pickle.UnpicklingError`
- 新增 `_safe_loads(data: bytes)` 函数
- `sent_data_internal.py` 改用 `_safe_loads` 替代 `pickle.loads`
- `streaming.py` 的 `notify` 函数内 `transform_to_bytes` 调用也改用 `_safe_loads`

**注**: 早期实现中 `_ALLOWED` 字典字面量因混合 set/dict 语法导致 SyntaxError，已修复（`_ALLOWED` 实际未被 `find_class` 使用，是死代码，已删除）。

### 2.2 全局认证中间件

**文件**: [manga_translator/server/main.py](file:///d:/mtui/manga_translator/server/main.py)

**修改**:
- 新增 `_PUBLIC_PATH_PREFIXES` 白名单（如 `/login`、`/register`、健康检查等公共路径）
- 新增 `global_auth_middleware` 函数，对所有非白名单路径强制认证
- 默认 Web 监听地址从 `0.0.0.0` 改为 `127.0.0.1`（[args.py](file:///d:/mtui/manga_translator/args.py)），避免误暴露到公网

### 2.3 CORS 配置化

**文件**: [manga_translator/server/main.py](file:///d:/mtui/manga_translator/server/main.py)

**修改**:
- CORS 来源可通过环境变量 `MT_CORS_ORIGINS` 配置（逗号分隔）
- 默认 `allow_credentials=False`，避免凭证泄漏到任意来源

### 2.4 默认管理员密码随机化

**文件**: [manga_translator/server/core/account_service.py](file:///d:/mtui/manga_translator/server/core/account_service.py)

**问题**: 原默认管理员密码为固定值，部署后用户忘记修改会被默认密码爆破。

**修改**:
- `create_default_admin(password: Optional[str] = None)` 签名变更
- 未传入 password 时生成 16 字符随机密码并记录到日志（提示用户立即修改）

### 2.5 密码比较防时序攻击

**文件**: [manga_translator/server/routes/web.py](file:///d:/mtui/manga_translator/server/routes/web.py)

**修改**:
- `if password == user_access.get('user_password', ''):` 改为 `hmac.compare_digest(password, user_access.get('user_password', ''))`
- 防止通过响应时间差逐字符爆破密码

### 2.6 路径遍历防护

**文件**: [manga_translator/server_paths.py](file:///d:/mtui/manga_translator/server_paths.py)

**修改**:
- 新增 `is_path_within_user_resources(path: str) -> bool` 函数
- 用 `Path.resolve()` 解析符号链接与 `..` 相对段，再与 `USER_RESOURCES_DIR` 比较
- 防止用户传入 `../../etc/passwd` 之类的路径越权访问

---

## 三、资源泄漏修复

### 3.1 ONNX 会话泄漏

**文件**: [manga_translator/inpainting/inpainting_lama_mpe.py](file:///d:/mtui/manga_translator/inpainting/inpainting_lama_mpe.py)

**问题**: LaMa-MPE 切换到 PyTorch fallback 时，原 ONNX session 未释放，GPU/CPU 内存泄漏。

**修改**:
- 在 fallback 路径前显式释放 ONNX session：
  ```python
  if hasattr(self, 'session'):
      try:
          del self.session
      except Exception:
          pass
      self.backend = 'torch'
  ```

### 3.2 GPU 显存清理缺失

**文件**: [manga_translator/ocr/common.py](file:///d:/mtui/manga_translator/ocr/common.py), [manga_translator/detection/default.py](file:///d:/mtui/manga_translator/detection/default.py)

**问题**: 多处异常处理分支是空 `pass`，GPU 显存未清理。

**修改**:
- `ocr/common.py` 两处空 `pass` 改为 `torch.cuda.empty_cache()`
- `detection/default.py` 一处空 `pass` 改为 `torch.cuda.empty_cache()`

### 3.3 进程退出跳过 atexit 钩子

**文件**: [desktop_qt_ui/main.py](file:///d:/mtui/desktop_qt_ui/main.py)

**问题**: 用 `os._exit(ret)` 强制退出会跳过所有 `atexit` 钩子，导致临时文件、日志缓冲未刷新。

**修改**:
- 在 `os._exit(ret)` 前手动运行 atexit 钩子：
  ```python
  try:
      import atexit
      atexit._run_exitfuncs()
  except Exception as e:
      print(f"运行 atexit 钩子时出错: {e}", file=sys.stderr)
  ```

### 3.4 Photoshop 子进程未杀死

**文件**: [manga_translator/utils/photoshop_export.py](file:///d:/mtui/manga_translator/utils/photoshop_export.py)

**问题**:
1. 临时文件名固定（`.ps_inpainted.png`），多线程并发会互相覆盖
2. Photoshop 子进程异常时未 kill，残留进程占用 Photoshop 实例

**修改**:
- 临时文件加 UUID 后缀：`f".ps_inpainted_{_uid}.png"`
- `process = None` 在 try 块开头初始化
- finally 块中 `process.kill()` + `process.wait(timeout=5)` 确保子进程退出

---

## 四、翻译器 Bug 修复

### 4.1 Sakura 翻译器多处修复

**文件**: [manga_translator/translators/sakura.py](file:///d:/mtui/manga_translator/translators/sakura.py)

**修改**:
1. **`detect_and_caculate_repeats` 修复**:
   - 新增 `count = 1` 和 `pattern = ''` 默认值，避免未初始化变量
   - `len(s) < 2` 时提前返回，避免索引越界
   - 返回类型注解改为 5-tuple

2. **`choice.text` 空值崩溃修复**:
   - `'text' in choice` 改为 `hasattr(choice, 'text') and choice.text is not None`
   - 避免 OpenAI 兼容协议下 choice 无 text 字段时崩溃

3. **服务端错误耗尽后行为修正**:
   - 原代码耗尽重试后返回原文（静默失败），改为 `raise Exception` 上抛
   - 让上层重试逻辑能感知失败

4. **API Key 硬编码修复**:
   - `self.client.api_key = "sk-114514"` 改为从 `keys.SAKURA_API_KEY` 读取
   - [keys.py](file:///d:/mtui/manga_translator/translators/keys.py) 新增：
     ```python
     SAKURA_API_KEY = os.getenv('SAKURA_API_KEY', 'sk-114514')  # SAKURA API Key（本地模型默认占位符）
     ```

### 4.2 翻译器并发安全

**文件**: [manga_translator/translators/common.py](file:///d:/mtui/manga_translator/translators/common.py)

**问题**:
1. `_translate_with_split` 的并发分支用 `asyncio.gather` 同时翻译多个分片，共享状态未保护
2. `merge_glossary_to_file` 多协程并发写文件，read-modify-write 竞态会丢条目

**修改**:
- 新增 `import threading`
- `__init__` 中新增 `self._split_lock = asyncio.Lock()`
- `_translate_with_split` 并发分支从 `asyncio.gather` 改为 `async with self._split_lock:` 串行化
- 新增模块级 `_glossary_file_lock = threading.Lock()`
- `merge_glossary_to_file` 文件写入段用 `with _glossary_file_lock:` 保护

### 4.3 重试计数双倍自增

**文件**: [manga_translator/translators/openai_hq.py](file:///d:/mtui/manga_translator/translators/openai_hq.py), [manga_translator/translators/gemini.py](file:///d:/mtui/manga_translator/translators/gemini.py), [manga_translator/translators/gemini_hq.py](file:///d:/mtui/manga_translator/translators/gemini_hq.py)

**问题**: 三个翻译器的失败分支里都有 `attempt += 1`，但 while 循环开头已经自增了，导致重试计数双倍增长，提前耗尽重试次数。

**修改**:
- 删除失败分支里的 `attempt += 1`（3 个文件 × 3 处 = 9 处）
- 加注释说明：`# attempt 已在 while 开头自增，此处不再重复自增（避免双倍计数）`

---

## 五、配置与构建改进

### 5.1 PIL DecompressionBomb 防护可配置

**文件**: [manga_translator/utils/generic.py](file:///d:/mtui/manga_translator/utils/generic.py)

**问题**: 原 `Image.MAX_IMAGE_PIXELS = None` 直接关闭防护，恶意超大图可撑爆内存。

**修改**:
- 默认保留 PIL 内置上限（约 89478485 像素 ≈ 8K×8K）
- 通过环境变量 `PIL_MAX_IMAGE_PIXELS` 控制：
  - 未设置：用 PIL 默认值
  - `0`：完全关闭防护（不推荐，仅在受信任输入时用）
  - 正整数：用该值作为上限

### 5.2 桌面 UI 缓存优化

**文件**: [desktop_qt_ui/app_logic.py](file:///d:/mtui/desktop_qt_ui/app_logic.py)

**修改**:
- `_update_translation_map` 新增 `_translation_map_cache` 实例属性，避免每次重读 JSON
- `on_file_completed` 加 TODO 注释：主线程 I/O 待后续迁移到 worker 线程（原计划重构 `TranslationWorker`，因回归风险高降级为 TODO）

### 5.3 .gitignore 规范化

**文件**: [.gitignore](file:///d:/mtui/.gitignore)

**修改**: 新建 `.gitignore`，覆盖：
- Python（`__pycache__`、`*.pyc`、venv）
- 测试与覆盖率
- IDE（`.vscode`、`.idea`）
- 敏感文件（`.env`、`server/data/`）
- 模型文件（`*.onnx`、`*.pt`、`*.ckpt`）
- OS 文件（`.DS_Store`、`Thumbs.db`）

### 5.4 paddleocr_vl_patcher 消除 sys.modules 污染

**文件**: [manga_translator/ocr/paddleocr_vl_patcher.py](file:///d:/mtui/manga_translator/ocr/paddleocr_vl_patcher.py)

**问题**: 原代码 `sys.modules['transformers.models.ernie4_5'] = sys.modules[__name__]` 全局污染 sys.modules，影响其他依赖 transformers 的代码。

**修改**:
- `__init__.py` 改为最小内容（仅注释），自动检测并覆盖旧版的 `__init__.py`
- `register_ernie_modules` 重写：用 `types.ModuleType` 直接创建虚拟包并设置 `__path__`，取代原 `__import__('__init__')` hack
- 幂等注册，已注册则跳过

### 5.5 locale 文件 key 对齐

**文件**: `manga_translator/server/locale/` 下 6 个语言文件

**问题**: 多语言文件 key 不一致，部分新增条目只在部分语言中存在，导致切换语言后显示英文回退。

**修改**: 6 个语言文件全部对齐到 1105 个 key：
- `zh_CN.json` +2
- `zh_TW.json` +10
- `en_US.json` +1
- `ja_JP.json` +12
- `ko_KR.json` +12
- `es_ES.json` +12

涵盖 `label_theme`、`label_ui_language`、`Person Entry`、`Start JSON Translation`、YOLO 标签导入、AI 上色历史页数、API Keys 校验提示等新增条目。

---

## 六、配套配置说明

以下配置项用户需在 `config.yaml` 或运行时配置中确认：

| 配置项 | 建议值 | 说明 |
|--------|--------|------|
| `enable_post_translation_check` | `true` | 必须启用，否则语言校验不生效 |
| `post_check_target_lang_threshold` | `0.7` | 目标语言占比阈值，低于此值触发重试 |

环境变量：

| 变量名 | 默认 | 说明 |
|--------|------|------|
| `SAKURA_API_KEY` | `sk-114514` | Sakura 本地模型 API Key |
| `MT_CORS_ORIGINS` | 空 | CORS 允许来源（逗号分隔） |
| `PIL_MAX_IMAGE_PIXELS` | PIL 默认 | PIL DecompressionBomb 上限 |

---

## 七、修改统计

| 方向 | 文件数 | 关键改动 |
|------|--------|----------|
| 翻译速度/准确度 | 2 | 重试策略、语言校验 |
| 安全加固 | 6 | pickle 防护、auth、CORS、密码、路径遍历 |
| 资源泄漏 | 5 | ONNX、GPU、atexit、PS 进程 |
| 翻译器 Bug | 6 | Sakura、并发安全、重试计数 |
| 配置与构建 | 5+ | .gitignore、PIL、locale、paddleocr |
| **合计** | **30+** | |

---

## 八、回归测试建议

修改后建议至少跑通以下场景：

1. **本地 LMStudio 翻译**: 单页漫画翻译端到端，验证重试策略不卡死
2. **语言校验**: 故意构造 LMStudio 输出错误语言的译文（如改 prompt），验证能被拦截
3. **CBZ 远程翻译**: 上传章节 → 轮询 → 下载替换全流程
4. **多线程翻译**: 并发翻译多个章节，验证 glossary 文件不丢条目
5. **服务端启动**: 验证默认管理员密码生成、CORS、auth 中间件
6. **PSD 导出**: 导出 PSD 文件，验证临时文件清理、Photoshop 进程退出
7. **多语言切换**: 切换 zh_CN / en_US / ja_JP，验证无英文回退

---

*文档生成时间: 2026-07-05*
*项目路径: d:\mtui*
