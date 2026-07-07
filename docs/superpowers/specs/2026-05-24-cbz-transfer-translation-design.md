# CBZ Transfer Translation — Design Spec

**Date**: 2026-05-24
**Status**: approved
**Goal**: Allow TachiyomiAT to send manga chapters to MTUI server on PC for translation via the proven QT pipeline, then download the translated CBZ back to the phone.

## Motivation

The current real-time API translation pipeline (`/translate/with-form/json`) has a bug where text blocks from previous pages reappear on later pages. The QT desktop interface does not have this issue. Rather than debugging the API pipeline's state management, this feature bypasses it entirely by sending the whole chapter (CBZ) to the server, translating it with the QT pipeline, and returning a fully rendered CBZ.

## Architecture

```
TachiyomiAT (phone)                  MTUI Server (PC)
     │                                     │
     ├─ POST /cbz/upload (images+config) ─►│
     │  ◄── task_id                        │
     │                                     │  Extract images
     │                                     │  For each page:
     │                                     │    translator.translate(workflow="normal")
     │                                     │    → PIL Image with text embedded
     │                                     │  Pack into CBZ
     │                                     │
     ├─ GET /cbz/{task_id} ──────────────►│
     │  ◄── status, progress               │
     │                                     │
     ├─ GET /cbz/{task_id}/download ──────►│
     │  ◄── translated.cbz                 │
     │                                     │
     │  Replace local chapter file         │
```

## Server Endpoints

### POST `/cbz/upload`

Accepts multipart form: `images` (list of UploadFile), `config` (JSON string), `filenames` (JSON array).

- Saves images to temp task directory
- Creates task in persistent task store (`result/cbz_tasks/`)
- Starts background thread for translation
- Returns `{ "task_id": "...", "status": "pending", "image_count": N }`

### GET `/cbz/{task_id}`

Returns task status and progress:
```json
{
  "task_id": "...",
  "status": "pending|running|completed|failed",
  "image_count": 20,
  "translated_count": 5,
  "created_at": "...",
  "error": null
}
```

### GET `/cbz/{task_id}/download`

Returns the translated CBZ as a streaming file download.

### GET `/cbz/tasks`

Lists all CBZ tasks, newest first.

## Server Translation Pipeline

Each page is translated with `workflow="normal"` (rendered image output, same as QT interface):

1. Load PIL image from temp file
2. Call `translator.translate(pil_image, config)` — this returns a Context with the rendered result image
3. `ctx.result` is the final PIL Image with translated text rendered directly onto it
4. Save rendered image for CBZ packing

### State Isolation

Between pages, `cleanup_after_request()` is called to clear the global translator's internal caches. The background CBZ pipeline does NOT go through `get_ctx()` / `to_translation()` (the JSON extraction path that has the bug). It uses `translator.translate()` directly and takes `ctx.result` (the rendered image), bypassing the text-region extraction layer.

### CBZ Packing

After all pages are translated:
- Collect all rendered images
- Write them into a ZIP file (CBZ format) using Python's `zipfile`
- Preserve original filenames
- File stored at `result/cbz_tasks/{task_id}/output.cbz`

## Client Changes (TachiyomiAT)

### New: `CbzTranslationUploader.kt`

Handles the upload → poll → download lifecycle:
- `uploadChapter(streams, config)` → taskId
- `pollTask(taskId, interval=30s)` → flows status updates
- `downloadResult(taskId)` → ByteArray (CBZ)

### Modified: `MangaTranslatorUITranslator.kt`

Add three HTTP methods:
- `uploadCbz(streams, config)` — multipart POST `/cbz/upload`
- `checkCbzTask(taskId)` — GET `/cbz/{task_id}`
- `downloadCbz(taskId)` — GET `/cbz/{task_id}/download`

### Modified: `ChapterTranslator.kt`

New public methods:
- `sendChapterToPc(manga, chapter)` — orchestrates upload + starts background polling
- `syncCbzTasks()` — checks all pending CBZ tasks on app open

### Modified: `TranslationPreferences.kt`

Add persisted keys:
- `pc_translate_enabled` — whether to show the PC translation option
- `pc_active_task_ids` — set of pending task IDs for resume after app restart
- `cbz_translation_count` — total CBZ translations done

### UI: Chapter menu entry

Add "发送到 PC 翻译" menu item in chapter list. Triggers `sendChapterToPc()`.

### Error Handling

- Upload failure → toast, retry button
- Network loss during poll → exponential backoff, resume on reconnect
- PC server unreachable → toast with server URL setting link
- Translation fails on some pages → partial CBZ with warning

## Files Changed

### Server (D:\mtui)
- **New**: `manga_translator/server/routes/cbz.py` — CBZ endpoints + background processor
- **Modify**: `manga_translator/server/main.py` — register cbz router

### Client (TachiyomiAT)
- **New**: `app/.../translator/CbzTranslationUploader.kt`
- **Modify**: `MangaTranslatorUITranslator.kt` — add upload/poll/download methods
- **Modify**: `ChapterTranslator.kt` — add `sendChapterToPc()`, `syncCbzTasks()`
- **Modify**: `TranslationPreferences.kt` — new preference keys
- **Modify**: Chapter context menu XML and handler (wherever `queueChapter` menu item is defined)
