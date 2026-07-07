# CBZ 传输翻译 — 实现计划

> **给执行 agent 的说明：** 推荐使用 superpowers:subagent-driven-development 逐任务实现。每个步骤使用 checkbox (`- [ ]`) 语法跟踪进度。

**目标：** 实现手机端 CBZ 章节上传到 PC 端 MTUI 服务端，使用 QT 翻译管道完成整章翻译后下载回手机。

**架构：** 服务端新增 `/cbz/*` 路由接收图片列表、后台翻译并打包 CBZ 返回；客户端新增 `CbzTranslationUploader` 管理上传/轮询/下载生命周期。

**技术栈：** Python/FastAPI（服务端），Kotlin/OkHttp（客户端）

---

## 文件结构

| 文件 | 职责 |
|------|------|
| **新建** `manga_translator/server/routes/cbz.py` | CBZ 上传/状态/下载端点 + 后台翻译线程 |
| **修改** `manga_translator/server/main.py` | 注册 cbz 路由 |
| **新建** `app/.../translator/CbzTranslationUploader.kt` | 管理 CBZ 任务生命周期（上传、轮询、下载、持久化） |
| **修改** `app/.../translator/MangaTranslatorUITranslator.kt` | 新增 `uploadCbz()`、`checkCbzTask()`、`downloadCbz()` HTTP 方法 |
| **修改** `app/.../ChapterTranslator.kt` | 新增 `sendChapterToPc()`、`syncCbzTasks()` |
| **修改** `domain/.../TranslationPreferences.kt` | 新增 `mtuiCbzTasks` 偏好键用于持久化 CBZ 任务 |
| **修改** `app/.../components/ChapterTranslationIndicator.kt` | 新增 `SEND_TO_PC` 枚举值 + 长按菜单 |
| **修改** `app/.../ui/manga/MangaScreenModel.kt` | 处理 `SEND_TO_PC` 动作 |
| **修改** `app/.../TranslationManager.kt` | 暴露 `sendChapterToPc()` 入口 |

---

### 任务 1：服务端 — 创建 CBZ 路由模块

**文件：**
- 新建：`D:\mtui\manga_translator\server\routes\cbz.py`

- [ ] **步骤 1：创建文件骨架和导入**

```python
"""
CBZ transfer translation endpoints.
Upload a chapter's images, translate via QT pipeline, download as CBZ.
"""
import asyncio
import json
import os
import secrets
import shutil
import threading
import traceback
import zipfile
from datetime import datetime, timezone

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from manga_translator.server.core.config_manager import parse_config
from manga_translator.server.core.logging_manager import add_log
from manga_translator.server.core.task_manager import (
    cleanup_after_request,
    get_global_translator,
)

router = APIRouter(prefix="/cbz", tags=["cbz"])

CBZ_TASKS_DIR = os.path.join("result", "cbz_tasks")
os.makedirs(CBZ_TASKS_DIR, exist_ok=True)

_tasks_lock = threading.Lock()


def _tasks_file() -> str:
    return os.path.join(CBZ_TASKS_DIR, "cbz_tasks.json")


def _load_tasks() -> dict:
    path = _tasks_file()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _save_tasks(tasks: dict):
    with open(_tasks_file(), "w", encoding="utf-8") as f:
        json.dump(tasks, f, ensure_ascii=False, indent=2)


def _task_dir(task_id: str) -> str:
    d = os.path.join(CBZ_TASKS_DIR, task_id)
    os.makedirs(d, exist_ok=True)
    return d


def _cbz_output_path(task_id: str) -> str:
    return os.path.join(_task_dir(task_id), "output.cbz")
```

- [ ] **步骤 2：实现后台翻译函数 `_process_cbz_task`**

在 `cbz.py` 中追加：

