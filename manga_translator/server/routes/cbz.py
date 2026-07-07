"""
CBZ transfer translation endpoints.
Upload a chapter's images, translate via QT pipeline, download as CBZ.

服务端 v3 — 修复清单：
- S1: 任务超时保护（MAX_TASK_DURATION_SEC）
- S2: 协作式取消（worker 周期性检查取消标志）
- S3: PIL Image / ctx 资源显式释放（cleanup_context）
- S4: 任务记录 TTL 自动清理（启动时 + 周期性）
- S5: translated_count 语义统一（始终表示"已完成页数"）
- S6: 失败页列表 failed_pages 返回给客户端
- S7: 任务完成/失败后清理 translated_dir 中间产物
- S10: 不再调用 cleanup_after_request（避免与 translation_executor 竞态）
- S11: _save_tasks 原子写入（tmp + os.replace）
- 新功能: SSE 进度推送端点 /cbz/{task_id}/events
"""
import asyncio
import concurrent.futures
import io
import json
import os
import re
import secrets
import shutil
import threading
import time
import traceback
import zipfile
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from manga_translator.server.core.config_manager import parse_config
from manga_translator.server.core.logging_manager import add_log
from concurrent.futures import ThreadPoolExecutor

from manga_translator.server.core.task_manager import (
    cleanup_after_request,
    get_global_translator,
)

router = APIRouter(prefix="/cbz", tags=["cbz"])

CBZ_TASKS_DIR = os.path.join("result", "cbz_tasks")
os.makedirs(CBZ_TASKS_DIR, exist_ok=True)

# ── 常量 ────────────────────────────────────────────────────────────────────
# S1: 单个 CBZ 任务最长执行时间（2 小时），超过则标记 failed
MAX_TASK_DURATION_SEC = 2 * 60 * 60
# S4: 已完成任务记录的 TTL（默认 24 小时），过期自动清理
COMPLETED_TASK_TTL_SEC = 24 * 60 * 60
# S4: 后台清理循环间隔（10 分钟）
CLEANUP_INTERVAL_SEC = 10 * 60
# S4: 启动时清理"running"状态的残留任务（进程上次崩溃的痕迹）
RESET_STALE_RUNNING_ON_STARTUP = True

_tasks_lock = threading.Lock()
_cbz_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cbz_")
_cbz_futures: dict[str, concurrent.futures.Future] = {}
_cbz_futures_lock = threading.Lock()

# S2: 协作式取消标志集合
_cancelled_tasks: set[str] = set()
_cancelled_lock = threading.Lock()

# SSE 订阅者：task_id -> list[asyncio.Queue]
_sse_subscribers: dict[str, list[asyncio.Queue]] = {}
_sse_lock = threading.Lock()


def _cleanup_task_files(task_id: str):
    with _tasks_lock:
        tasks = _load_tasks()
        if task_id in tasks:
            del tasks[task_id]
            _save_tasks(tasks)
    task_dir = os.path.join(CBZ_TASKS_DIR, task_id)
    try:
        if os.path.exists(task_dir):
            shutil.rmtree(task_dir, ignore_errors=True)
    except Exception:
        pass
    add_log(f"CBZ task {task_id[:8]}: 文件已清理")


def _tasks_file() -> str:
    return os.path.join(CBZ_TASKS_DIR, "cbz_tasks.json")


def _load_tasks() -> dict:
    path = _tasks_file()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            add_log(f"CBZ tasks file corrupted, starting fresh", "WARN")
            return {}
    return {}


