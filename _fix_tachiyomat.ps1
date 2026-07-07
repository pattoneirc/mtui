# 修复 TachiyomiAT 三个问题
# 用法: powershell -NoProfile -ExecutionPolicy Bypass -File _fix_tachiyomat.ps1
# 备份原文件到 *.bak

$ErrorActionPreference = 'Stop'
$base = 'D:\reasonix\TachiyomiAT-main\app\src\main\java\eu\kanade\translation'

function Backup-File($path) {
    if (-not (Test-Path "$path.bak")) {
        Copy-Item $path "$path.bak"
        Write-Host "  backup -> $path.bak"
    }
}

function Replace-InFile($path, $old, $new) {
    $content = [System.IO.File]::ReadAllText($path, [System.Text.Encoding]::UTF8)
    if ($content -notlike "*$old*") {
        Write-Host "  SKIP (old text not found): $path"
        return $false
    }
    $count = ([regex]::Escape($old) | Out-Null; 0)  # noop
    # 简单替换（只期望出现一次，用 IndexOf 确认）
    $idx = $content.IndexOf($old)
    if ($idx -lt 0) { Write-Host "  SKIP (IndexOf failed): $path"; return $false }
    $newContent = $content.Substring(0, $idx) + $new + $content.Substring($idx + $old.Length)
    [System.IO.File]::WriteAllText($path, $newContent, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "  OK: $path"
    return $true
}

# ============================================================
# 修复 #1: pollAndSyncTask 协程泄漏
# 文件: CbzTranslationUploader.kt
# ============================================================
Write-Host "[1/3] Fixing pollAndSyncTask in CbzTranslationUploader.kt"
$f = "$base\CbzTranslationUploader.kt"
Backup-File $f

# 1a. 替换 pollAndSyncTask 方法体
$old1 = @'
    /**
     * Background polling: check a single task every 30 seconds.
     * When the task completes or fails, sync it. Returns when done.
     */
    suspend fun pollAndSyncTask(translator: MangaTranslatorUITranslator, taskId: String) {
        while (true) {
            delay(30_000L)
            // Check if task still exists (might already be processed by syncCompletedTasks)
            val tasks = getPendingTasks()
            if (tasks.none { it.taskId == taskId }) return

            try {
                val status = translator.checkCbzTask(taskId) ?: continue
                when (status.optString("status")) {
                    "completed", "failed" -> {
                        syncCompletedTasks(translator)
                        return
                    }
                }
            } catch (e: Exception) {
                logcat(LogPriority.WARN) { "CbzUploader: Poll error for $taskId: ${e.message}" }
            }
        }
    }
'@

$new1 = @'
    /**
     * Background polling: check a single task every 30 seconds.
     * When the task completes or fails, sync it. Returns when done.
     *
     * 安全保障：
     *  - 最大轮询时长 [MAX_POLL_DURATION_MS]（默认 2 小时）后自动退出，防止服务端任务卡死时协程无限泄漏。
     *  - 最大轮询次数 [MAX_POLL_ATTEMPTS]（默认 240 次 ≈ 2 小时）后自动退出。
     *  - delay 是可取消的，调用方取消协程时会立即退出。
     *  - 任务被其他路径（如 syncCompletedTasks）清理后立即退出。
     */
    suspend fun pollAndSyncTask(translator: MangaTranslatorUITranslator, taskId: String) {
        val startTime = System.currentTimeMillis()
        var attempts = 0
        while (true) {
            // 超时保护：防止服务端任务永久卡在 running 状态导致协程泄漏
            if (System.currentTimeMillis() - startTime >= MAX_POLL_DURATION_MS) {
                logcat(LogPriority.WARN) {
                    "CbzUploader: Poll for $taskId exceeded max duration ${MAX_POLL_DURATION_MS}ms, giving up"
                }
                return
            }
            if (attempts >= MAX_POLL_ATTEMPTS) {
                logcat(LogPriority.WARN) {
                    "CbzUploader: Poll for $taskId exceeded max attempts $MAX_POLL_ATTEMPTS, giving up"
                }
                return
            }
            attempts++

            delay(POLL_INTERVAL_MS)
            // Check if task still exists (might already be processed by syncCompletedTasks)
            val tasks = getPendingTasks()
            if (tasks.none { it.taskId == taskId }) return

            try {
                val status = translator.checkCbzTask(taskId) ?: continue
                when (status.optString("status")) {
                    "completed", "failed" -> {
                        syncCompletedTasks(translator)
                        return
                    }
                }
            } catch (e: Exception) {
                logcat(LogPriority.WARN) { "CbzUploader: Poll error for $taskId: ${e.message}" }
            }
        }
    }
'@

Replace-InFile $f $old1 $new1 | Out-Null

# 1b. 在 companion object 或类末尾加常量。先看类末尾结构 - 在最后一个 } 前加 companion