```python
def _process_cbz_task(task_id: str, image_paths: list, config_json: str, filenames: list):
    """后台任务：逐页翻译图片（workflow="normal"），打包为 CBZ。"""
    from PIL import Image

    with _tasks_lock:
        tasks = _load_tasks()
        if task_id not in tasks:
            return
        tasks[task_id]["status"] = "running"
        _save_tasks(tasks)

    try:
        conf = parse_config(config_json)
        # workflow="normal" 走 QT 同款渲染管道，不提取 JSON text_regions
        from manga_translator.server.request_extraction import prepare_translator_params
        prepare_translator_params(conf, "normal")

        translator = get_global_translator()

        translated_dir = os.path.join(_task_dir(task_id), "translated")
        os.makedirs(translated_dir, exist_ok=True)

        total = len(image_paths)
        for i, img_path in enumerate(image_paths):
            # 每页前清理 translator 内部状态，防止跨页残留
            cleanup_after_request()

            with _tasks_lock:
                tasks = _load_tasks()
                if task_id in tasks:
                    tasks[task_id]["translated_count"] = i
                    _save_tasks(tasks)

            try:
                from manga_translator.utils import open_pil_image
                pil_img = open_pil_image(img_path, eager=False)

                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    ctx = loop.run_until_complete(translator.translate(pil_img, conf))
                finally:
                    loop.close()
                    asyncio.set_event_loop(None)

                if ctx and ctx.result:
                    name = filenames[i] if i < len(filenames) else f"page_{i+1:03d}"
                    out_path = os.path.join(translated_dir, name)
                    ctx.result.save(out_path, "PNG")
                else:
                    add_log(f"CBZ task {task_id[:8]}: page {i+1} produced no result", "WARN")

            except Exception as e:
                add_log(f"CBZ task {task_id[:8]}: page {i+1} failed — {e}", "ERROR")

        # 打包 CBZ
        cbz_path = _cbz_output_path(task_id)
        with zipfile.ZipFile(cbz_path, "w", zipfile.ZIP_DEFLATED) as zf:
            translated_files = sorted(
                [f for f in os.listdir(translated_dir) if os.path.isfile(os.path.join(translated_dir, f))]
            )
            for fname in translated_files:
                zf.write(os.path.join(translated_dir, fname), fname)

        translated_count = len(os.listdir(translated_dir))
        with _tasks_lock:
            tasks = _load_tasks()
            if task_id in tasks:
                tasks[task_id]["status"] = "completed"
                tasks[task_id]["translated_count"] = translated_count
                _save_tasks(tasks)

        add_log(f"CBZ task {task_id[:8]}: completed ({translated_count}/{total} pages)", "INFO")

    except Exception as e:
        add_log(f"CBZ task {task_id[:8]}: failed — {e}", "ERROR")
        traceback.print_exc()
        with _tasks_lock:
            tasks = _load_tasks()
            if task_id in tasks:
                tasks[task_id]["status"] = "failed"
                tasks[task_id]["error"] = str(e)
                _save_tasks(tasks)
    finally:
        # 清理上传的临时图片
        for img_path in image_paths:
            try:
                if os.path.exists(img_path):
                    os.unlink(img_path)
            except Exception:
                pass
```

- [ ] **步骤 3：实现端点**

在 `cbz.py` 末尾追加：