def _save_tasks(tasks: dict):
    """S11: 原子写入 — 先写临时文件，再 os.replace 替换原文件。"""
    path = _tasks_file()
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(tasks, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _task_dir(task_id: str) -> str:
    d = os.path.join(CBZ_TASKS_DIR, task_id)
    os.makedirs(d, exist_ok=True)
    return d


def _cbz_output_path(task_id: str) -> str:
    return os.path.join(_task_dir(task_id), "output.cbz")


def _is_task_cancelled(task_id: str) -> bool:
    with _cancelled_lock:
        return task_id in _cancelled_tasks


def _mark_task_cancelled(task_id: str):
    with _cancelled_lock:
        _cancelled_tasks.add(task_id)


def _clear_task_cancelled(task_id: str):
    with _cancelled_lock:
        _cancelled_tasks.discard(task_id)


def _emit_event(task_id: str, event_type: str, data: dict):
    with _sse_lock:
        subscribers = _sse_subscribers.get(task_id, [])
        for q in subscribers:
            try:
                q.put_nowait({"event": event_type, "data": json.dumps(data, ensure_ascii=False)})
            except asyncio.QueueFull:
                pass


def _subscribe(task_id: str) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    with _sse_lock:
        _sse_subscribers.setdefault(task_id, []).append(q)
    return q


def _unsubscribe(task_id: str, q: asyncio.Queue):
    with _sse_lock:
        if task_id in _sse_subscribers:
            try:
                _sse_subscribers[task_id].remove(q)
            except ValueError:
                pass
            if not _sse_subscribers[task_id]:
                del _sse_subscribers[task_id]


def _cleanup_expired_tasks():
    now = time.time()
    with _tasks_lock:
        tasks = _load_tasks()
        to_remove = []
        for tid, t in tasks.items():
            if t.get("status") in ("completed", "failed"):
                created = t.get("created_at", "")
                try:
                    created_ts = datetime.fromisoformat(created).timestamp()
                except (ValueError, TypeError):
                    created_ts = now - COMPLETED_TASK_TTL_SEC - 1
                if now - created_ts > COMPLETED_TASK_TTL_SEC:
                    to_remove.append(tid)
        for tid in to_remove:
            del tasks[tid]
        if to_remove:
            _save_tasks(tasks)

    try:
        if os.path.isdir(CBZ_TASKS_DIR):
            for d in os.listdir(CBZ_TASKS_DIR):
                if d == "cbz_tasks.json" or d.endswith(".tmp"):
                    continue
                tid = d
                with _tasks_lock:
                    tasks = _load_tasks()
                    if tid in tasks:
                        continue
                task_dir = os.path.join(CBZ_TASKS_DIR, tid)
                if os.path.isdir(task_dir):
                    try:
                        mtime = os.path.getmtime(task_dir)
                        if now - mtime > COMPLETED_TASK_TTL_SEC:
                            shutil.rmtree(task_dir, ignore_errors=True)
                            add_log(f"CBZ: cleaned orphan dir {tid[:8]}")
                    except OSError:
                        pass
    except Exception as e:
        add_log(f"CBZ cleanup orphan dirs failed: {e}", "WARN")

    if to_remove:
        add_log(f"CBZ: cleaned {len(to_remove)} expired task records")


def _cleanup_loop():
    while True:
        try:
            _cleanup_expired_tasks()
        except Exception as e:
            add_log(f"CBZ cleanup loop error: {e}", "ERROR")
        time.sleep(CLEANUP_INTERVAL_SEC)


def _reset_stale_running_tasks():
    if not RESET_STALE_RUNNING_ON_STARTUP:
        return
    with _tasks_lock:
        tasks = _load_tasks()
        changed = False
        for tid, t in tasks.items():
            if t.get("status") in ("running", "pending"):
                old_status = t.get("status")
                t["status"] = "failed"
                t["error"] = "Server restarted while task was in progress"
                changed = True
                add_log(f"CBZ task {tid[:8]}: reset stale {old_status} -> failed", "WARN")
        if changed:
            _save_tasks(tasks)


_reset_stale_running_tasks()
_cleanup_thread = threading.Thread(target=_cleanup_loop, daemon=True, name="cbz-cleanup")
_cleanup_thread.start()


def _process_cbz_task(task_id: str, image_paths: list, config_json: str, filenames: list):
    """Background task: translate each page with workflow='normal' and pack into CBZ."""
    from PIL import Image

    start_time = time.time()
    failed_pages: list[dict] = []

    with _tasks_lock:
        tasks = _load_tasks()
        if task_id not in tasks:
            return
        tasks[task_id]["status"] = "running"
        tasks[task_id]["failed_pages"] = []
        _save_tasks(tasks)
    _emit_event(task_id, "status", {"status": "running"})

    try:
        add_log(f"CBZ task {task_id[:8]}: 开始翻译（单线程队列）")
        _emit_event(task_id, "log", {"message": "开始翻译"})

        conf = parse_config(config_json)
        from manga_translator.server.request_extraction import prepare_translator_params
        prepare_translator_params(conf, "normal")

        translator = get_global_translator()

        translated_dir = os.path.join(_task_dir(task_id), "translated")
        os.makedirs(translated_dir, exist_ok=True)

        total = len(image_paths)
        completed_count = 0

        for i, img_path in enumerate(image_paths):
            if time.time() - start_time > MAX_TASK_DURATION_SEC:
                raise TimeoutError(f"Task exceeded {MAX_TASK_DURATION_SEC}s timeout")
            if _is_task_cancelled(task_id):
                add_log(f"CBZ task {task_id[:8]}: 取消信号收到，停止后续翻译", "WARN")
                _emit_event(task_id, "cancelled", {"message": "用户取消"})
                break

            with _tasks_lock:
                tasks = _load_tasks()
                if task_id not in tasks:
                    add_log(f"CBZ task {task_id[:8]}: 任务记录已删除，停止翻译", "WARN")
                    return
                tasks[task_id]["translated_count"] = completed_count
                _save_tasks(tasks)
            _emit_event(task_id, "progress", {
                "current": i + 1, "total": total, "completed": completed_count,
            })

            ctx = None
            pil_img = None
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
                    name = filenames[i] if i < len(filenames) else f"page_{i+1:03d}.png"
                    out_path = os.path.join(translated_dir, name)

                    ext = os.path.splitext(name)[1].lower()
                    save_format = {
                        '.jpg': 'JPEG', '.jpeg': 'JPEG',
                        '.png': 'PNG',
                        '.webp': 'WEBP',
                        '.bmp': 'BMP',
                        '.gif': 'GIF',
                        '.tiff': 'TIFF', '.tif': 'TIFF',
                    }.get(ext, 'PNG')

                    img_to_save = ctx.result
                    bg = None
                    if save_format == 'JPEG' and img_to_save.mode == 'RGBA':
                        bg = Image.new('RGB', img_to_save.size, (255, 255, 255))
                        bg.paste(img_to_save, mask=img_to_save.split()[3])
                        img_to_save = bg

                    img_to_save.save(out_path, save_format)
                    completed_count += 1
                    add_log(f"CBZ task {task_id[:8]}: ✅ page {i+1}/{total} \"{name}\" 翻译完成", "INFO")
                else:
                    add_log(f"CBZ task {task_id[:8]}: ⚠ page {i+1} produced no result", "WARN")
                    failed_pages.append({"page": i + 1, "name": filenames[i] if i < len(filenames) else f"page_{i+1}", "error": "no result"})

            except Exception as e:
                add_log(f"CBZ task {task_id[:8]}: page {i+1} failed - {e}", "ERROR")
                failed_pages.append({
                    "page": i + 1,
                    "name": filenames[i] if i < len(filenames) else f"page_{i+1}",
                    "error": str(e),
                })
            finally:
                if ctx is not None:
                    try:
                        from manga_translator.server.core.task_manager import cleanup_context
                        cleanup_context(ctx)
                    except Exception:
                        pass
                if pil_img is not None:
                    try:
                        pil_img.close()
                    except Exception:
                        pass

        if _is_task_cancelled(task_id):
            with _tasks_lock:
                tasks = _load_tasks()
                if task_id in tasks:
                    tasks[task_id]["status"] = "failed"
                    tasks[task_id]["error"] = "Task cancelled by user"
                    tasks[task_id]["translated_count"] = completed_count
                    tasks[task_id]["failed_pages"] = failed_pages
                    _save_tasks(tasks)
            _emit_event(task_id, "status", {"status": "failed", "error": "cancelled"})
            return

        if completed_count == 0:
            raise RuntimeError("All pages failed to translate")

        add_log(f"CBZ task {task_id[:8]}: 翻译完毕 ({completed_count}/{total} 成功)，开始打包 CBZ")
        _emit_event(task_id, "log", {"message": f"打包中 ({completed_count}/{total} 成功)"})

        cbz_path = _cbz_output_path(task_id)
        with zipfile.ZipFile(cbz_path, "w", zipfile.ZIP_DEFLATED) as zf:
            translated_files = sorted(
                [f for f in os.listdir(translated_dir) if os.path.isfile(os.path.join(translated_dir, f))]
            )
            for fname in translated_files:
                zf.write(os.path.join(translated_dir, fname), fname)

        with _tasks_lock:
            tasks = _load_tasks()
            if task_id in tasks:
                tasks[task_id]["status"] = "completed"
                tasks[task_id]["translated_count"] = completed_count
                tasks[task_id]["failed_pages"] = failed_pages
                _save_tasks(tasks)

        add_log(f"CBZ task {task_id[:8]}: completed ({completed_count}/{total} pages, {len(failed_pages)} failed)", "INFO")
        _emit_event(task_id, "status", {
            "status": "completed",
            "translated_count": completed_count,
            "failed_count": len(failed_pages),
        })

    except Exception as e:
        add_log(f"CBZ task {task_id[:8]}: failed - {e}", "ERROR")
        traceback.print_exc()
        with _tasks_lock:
            tasks = _load_tasks()
            if task_id in tasks and tasks[task_id].get("status") != "completed":
                tasks[task_id]["status"] = "failed"
                tasks[task_id]["error"] = str(e)
                tasks[task_id]["failed_pages"] = failed_pages
                _save_tasks(tasks)
        _emit_event(task_id, "status", {"status": "failed", "error": str(e)})
    finally:
        for img_path in image_paths:
            try:
                if os.path.exists(img_path):
                    os.unlink(img_path)
            except Exception:
                pass
        try:
            translated_dir = os.path.join(_task_dir(task_id), "translated")
            if os.path.isdir(translated_dir):
                shutil.rmtree(translated_dir, ignore_errors=True)
        except Exception:
            pass
        _clear_task_cancelled(task_id)
        _emit_event(task_id, "done", {})


@router.post("/upload")
async def cbz_upload(
    req: Request,
    images: list[UploadFile] = File(...),
    config: str = Form("{}"),
    filenames: str = Form("[]"),
):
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
        "failed_pages": [],
    }

    with _tasks_lock:
        tasks = _load_tasks()
        tasks[task_id] = task
        _save_tasks(tasks)

    future = _cbz_executor.submit(_process_cbz_task, task_id, image_paths, config, filenames_list)
    with _cbz_futures_lock:
        _cbz_futures[task_id] = future

    add_log(f"CBZ task {task_id[:8]}: {len(images)} images queued", "INFO")

    return JSONResponse({
        "task_id": task_id,
        "status": "pending",
        "image_count": len(images),
    })


