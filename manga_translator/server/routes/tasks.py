"""
Background task management for offline translation.

Endpoints:
  POST /tasks/submit      — Upload images + config, start background translation
  GET  /tasks             — List all tasks
  GET  /tasks/{id}        — Task status & progress
  GET  /tasks/{id}/result — Download translation JSON
  DELETE /tasks/{id}      — Delete task
"""
import asyncio
import json
import os
import secrets
import threading
import traceback
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from manga_translator.server.core.config_manager import parse_config
from manga_translator.server.core.logging_manager import add_log

router = APIRouter(prefix="/tasks", tags=["tasks"])

TASKS_DIR = os.path.join("result", "tasks")
os.makedirs(TASKS_DIR, exist_ok=True)

_tasks_lock = threading.Lock()
_processing_lock = threading.Lock()


def _tasks_file() -> str:
    return os.path.join(TASKS_DIR, "tasks.json")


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
    d = os.path.join(TASKS_DIR, task_id)
    os.makedirs(d, exist_ok=True)
    return d


def _result_path(task_id: str) -> str:
    return os.path.join(_task_dir(task_id), "result.json")


def _process_task(task_id: str, image_paths: list, config_json: str, filenames: list):
    """Background task: translate all images and save results."""
    import asyncio

    from PIL import Image

    from manga_translator.server.core.task_manager import get_global_translator
    from manga_translator.server.request_extraction import prepare_translator_params

    with _processing_lock:
        with _tasks_lock:
            tasks = _load_tasks()
            if task_id not in tasks:
                return
            tasks[task_id]["status"] = "running"
            _save_tasks(tasks)

    try:
        conf = parse_config(config_json)
        prepare_translator_params(conf, "save_json")

        translator = get_global_translator()

        results = []
        total = len(image_paths)
        for i, img_path in enumerate(image_paths):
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
                    results.append({
                        "filename": name,
                        "success": True,
                        "text_regions": _extract_regions(ctx),
                    })
                else:
                    name = filenames[i] if i < len(filenames) else f"page_{i+1:03d}"
                    results.append({"filename": name, "success": False})

            except Exception as e:
                name = filenames[i] if i < len(filenames) else f"page_{i+1:03d}"
                results.append({"filename": name, "success": False, "error": str(e)})

        # Save results
        result_data = {
            "task_id": task_id,
            "total_pages": total,
            "translated_pages": len([r for r in results if r["success"]]),
            "pages": results,
            "completed_at": datetime.now(timezone.utc).isoformat(),
        }
        with open(_result_path(task_id), "w", encoding="utf-8") as f:
            json.dump(result_data, f, ensure_ascii=False, indent=2)

        with _tasks_lock:
            tasks = _load_tasks()
            if task_id in tasks:
                tasks[task_id]["status"] = "completed"
                tasks[task_id]["translated_count"] = total
                _save_tasks(tasks)

        add_log(f"Background task {task_id[:8]}: completed ({total} pages)", "INFO")

    except Exception as e:
        add_log(f"Background task {task_id[:8]}: failed — {e}", "ERROR")
        traceback.print_exc()
        with _tasks_lock:
            tasks = _load_tasks()
            if task_id in tasks:
                tasks[task_id]["status"] = "failed"
                tasks[task_id]["error"] = str(e)
                _save_tasks(tasks)
    finally:
        # Clean up uploaded image files
        for img_path in image_paths:
            try:
                if os.path.exists(img_path):
                    os.unlink(img_path)
            except Exception:
                pass


def _extract_regions(ctx) -> list:
    """Extract text region data from translation context."""
    regions = []
    if hasattr(ctx, "text_regions") and ctx.text_regions:
        for region in ctx.text_regions:
            r = {
                "text": region.text if hasattr(region, "text") else "",
                "translation": region.translation if hasattr(region, "translation") else "",
            }
            for attr in ("x", "y", "width", "height", "angle", "font_size"):
                if hasattr(region, attr):
                    val = getattr(region, attr)
                    if hasattr(val, "item"):  # numpy scalar
                        val = val.item()
                    r[attr] = float(val) if val is not None else 0.0
            # Include detected foreground and background colors
            for color_attr in ("fg_colors", "bg_colors"):
                if hasattr(region, color_attr):
                    val = getattr(region, color_attr)
                    if val is not None:
                        # Convert numpy array to list for JSON serialization
                        if hasattr(val, "tolist"):
                            val = val.tolist()
                        if isinstance(val, (list, tuple)):
                            r[color_attr] = [int(v) for v in val]
            regions.append(r)
    return regions


# ============================================================================
# Endpoints
# ============================================================================

@router.post("/submit")
async def submit_task(
    req: Request,
    images: list[UploadFile] = File(...),
    config: str = Form("{}"),
    filenames: str = Form("[]"),
):
    """
    Submit images for background translation.
    Returns a task_id that can be used to poll status and fetch results.
    """
    try:
        filenames_list = json.loads(filenames) if filenames else []
    except json.JSONDecodeError:
        filenames_list = []

    if not images:
        raise HTTPException(400, detail="No images provided")

    task_id = secrets.token_hex(16)

    # Save uploaded images to temp directory
    task_dir = _task_dir(task_id)
    image_paths = []
    for i, img in enumerate(images):
        ext = os.path.splitext(img.filename or ".png")[1] or ".png"
        if ext.lower() not in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"):
            ext = ".png"
        name = filenames_list[i] if i < len(filenames_list) else f"page_{i+1:03d}{ext}"
        path = os.path.join(task_dir, f"upload_{i:04d}{ext}")
        content = await img.read()
        with open(path, "wb") as f:
            f.write(content)
        image_paths.append(path)
        if i < len(filenames_list):
            pass  # use the provided filename
        else:
            filenames_list.append(name)

    # Create task entry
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

    # Start background processing
    thread = threading.Thread(
        target=_process_task,
        args=(task_id, image_paths, config, filenames_list),
        daemon=True,
    )
    thread.start()

    add_log(f"Background task {task_id[:8]}: {len(images)} images queued", "INFO")

    return JSONResponse({
        "task_id": task_id,
        "status": "pending",
        "image_count": len(images),
    })


@router.get("")
async def list_tasks():
    """List all tasks with their status."""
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
async def task_status(task_id: str):
    """Get task status and progress."""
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


@router.get("/{task_id}/result")
async def task_result(task_id: str):
    """Download translation result JSON."""
    with _tasks_lock:
        tasks = _load_tasks()

    if task_id not in tasks:
        raise HTTPException(404, detail="Task not found")

    t = tasks[task_id]
    if t["status"] != "completed":
        raise HTTPException(400, detail=f"Task not completed (status: {t['status']})")

    result_path = _result_path(task_id)
    if not os.path.exists(result_path):
        raise HTTPException(404, detail="Result file not found")

    return FileResponse(
        result_path,
        media_type="application/json",
        filename=f"translation_{task_id[:8]}.json",
    )


@router.delete("/{task_id}")
async def delete_task(task_id: str):
    """Delete a task and its files."""
    import shutil

    with _tasks_lock:
        tasks = _load_tasks()
        if task_id not in tasks:
            raise HTTPException(404, detail="Task not found")
        del tasks[task_id]
        _save_tasks(tasks)

    # Clean up task directory
    task_dir = _task_dir(task_id)
    try:
        shutil.rmtree(task_dir, ignore_errors=True)
    except Exception:
        pass

    return JSONResponse({"success": True})