```python
@router.post("/upload")
async def cbz_upload(
    req: Request,
    images: list[UploadFile] = File(...),
    config: str = Form("{}"),
    filenames: str = Form("[]"),
):
    """
    上传章节图片进行 CBZ 翻译。
    返回 task_id 用于轮询状态和下载结果。
    """
    try:
        filenames_list = json.loads(filenames) if filenames else []
    except json.JSONDecodeError:
        filenames_list = []

    if not images:
        raise HTTPException(400, detail="No images provided")

    task_id = secrets.token_hex(16)
    task_dir = _task_dir(task_id)

    image_paths = []
    for i, img in enumerate(images):
        ext = os.path.splitext(img.filename or ".png")[1] or ".png"
        if ext.lower() not in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"):
            ext = ".png"
        path = os.path.join(task_dir, f"upload_{i:04d}{ext}")
        content = await img.read()
        with open(path, "wb") as f:
            f.write(content)
        image_paths.append(path)
        if i >= len(filenames_list):
            filenames_list.append(f"page_{i+1:03d}{ext}")

    task = {
        "task_id": task_id,
        "status": "pending",
        "config": config,
        "filenames": filenames_list,
        "image_count": len(images),
        "translated_count": 0,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "error": None,
    }

    with _tasks_lock:
        tasks = _load_tasks()
        tasks[task_id] = task
        _save_tasks(tasks)

    thread = threading.Thread(
        target=_process_cbz_task,
        args=(task_id, image_paths, config, filenames_list),
        daemon=True,
    )
    thread.start()

    add_log(f"CBZ task {task_id[:8]}: {len(images)} images queued", "INFO")

    return JSONResponse({
        "task_id": task_id,
        "status": "pending",
        "image_count": len(images),
    })


@router.get("/tasks")
async def cbz_list_tasks():
    """列出所有 CBZ 任务。"""
    with _tasks_lock:
        tasks = _load_tasks()

    result = []
    for tid, t in sorted(tasks.items(), key=lambda x: x[1].get("created_at", ""), reverse=True):
        result.append({
            "task_id": tid,
            "status": t["status"],
            "image_count": t["image_count"],
            "translated_count": t["translated_count"],
            "created_at": t.get("created_at", ""),
        })
    return JSONResponse(result)


@router.get("/{task_id}")
async def cbz_task_status(task_id: str):
    """查询 CBZ 任务状态和进度。"""
    with _tasks_lock:
        tasks = _load_tasks()

    if task_id not in tasks:
        raise HTTPException(404, detail="Task not found")

    t = tasks[task_id]
    return JSONResponse({
        "task_id": task_id,
        "status": t["status"],
        "image_count": t["image_count"],
        "translated_count": t["translated_count"],
        "filenames": t.get("filenames", []),
        "created_at": t.get("created_at", ""),
        "error": t.get("error"),
    })


@router.get("/{task_id}/download")
async def cbz_download(task_id: str):
    """下载翻译完成的 CBZ 文件。"""
    with _tasks_lock:
        tasks = _load_tasks()

    if task_id not in tasks:
        raise HTTPException(404, detail="Task not found")

    t = tasks[task_id]
    if t["status"] != "completed":
        raise HTTPException(400, detail=f"Task not completed (status: {t['status']})")

    cbz_path = _cbz_output_path(task_id)
    if not os.path.exists(cbz_path):
        raise HTTPException(404, detail="CBZ file not found")

    filenames = t.get("filenames", [])
    # 用第一个文件名推断章节名
    chapter_hint = os.path.splitext(filenames[0])[0] if filenames else "translated"
    download_name = f"{chapter_hint}_translated.cbz"

    return FileResponse(
        cbz_path,
        media_type="application/zip",
        filename=download_name,
    )


@router.delete("/{task_id}")
async def cbz_delete(task_id: str):
    """删除 CBZ 任务及其文件。"""
    with _tasks_lock:
        tasks = _load_tasks()
        if task_id not in tasks:
            raise HTTPException(404, detail="Task not found")
        del tasks[task_id]
        _save_tasks(tasks)

    task_dir = _task_dir(task_id)
    try:
        shutil.rmtree(task_dir, ignore_errors=True)
    except Exception:
        pass

    return JSONResponse({"success": True})
```

- [ ] **步骤 4：验证文件无语法错误**

```
C:\Users\Vincent\Miniconda3\envs\manga-env\python.exe -c "import ast; ast.parse(open(r'D:\mtui\manga_translator\server\routes\cbz.py', encoding='utf-8').read()); print('OK')"
```

预期：`OK`

---

### 任务 2：服务端 — 注册 CBZ 路由

**文件：**
- 修改：`D:\mtui\manga_translator\server\main.py:318`

- [ ] **步骤 1：添加 import**

在 `main.py` 中找到 tasks 路由的 import 行（大约在文件开头其他 router import 附近），追加：

```python
from manga_translator.server.routes.cbz import router as cbz_router
```

- [ ] **步骤 2：注册路由**

