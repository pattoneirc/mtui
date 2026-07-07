# CBZ 章节翻译 — 服务端技术文档

> **版本**: 2026-06 (v2 — 单线程 FIFO 重构)
> **集成对象**: TachiyomiAT Android 客户端 → Manga Translator UI (MTUI) 服务端
> **数据流**: 客户端上传章节图片 → 服务端翻译 → 打包 CBZ → 客户端轮询下载

---

## 目录

1. [架构总览](#1-架构总览)
2. [路由端点](#2-路由端点)
3. [核心后台流程](#3-核心后台流程-process_cbz_task)
4. [线程模型演进](#4-线程模型演进)
5. [配置闭环](#5-配置闭环)
6. [错误处理](#6-错误处理)
7. [与普通翻译 API 的异同](#7-与普通翻译-api-的异同)
8. [性能与监控](#8-性能与监控)

---

## 1. 架构总览

```
┌─────────────────────────────┐         ┌─────────────────────────────────┐
│     TachiyomiAT 客户端       │  HTTP   │     MTUI 服务端 (FastAPI)       │
│                             │◄───────►│                                 │
│  ChapterTranslator          │         │  routes/cbz.py                  │
│    └→ sendChapterToPc()     │  POST   │    └→ /cbz/upload              │
│    └→ pollAndSyncTask()     │  GET    │    └→ /cbz/{task_id}           │
│                             │  GET    │    └→ /cbz/{task_id}/download  │
│  CbzTranslationUploader     │         │                                 │
│    └→ uploadChapter()       │         │  _cbz_executor (单线程 FIFO)     │
│    └→ syncCompletedTasks()  │         │    └→ _process_cbz_task()       │
│    └→ replaceChapterWithCbz │         │       └→ get_global_translator()│
└─────────────────────────────┘         └─────────────────────────────────┘
```

### 关键文件

| 文件 | 行数 | 职责 |
|------|------|------|
| `routes/cbz.py` | ~491 | CBZ 路由 + 后台翻译逻辑 |
| `core/task_manager.py` | ~420 | 全局翻译器管理、线程池、上下文清理 |
| `request_extraction.py` | ~250 | 翻译参数准备、工作流分发 |

---

## 2. 路由端点

### 2.1 `POST /cbz/upload` — 多图片上传

```python
# 文件: routes/cbz.py  L227-287
# Request: multipart/form-data
#   - images: UploadFile[]  (多张图片文件)
#   - config: str          (JSON, 客户端翻译配置)
#   - filenames: str       (JSON 数组, 原始文件名列表)
# Response: { task_id, status, image_count }
```

**处理流程**:
1. 解析 `filenames` JSON 数组
2. 将每张图片保存到 `result/cbz_tasks/{task_id}/upload_NNNN.{ext}`
3. 创建任务记录 → 初始状态 `pending`
4. 提交到 `_cbz_executor.submit(_process_cbz_task, ...)` → 立即返回 `task_id`
5. 后台任务开始翻译

### 2.2 `POST /cbz/upload-cbz` — 整包 CBZ 上传

```python
# routes/cbz.py  L293-405
# Request: multipart/form-data
#   - cbz_file: UploadFile  (整个 .cbz 文件)
#   - config: str           (JSON)
# Response: { task_id, status, image_count, original_filename }
```

**处理流程**:
1. 将上传的 CBZ 文件保存到临时目录
2. 使用 `zipfile.ZipFile` 解压所有图片
3. 提取的图片存入 `result/cbz_tasks/{task_id}/`
4. 创建任务记录 → 提交到 `_cbz_executor`
5. 清理临时 CBZ 文件

### 2.3 `GET /cbz/tasks` — 任务列表

```python
# routes/cbz.py  L409-421
```

返回所有 CBZ 任务（按创建时间倒序），每项包含: `task_id`, `status`, `image_count`, `translated_count`, `created_at`

### 2.4 `GET /cbz/{task_id}` — 任务状态查询

```python
# routes/cbz.py  L425-440
```

返回单个任务详情: `status`, `image_count`, `translated_count`, `filenames`, `error`

### 2.5 `GET /cbz/{task_id}/download` — 下载翻译结果

```python
# routes/cbz.py  L444-474
```

- 仅 `status == "completed"` 时可下载
- 返回 `result/cbz_tasks/{task_id}/output.cbz`
- `Content-Disposition` 文件名: `{原始名}_translated.cbz`
- 若原 CBZ 名不可用，从第一个文件名推导

### 2.6 `DELETE /cbz/{task_id}` — 删除任务

```python
# routes/cbz.py  L478-491
```

删除任务记录和对应的临时文件目录。

---

## 3. 核心后台流程 `_process_cbz_task`

```
┌─────────────────────────────────────────────────┐
│ _process_cbz_task(task_id, image_paths,          │
│                   config_json, filenames)         │
├─────────────────────────────────────────────────┤
│ 1. 状态 → "running"                              │
│ 2. parse_config(config_json)                     │
│ 3. prepare_translator_params(conf, "normal")     │
│ 4. translator = get_global_translator()          │
│ 5. 逐页:                                        │
│      a. cleanup_after_request()                  │
│      b. open_pil_image(img_path)                 │
│      c. asyncio loop → translator.translate()    │
│      d. ctx.result 保存到 translated/ 目录       │
│      e. 记录 translated_count                    │
│ 6. zipfile.ZipFile → output.cbz                  │
│ 7. 状态 → "completed"                            │
└─────────────────────────────────────────────────┘
```

### 3.1 逐页翻译 (L85-132)

```python
for i, img_path in enumerate(image_paths):
    cleanup_after_request()                    # 清理中间状态
    
    with _tasks_lock:
        tasks[task_id]["translated_count"] = i  # 更新进度
    
    # 在新事件循环中调用翻译器
    ctx = loop.run_until_complete(translator.translate(pil_img, conf))
    
    # 保存结果：自动识别格式
    save_format = {'.jpg': 'JPEG', '.png': 'PNG', ...}.get(ext, 'PNG')
    
    # RGBA→JPEG 时白底压平
    if save_format == 'JPEG' and img_to_save.mode == 'RGBA':
        bg = Image.new('RGB', img_to_save.size, (255, 255, 255))
        bg.paste(img_to_save, mask=img_to_save.split()[3])
        img_to_save = bg
    
    img_to_save.save(out_path, save_format)
```

### 3.2 CBZ 打包 (L129-137)

```python
cbz_path = _cbz_output_path(task_id)
with zipfile.ZipFile(cbz_path, "w", zipfile.ZIP_DEFLATED) as zf:
    translated_files = sorted(os.listdir(translated_dir))
    for fname in translated_files:
        zf.write(os.path.join(translated_dir, fname), fname)
```

### 3.3 状态持久化

任务状态存储在 `result/cbz_tasks/cbz_tasks.json`：

```json
{
  "492542e7...": {
    "task_id": "492542e7...",
    "status": "completed",
    "config": "{...}",
    "filenames": ["001.jpg", "002.jpg", ...],
    "image_count": 72,
    "translated_count": 72,
    "created_at": "2026-06-01T12:00:00+00:00",
    "error": null,
    "original_cbz_name": "ch_001.cbz"
  }
}
```

---

## 4. 线程模型演进

### 4.1 当前架构 (v2)

```
CBZ 专用线程池（独立于普通 API）：
  _cbz_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cbz_")
```

| 特性 | 说明 |
|------|------|
| 并发度 | 1（单线程 FIFO 队列） |
| 提交方式 | `_cbz_executor.submit(_process_cbz_task, ...)` |
| 顺序保证 | **严格 FIFO** — 先提交先翻译 |
| 互斥机制 | 无锁设计 — 单线程天然串行 |

### 4.2 历史版本对比

| 版本 | 机制 | 问题 |
|------|------|------|
| v0 (原始) | `threading.Thread(target=..., daemon=True)` | 无并发控制，多任务并行争抢翻译器 |
| v1 (重构) | `get_executor()` 共享线程池 + `threading.Lock()` | "release unlocked lock" 竞态；与普通 API 争线程；顺序不确定 |
| **v2 (当前)** | **专用单线程池** | FIFO 有序，无锁无竞态，不干扰普通 API |

### 4.3 为什么不用共享线程池

`get_executor()` 返回的线程池是**普通翻译 API** 也使用的（通过 `run_in_translator_thread`）。CBZ 任务与之共享线程会导致：

1. CBZ 长任务（数分钟）占满线程，阻塞普通翻译请求
2. 普通短任务提前拿到互斥锁，打乱 CBZ 执行顺序
3. `finally` 块中的锁释放逻辑在异常路径下产生竞态

---

## 5. 配置闭环

### 5.1 配置传递路径

```
Android App 设置              MTUI 服务端
┌──────────────────┐         ┌────────────────────┐
│ translatorEngine  │  HTTP  │ parse_config(json)  │
│ target_lang       │───JSON──▶ Config.translator   │
│ source_lang       │         │ Config.render       │
│ llmApiBase        │         │ ...                 │
│ llmApiKey         │         │                     │
│ llmModel          │         │ prepare_translator   │
└──────────────────┘         │ _params(conf,       │
                              │   "normal")         │
                              └────────────────────┘
```

### 5.2 客户端生成的配置 JSON

```json
{
  "translator": {
    "translator": "openai_hq",
    "target_lang": "CHS",
    "source_lang": "JPN",
    "user_api_base": "http://192.168.31.153:1234/v1",
    "user_api_model": "qwen2.5-vl-7b-instruct",
    "user_api_key": "sk-xxx..."
  }
}
```

### 5.3 服务端解析

`parse_config()` 将 JSON 恢复为 `Config` 对象，其 `translator` 属性包含所有翻译引擎参数（engine 名称、API 地址、模型名等）。`prepare_translator_params()` 从中提取：

- `conf.translator.translator` → 选择翻译器引擎
- `conf.translator.target_lang` → 目标语言
- `conf.translator.source_lang` → 源语言
- `conf.translator.user_api_base` → OpenAI API 基地址
- `conf.translator.user_api_model` → 模型名
- `conf.translator.user_api_key` → API Key

### 5.4 工作流 "normal" 的特殊处理

```python
# request_extraction.py L265-340
# "normal" 工作流专用于 CBZ 翻译：
# - 关闭 CLI 标志（load_text, translate_json_only, template 等）
# - 关闭 replace_translation、use_gpu、enable_template_alignment
# - 保留 attempts（重试次数）和 font_path
# - 透传 translator 参数（engine、API key、语言等）
```

---

## 6. 错误处理

### 6.1 异常分类

| 异常类型 | 处理方式 | 状态标记 |
|----------|----------|----------|
| 翻译单页失败 | 内层 try-except 捕获，日志警告，**继续处理下一页** | 不改变任务状态 |
| 翻译全部完成但打包失败 | 外层 except 捕获 → 标记 `failed` | `status = "failed"`, `error = str(e)` |
| 翻译器初始化失败（如模型加载） | 外层 except 捕获 → 标记 `failed` | `status = "failed"` |
| 客户端网络中断 | `downloadCbz` 抛出异常 → `syncCompletedTasks` 跳过 | 任务保留在 pending 列表，下次轮询重试 |

### 6.2 临时文件清理

```python
finally:
    for img_path in image_paths:
        try:
            if os.path.exists(img_path):
                os.unlink(img_path)
        except Exception:
            pass
```

无论任务成功还是失败，`finally` 块确保删除所有上传的临时图片。

### 6.3 并发安全

单线程池天然消除了所有并发问题，无需互斥锁或信号量。任务记录使用 `_tasks_lock` 保护（`threading.Lock()`），只用于 `_load_tasks()` / `_save_tasks()` 的原子读写。

---

## 7. 与普通翻译 API 的异同

| 特性 | 普通 API (`/translate/...`) | CBZ 翻译 (`/cbz/...`) |
|------|---------------------------|----------------------|
| **线程池** | `translation_executor` (默认 3 线程) | `_cbz_executor` (单线程) |
| **信号量** | `translation_semaphore` (asyncio.Semaphore) | 无（线程池天然控制并发） |
| **工作流** | `"save_json"`（提取 JSON text_regions） | `"normal"`（渲染到图片） |
| **后台执行** | 同步 API 调用，等待结果 | `_cbz_executor.submit(...)` → 异步轮询 |
| **结果格式** | JSON（text_regions + 翻译） | CBZ 文件（图片直接渲染翻译） |
| **模型复用** | 相同 `get_global_translator()` | 相同 `get_global_translator()` |
| **请求频率** | 用户交互触发，通常 1-3 并发 | 批量多章，排入 FIFO 队列 |

### 7.1 核心差异：渲染管道

```
普通 API:
  翻译 → 提取 OCR text_regions → 返回 JSON
  (文本坐标 + 翻译文本，客户端合成)

CBZ 翻译:
  翻译 → 图像渲染（擦拭+填充+文字渲染）→ 保存为图片 → 打包 CBZ
  (结果已经渲染到图片上，客户端直接替换)
```

CBZ 翻译使用 `workflow="normal"` 触发完整 Qt UI 管线，包括检测 → OCR → 翻译 → 修复 → 渲染的完整流程。普通 API 的 `save_json` 模式只返回文本坐标和翻译文本。

---

## 8. 性能与监控

### 8.1 日志格式

```
[INFO] [GLOBAL] CBZ task 492542e7: 开始翻译（单线程队列）
[INFO] [GLOBAL] CBZ task 492542e7: ✅ page 63/72 "030__002.jpg" 翻译完成
[INFO] [GLOBAL] CBZ task 492542e7: 所有页面翻译完毕，开始打包 CBZ
[INFO] [GLOBAL] CBZ task 492542e7: completed (72/72 pages)
[ERROR] [GLOBAL] CBZ task 492542e7: page 12 failed - ...
```

每页完成均有明确日志。打包失败时输出 `traceback.print_exc()`。

### 8.2 并发限制

- `_cbz_executor` 池大小固定为 1，排队任务数无上限
- 长时间运行（大章节可能有 100+ 页）不应影响其他路由的响应
- 临时文件随任务自动清理，使用 `secrets.token_hex(16)` 防冲突

### 8.3 磁盘使用

```
result/cbz_tasks/
  ├── cbz_tasks.json                # 任务元数据
  ├── 492542e7.../                  # 单任务目录
  │   ├── upload_0000.jpg           # 原始图片
  │   ├── upload_0001.jpg
  │   ├── translated/               # 翻译后图片
  │   │   ├── 001.jpg
  │   │   ├── 002.jpg
  │   │   └── ...
  │   └── output.cbz               # 翻译完成的 CBZ
  └── 61e67416.../
      └── ...
```

任务通过 DELETE API 或自然到期清理。