@router.post("/upload-cbz")
async def cbz_upload_cbz(
    req: Request,
    file: UploadFile = File(...),
    config: str = Form("{}"),
):
    if not file.filename or not file.filename.lower().endswith(".cbz"):
        raise HTTPException(400, detail="File must have .cbz extension")

    content = await file.read()
    if len(content) == 0:
        raise HTTPException(400, detail="Empty file")

    task_id = secrets.token_hex(16)
    task_dir = _task_dir(task_id)

    IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".avif", ".tiff", ".tif"}

    extracted_images = []

    try:
        with zipfile.ZipFile(io.BytesIO(content), "r") as zf:
            all_entries = zf.namelist()
            image_entries = []
            for entry in all_entries:
                if entry.endswith("/"):
                    continue
                ext = os.path.splitext(entry)[1].lower()
                if ext in IMAGE_EXTS:
                    image_entries.append(entry)

            if not image_entries:
                shutil.rmtree(task_dir, ignore_errors=True)
                raise HTTPException(400, detail="No image files found in the CBZ archive")

            image_entries.sort(key=lambda x: [
                int(c) if c.isdigit() else c.lower()
                for c in re.split(r'(\d+)', x)
            ])

            for entry_name in image_entries:
                safe_name = os.path.basename(entry_name)
                if not safe_name:
                    safe_name = entry_name.replace("/", "_").replace("\\", "_")

                target_path = os.path.join(task_dir, safe_name)

                counter = 1
                while os.path.exists(target_path):
                    name_base, name_ext = os.path.splitext(safe_name)
                    target_path = os.path.join(task_dir, f"{name_base}_{counter}{name_ext}")
                    counter += 1

                with zf.open(entry_name) as source:
                    data = source.read()
                    with open(target_path, "wb") as f:
                        f.write(data)

                extracted_images.append((os.path.basename(target_path), target_path))

    except zipfile.BadZipFile:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise HTTPException(400, detail="Invalid CBZ file (not a valid ZIP archive)")
    except HTTPException:
        raise
    except Exception as e:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise HTTPException(400, detail=f"Failed to process CBZ file: {str(e)}")

    image_paths = [p for _, p in extracted_images]
    filenames_list = [f for f, _ in extracted_images]

    original_cbz_name = file.filename or "chapter.cbz"

    task = {
        "task_id": task_id,
        "status": "pending",
        "config": config,
        "filenames": filenames_list,
        "image_count": len(extracted_images),
        "translated_count": 0,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "error": None,
        "original_cbz_name": original_cbz_name,
        "failed_pages": [],
    }

    with _tasks_lock:
        tasks = _load_tasks()
        tasks[task_id] = task
        _save_tasks(tasks)

    future = _cbz_executor.submit(_process_cbz_task, task_id, image_paths, config, filenames_list)
    with _cbz_futures_lock:
        _cbz_futures[task_id] = future

    add_log(f"CBZ upload task {task_id[:8]}: extracted {len(extracted_images)} images from {original_cbz_name}", "INFO")

    return JSONResponse({
        "task_id": task_id,
        "status": "pending",
        "image_count": len(extracted_images),
        "original_filename": original_cbz_name,
    })