在 `main.py` 的 `app.include_router(tasks_router)` 行（约第 318 行）之后追加：

```python
app.include_router(cbz_router)
```

- [ ] **步骤 3：验证服务能启动**

```bash
cd D:\mtui && timeout 5 python -c "from manga_translator.server.routes.cbz import router; print('Import OK')" 2>&1
```

预期：`Import OK`（无 import 错误）

---

### 任务 3：客户端 — TranslationPreferences 新增 CBZ 任务持久化

**文件：**
- 修改：`F:\File\mihon\TachiyomiAT-main\domain\src\main\java\tachiyomi\domain\translation\TranslationPreferences.kt`

- [ ] **步骤 1：添加 `mtuiCbzTasks` 偏好键**

在 `TranslationPreferences.kt` 的 `mtuiBackgroundTasks()` 方法下方追加：

```kotlin
fun mtuiCbzTasks() = preferenceStore.getString("mtui_cbz_tasks", "[]")
```

---

### 任务 4：客户端 — MangaTranslatorUITranslator 新增 CBZ HTTP 方法

**文件：**
- 修改：`F:\File\mihon\TachiyomiAT-main\app\src\main\java\eu\kanade\translation\translator\MangaTranslatorUITranslator.kt`

- [ ] **步骤 1：添加 `uploadCbz()` 方法**

在 `submitBackgroundTask()` 方法之后、`buildAuthenticatedGetRequest()` 之前插入：

```kotlin
/**
 * Upload chapter images to the CBZ translation endpoint.
 * Returns a task_id for polling.
 */
suspend fun uploadCbz(
    streams: List<Pair<String, () -> java.io.InputStream>>,
): String? {
    ensureSessionToken()

    val builder = MultipartBody.Builder()
        .setType(MultipartBody.FORM)
        .addFormDataPart("config", buildConfigJson())

    val filenames = org.json.JSONArray()
    for ((fileName, streamFn) in streams) {
        val imageBytes = withContext(Dispatchers.IO) { streamFn().readBytes() }
        val mediaType = guessMediaType(fileName)
        builder.addFormDataPart("images", fileName, imageBytes.toRequestBody(mediaType))
        filenames.put(fileName)
    }
    builder.addFormDataPart("filenames", filenames.toString())

    val endpoint = baseUrl.trimEnd('/') + "/cbz/upload"
    val request = buildAuthenticatedRequest(endpoint, builder.build())

    val response = try {
        okHttpClient.newCall(request).await()
    } catch (e: Exception) {
        throw Exception("MTUI CBZ upload failed: ${e.message}")
    }

    if (!response.isSuccessful) {
        val errorBody = response.body?.string()?.take(500) ?: "Unknown error"
        throw Exception("MTUI CBZ upload error ${response.code}: $errorBody")
    }

    val body = response.body?.string() ?: throw Exception("MTUI: Empty response")
    val json = JSONObject(body)
    val taskId = json.optString("task_id", "")
    return taskId.ifBlank { null }
}

/**
 * Check the status of a CBZ translation task.
 */
suspend fun checkCbzTask(taskId: String): JSONObject? {
    ensureSessionToken()

    val endpoint = baseUrl.trimEnd('/') + "/cbz/$taskId"
    val request = buildAuthenticatedGetRequest(endpoint)

    val response = try {
        okHttpClient.newCall(request).await()
    } catch (e: Exception) {
        logcat(LogPriority.WARN) { "MTUI: Failed to check CBZ task $taskId: ${e.message}" }
        return null
    }

    if (!response.isSuccessful) return null
    val body = response.body?.string() ?: return null
    return JSONObject(body)
}

/**
 * Download the completed CBZ file from a CBZ translation task.
 * Returns the raw bytes of the CBZ file, or null if not ready.
 */
suspend fun downloadCbz(taskId: String): ByteArray? {
    ensureSessionToken()

    val endpoint = baseUrl.trimEnd('/') + "/cbz/$taskId/download"
    val request = buildAuthenticatedGetRequest(endpoint)

    val response = try {
        okHttpClient.newCall(request).await()
    } catch (e: Exception) {
        logcat(LogPriority.WARN) { "MTUI: Failed to download CBZ $taskId: ${e.message}" }
        return null
    }

    if (!response.isSuccessful) return null
    return response.body?.bytes()
}
```

---

### 任务 5：客户端 — 新建 CbzTranslationUploader

**文件：**
- 新建：`F:\File\mihon\TachiyomiAT-main\app\src\main\java\eu\kanade\translation\CbzTranslationUploader.kt`

- [ ] **步骤 1：创建完整文件**

```kotlin
package eu.kanade.translation

import android.content.Context
import eu.kanade.translation.data.TranslationProvider
import eu.kanade.translation.translator.MangaTranslatorUITranslator
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import logcat.LogPriority
import logcat.logcat
import org.json.JSONArray
import org.json.JSONObject
import tachiyomi.domain.manga.model.Manga
import tachiyomi.domain.translation.TranslationPreferences
import java.io.File
import java.io.FileOutputStream

/**
 * Manages the lifecycle of CBZ translation tasks:
 *  - Uploading chapter images to the MTUI server
 *  - Polling for completion
 *  - Downloading the translated CBZ and replacing the local chapter
 */
class CbzTranslationUploader(
    private val context: Context,
    private val provider: TranslationProvider,
    private val preferences: TranslationPreferences,
) {

    data class CbzTask(
        val taskId: String,
        val mangaTitle: String,
        val sourceDirName: String,
        val chapterName: String,
        val chapterScanlator: String,
        val chapterDirPath: String,  // 章节图片目录，用于替换
    )

    /**
     * Upload a chapter for CBZ translation.
     * Returns the taskId, or null on failure.
     */
    suspend fun uploadChapter(
        translator: MangaTranslatorUITranslator,
        sourceDirName: String,
        manga: Manga,
        chapterName: String,
        chapterScanlator: String?,
        chapterDirPath: String,
        streams: List<Pair<String, () -> java.io.InputStream>>,
    ): String? {
        val taskId = translator.uploadCbz(streams) ?: return null

        val task = CbzTask(
            taskId = taskId,
            mangaTitle = manga.title,
            sourceDirName = sourceDirName,
            chapterName = chapterName,
            chapterScanlator = chapterScanlator ?: "",
            chapterDirPath = chapterDirPath,
        )
        addTask(task)

        logcat { "CbzUploader: Submitted '$chapterName' -> CBZ task $taskId" }
        return taskId
    }

    /**
     * Check all pending CBZ tasks and download completed ones.
     * Replaces the local chapter directory with the translated images.
     */
    suspend fun syncCompletedTasks(translator: MangaTranslatorUITranslator) {
        val tasks = getPendingTasks()
        if (tasks.isEmpty()) return

        logcat { "CbzUploader: Checking ${tasks.size} pending CBZ tasks..." }

        val completed = mutableListOf<CbzTask>()
        val failed = mutableListOf<CbzTask>()

        for (task in tasks) {
            try {
                val status = translator.checkCbzTask(task.taskId)
                if (status == null) continue

                val statusStr = status.optString("status", "unknown")
                when (statusStr) {
                    "completed" -> {
                        val cbzBytes = translator.downloadCbz(task.taskId)
                        if (cbzBytes != null) {
                            replaceChapterWithCbz(task, cbzBytes)
                            completed.add(task)
                        }
                    }
                    "failed" -> failed.add(task)
                    "running", "pending" -> { /* 继续等待 */ }
                }
            } catch (e: Exception) {
                logcat(LogPriority.WARN) { "CbzUploader: Error checking task ${task.taskId}: ${e.message}" }
            }
        }

        for (task in completed + failed) {
            removeTask(task.taskId)
        }

        if (completed.isNotEmpty()) {
            logcat { "CbzUploader: ${completed.size} CBZ tasks completed and applied" }
        }
        if (failed.isNotEmpty()) {
            logcat(LogPriority.WARN) { "CbzUploader: ${failed.size} CBZ tasks failed" }
        }
    }

    /**
     * Extract translated images from CBZ and overwrite the local chapter directory.
     */
    private fun replaceChapterWithCbz(task: CbzTask, cbzBytes: ByteArray) {
        try {
            // 将 CBZ 内容写入临时文件
            val tmpFile = File(context.cacheDir, "cbz_${task.taskId}.zip")
            FileOutputStream(tmpFile).use { it.write(cbzBytes) }

            // 解压覆盖章节目录
            val chapterDir = File(task.chapterDirPath)
            if (!chapterDir.exists()) {
                chapterDir.mkdirs()
            }

            java.util.zip.ZipInputStream(tmpFile.inputStream()).use { zis ->
                var entry = zis.nextEntry
                while (entry != null) {
                    if (!entry.isDirectory) {
                        val outFile = File(chapterDir, entry.name)
                        outFile.parentFile?.mkdirs()
                        FileOutputStream(outFile).use { fos ->
                            zis.copyTo(fos)
                        }
                    }
                    zis.closeEntry()
                    entry = zis.nextEntry
                }
            }

            tmpFile.delete()
            logcat { "CbzUploader: Replaced chapter '${task.chapterName}' with translated images" }
        } catch (e: Exception) {
            logcat(LogPriority.ERROR) { "CbzUploader: Failed to extract CBZ for ${task.chapterName}: ${e.message}" }
        }
    }

    fun getPendingTasks(): List<CbzTask> {
        val json = preferences.mtuiCbzTasks().get()
        return try {
            val arr = JSONArray(json)
            (0 until arr.length()).map { i ->
                val obj = arr.getJSONObject(i)
                CbzTask(
                    taskId = obj.getString("taskId"),
                    mangaTitle = obj.getString("mangaTitle"),
                    sourceDirName = obj.getString("sourceDirName"),
                    chapterName = obj.getString("chapterName"),
                    chapterScanlator = obj.optString("chapterScanlator", ""),
                    chapterDirPath = obj.optString("chapterDirPath", ""),
                )
            }
        } catch (e: Exception) {
            emptyList()
        }
    }

    private fun addTask(task: CbzTask) {
        val tasks = getPendingTasks().toMutableList()
        tasks.add(task)
        saveTaskList(tasks)
    }

    private fun removeTask(taskId: String) {
        val tasks = getPendingTasks().filter { it.taskId != taskId }
        saveTaskList(tasks)
    }

    private fun saveTaskList(tasks: List<CbzTask>) {
        val arr = JSONArray()
        for (task in tasks) {
            val obj = JSONObject()
            obj.put("taskId", task.taskId)
            obj.put("mangaTitle", task.mangaTitle)
            obj.put("sourceDirName", task.sourceDirName)
            obj.put("chapterName", task.chapterName)
            obj.put("chapterScanlator", task.chapterScanlator)
            obj.put("chapterDirPath", task.chapterDirPath)
            arr.put(obj)
        }
        preferences.mtuiCbzTasks().set(arr.toString())
    }
}
```