@router.get("/tasks")
async def cbz_list_tasks():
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
            "failed_count": len(t.get("failed_pages", [])),
        })
    return JSONResponse(result)


@router.get("/{task_id}")
async def cbz_task_status(task_id: str):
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
        "failed_pages": t.get("failed_pages", []),
    })


@router.get("/{task_id}/events")
async def cbz_task_events(task_id: str, request: Request):
    """SSE 端点：实时推送任务进度事件，替代轮询。

    事件类型：
    - status: {status: "running"/"completed"/"failed"}
    - progress: {current: N, total: N, completed: N}
    - log: {message: "..."}
    - cancelled: {message: "..."}
    - done: {} (流结束信号)
    """
    with _tasks_lock:
        tasks = _load_tasks()
    if task_id not in tasks:
        raise HTTPException(404, detail="Task not found")

    t = tasks[task_id]

    async def format_sse(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    # 如果任务已经结束，直接返回最终状态
    if t["status"] in ("completed", "failed"):
        async def single_event():
            yield await format_sse("status", {"status": t["status"], "error": t.get("error")})
            yield await format_sse("done", {})
        return StreamingResponse(single_event(), media_type="text/event-stream")

    # 订阅实时事件
    queue = _subscribe(task_id)

    async def event_generator():
        try:
            yield await format_sse("status", {
                "status": t["status"],
                "translated_count": t["translated_count"],
                "image_count": t["image_count"],
            })
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    # event 是 dict {event, data}，data 已是 JSON 字符串
                    yield f"event: {event['event']}\ndata: {event['data']}\n\n"
                    if event.get("event") == "done":
                        break
                except asyncio.TimeoutError:
                    yield "event: ping\ndata: {}\n\n"
        finally:
            _unsubscribe(task_id, queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.get("/{task_id}/download")
async def cbz_download(
    task_id: str,
    background_tasks: BackgroundTasks,
    auto_cleanup: bool = Query(False, description="下载完成后自动删除服务端文件"),
):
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

    original_name = t.get("original_cbz_name")
    if original_name:
        base = os.path.splitext(original_name)[0]
        download_name = f"{base}_translated.cbz"
    else:
        filenames = t.get("filenames", [])
        chapter_hint = os.path.splitext(filenames[0])[0] if filenames else "translated"
        download_name = f"{chapter_hint}_translated.cbz"

    if auto_cleanup:
        background_tasks.add_task(_cleanup_task_files, task_id)

    return FileResponse(
        cbz_path,
        media_type="application/zip",
        filename=download_name,
    )


@router.delete("/{task_id}")
async def cbz_delete(task_id: str):
    """S2 修复：真正取消正在运行的任务"""
    with _cbz_futures_lock:
        future = _cbz_futures.pop(task_id, None)
    if future is not None and not future.done():
        cancelled = future.cancel()
        if cancelled:
            add_log(f"CBZ task {task_id[:8]}: 已取消排队中的任务")
        else:
            _mark_task_cancelled(task_id)
            add_log(f"CBZ task {task_id[:8]}: 已发送取消信号给运行中的任务", "WARN")

    _mark_task_cancelled(task_id)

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

    add_log(f"CBZ task {task_id[:8]}: 已删除")
    return JSONResponse({"success": True})