---

### 任务 6：客户端 — ChapterTranslator 新增 sendChapterToPc 和 syncCbzTasks

**文件：**
- 修改：`F:\File\mihon\TachiyomiAT-main\app\src\main\java\eu\kanade\translation\ChapterTranslator.kt`

- [ ] **步骤 1：添加 `cbzUploader` 属性**

在 `taskSyncManager` 的 lazy 初始化块之后追加：

```kotlin
private val cbzUploader by lazy {
    CbzTranslationUploader(context, provider, translationPreferences)
}
```

- [ ] **步骤 2：添加 `sendChapterToPc()` 方法**

在 `syncBackgroundTasks()` 方法之后追加：

```kotlin
/**
 * Send a chapter to the PC for CBZ translation.
 * Returns the taskId if successful, null otherwise.
 */
suspend fun sendChapterToPc(manga: Manga, chapter: Chapter): String? {
    val source = sourceManager.get(manga.source) as? HttpSource ?: return null

    val mtuiTranslator = TextTranslators.MANGA_TRANSLATOR_UI
        .build(translationPreferences, textRecognizer.language, textTranslator.toLang)
    if (mtuiTranslator !is MangaTranslatorUITranslator) return null

    val chapterPath = downloadProvider.findChapterDir(
        chapter.name, chapter.scanlator, manga.title, source
    ) ?: return null

    val streams = getChapterPages(chapterPath)
    if (streams.isEmpty()) return null

    val sourceDirName = provider.getSourceDirName(source)
    // chapterPath 的绝对路径用于后续替换
    val chapterDirPath = chapterPath.uri.path ?: ""

    return cbzUploader.uploadChapter(
        translator = mtuiTranslator,
        sourceDirName = sourceDirName,
        manga = manga,
        chapterName = chapter.name,
        chapterScanlator = chapter.scanlator,
        chapterDirPath = chapterDirPath,
        streams = streams,
    )
}

/**
 * Check all pending CBZ tasks and sync completed ones.
 * Call this when the app opens.
 */
suspend fun syncCbzTasks() {
    val mtuiTranslator = TextTranslators.MANGA_TRANSLATOR_UI
        .build(translationPreferences, textRecognizer.language, textTranslator.toLang)
    if (mtuiTranslator !is MangaTranslatorUITranslator) return
    cbzUploader.syncCompletedTasks(mtuiTranslator)
}

/**
 * Returns the count of pending CBZ tasks.
 */
fun getPendingCbzTaskCount(): Int {
    return cbzUploader.getPendingTasks().size
}
```

---

### 任务 7：客户端 — TranslationManager 暴露 CBZ 入口

**文件：**
- 修改：`F:\File\mihon\TachiyomiAT-main\app\src\main\java\eu\kanade\translation\TranslationManager.kt`

- [ ] **步骤 1：添加 `sendChapterToPc` 方法**

在 `translateChapter()` 方法之后追加：

```kotlin
suspend fun sendChapterToPc(manga: Manga, chapter: Chapter): String? {
    return translator.sendChapterToPc(manga, chapter)
}

suspend fun syncCbzTasks() {
    translator.syncCbzTasks()
}

fun getPendingCbzTaskCount(): Int {
    return translator.getPendingCbzTaskCount()
}
```

---

### 任务 8：客户端 — UI 菜单新增 SEND_TO_PC 动作

**文件：**
- 修改：`F:\File\mihon\TachiyomiAT-main\app\src\main\java\eu\kanade\presentation\manga\components\ChapterTranslationIndicator.kt`
- 修改：`F:\File\mihon\TachiyomiAT-main\app\src\main\java\eu\kanade\tachiyomi\ui\manga\MangaScreenModel.kt`

- [ ] **步骤 1：扩展 `ChapterTranslationAction` 枚举**

修改 `ChapterTranslationIndicator.kt` 第 39-43 行：

```kotlin
enum class ChapterTranslationAction {
    START,
    CANCEL,
    DELETE,
    SEND_TO_PC,
}
```

- [ ] **步骤 2：在 `NotTranslatedIndicator` 中增加长按菜单**

将 `NotTranslatedIndicator`（约第 76-101 行）改为：

```kotlin
@Composable
private fun NotTranslatedIndicator(
    enabled: Boolean,
    modifier: Modifier = Modifier,
    onClick: (ChapterTranslationAction) -> Unit,
) {
    var isMenuExpanded by remember { mutableStateOf(false) }
    Box(
        modifier = modifier
            .size(IconButtonTokens.StateLayerSize)
            .commonClickable(
                enabled = enabled,
                hapticFeedback = LocalHapticFeedback.current,
                onLongClick = { isMenuExpanded = true },
                onClick = { onClick(ChapterTranslationAction.START) },
            )
            .secondaryItemAlpha(),
        contentAlignment = Alignment.Center,
    ) {
        Icon(
            painter = painterResource(R.drawable.ic_translate_circle),
            contentDescription = stringResource(ATMR.strings.manga_translate),
            modifier = Modifier.size(IndicatorSize),
            tint = MaterialTheme.colorScheme.onSurfaceVariant,
        )

        DropdownMenu(expanded = isMenuExpanded, onDismissRequest = { isMenuExpanded = false }) {
            DropdownMenuItem(
                text = { Text(text = stringResource(MR.strings.action_start)) },
                onClick = {
                    onClick(ChapterTranslationAction.START)
                    isMenuExpanded = false
                },
            )
            DropdownMenuItem(
                text = { Text(text = "发送到 PC 翻译") },
                onClick = {
                    onClick(ChapterTranslationAction.SEND_TO_PC)
                    isMenuExpanded = false
                },
            )
        }
    }
}
```

- [ ] **步骤 3：在 `ErrorIndicator` 中增加长按菜单**

同样为 `ErrorIndicator`（约第 185-209 行）添加相同的下拉菜单结构。

- [ ] **步骤 4：在 `MangaScreenModel.kt` 处理 `SEND_TO_PC` 动作**

在 `runChapterTranslationActions()` 方法（约第 732 行）的 `when (action)` 块中，于 `DELETE` 分支之后追加：

```kotlin
ChapterTranslationAction.SEND_TO_PC -> {
    if (item.downloadState != Download.State.DOWNLOADED) return
    val manga = successState?.manga ?: return
    screenModelScope.launchNonCancellable {
        try {
            val taskId = translationManager.sendChapterToPc(manga, item.chapter)
            if (taskId != null) {
                val context = context // 需要在 ScreenModel 中持有 context 引用
                android.widget.Toast.makeText(
                    context,
                    "已发送到 PC 翻译 (task: ${taskId.take(8)}...)",
                    android.widget.Toast.LENGTH_SHORT
                ).show()
            } else {
                android.widget.Toast.makeText(
                    context,
                    "发送失败：无法连接到 PC",
                    android.widget.Toast.LENGTH_SHORT
                ).show()
            }
        } catch (e: Exception) {
            logcat(LogPriority.ERROR, e)
            android.widget.Toast.makeText(
                context,
                "发送失败：${e.message}",
                android.widget.Toast.LENGTH_SHORT
            ).show()
        }
    }
}
```

注意：需要在 `MangaScreenModel` 中添加 `context` 访问方式。如果已有 context 引用，直接使用；否则通过依赖注入获取。

---

### 任务 9：客户端 — app 启动时同步 CBZ 任务

**文件：**
- 修改：`F:\File\mihon\TachiyomiAT-main\app\src\main\java\eu\kanade\tachiyomi\ui\manga\MangaScreenModel.kt`（或更合适的启动入口）

- [ ] **步骤 1：在合适位置调用 `syncCbzTasks()`**

在 `TranslationManager` 初始化或 app 启动时调用。查找 `syncBackgroundTasks()` 的调用位置，在其旁边添加：

```kotlin
translationManager.syncCbzTasks()
```

如果在 `MangaScreenModel` 中调用 `syncBackgroundTasks()`，则在该调用后追加。

（具体调用位置视现有 `syncBackgroundTasks()` 的调用点而定，agent 执行时需要先搜索确认。）

---

### 任务 10：验证 — 检查改动是否完整

- [ ] **步骤 1：检查服务端文件语法**

```bash
C:\Users\Vincent\Miniconda3\envs\manga-env\python.exe -c "import ast; ast.parse(open(r'D:\mtui\manga_translator\server\routes\cbz.py', encoding='utf-8').read()); print('cbz.py OK')"
```

- [ ] **步骤 2：检查服务端 main.py 导入**

```bash
cd D:\mtui && python -c "from manga_translator.server.main import app; print('main.py OK, routes:', [r.path for r in app.routes if 'cbz' in r.path])"
```

预期：打印出 CBZ 相关路由路径

- [ ] **步骤 3：检查客户端编译**

```bash
cd F:\File\mihon\TachiyomiAT-main && ./gradlew :app:compileDevDebugKotlin 2>&1 | tail -20
```

预期：BUILD SUCCESSFUL
