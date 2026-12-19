# -*- coding: utf-8 -*-
"""
i18n (fix #20): embedded fa/en strings, tr("key", **args) everywhere.
RTL is applied by the UI when the active language is Persian.
Extra overrides can be placed in <app_dir>/locales/<lang>.json.
"""

from __future__ import annotations

import json
import os

from . import config

LANGS = {"fa": "فارسی", "en": "English"}
_RTL = {"fa"}

# The entry point selects the saved language explicitly.  Importing this
# module must not initialize Persian or otherwise change global UI state.
_lang = "en"
_strings = {}


_EN = {
    "app_title": "HF Downloader",
    "tab_download": "Download",
    "tab_queue": "Queue",
    "tab_search": "Search",
    "tab_log": "Log",
    "settings": "Settings",
    "language": "Language",
    "fetch": "Fetch",
    "fetching": "Fetching...",
    "clear": "Clear",
    "add_to_queue": "Add to queue",
    "link_hint": "One link or repo id per line:\nhttps://huggingface.co/owner/repo\nowner/repo:Q4_K_M  (auto-select that quant)",
    "repo": "Repository",
    "files": "Files",
    "size": "Size",
    "progress": "Progress",
    "speed": "Speed",
    "eta": "ETA",
    "status": "Status",
    "license": "License",
    "downloads": "Downloads",
    "gated": "Gated",
    "private": "Private",
    "open_browser": "Open in browser",
    "vram": "VRAM",
    "ram": "RAM (free)",
    "ctx": "Context",
    "edit_hw": "Hardware settings...",
    "col_name": "Name",
    "col_fit": "Hardware fit (VRAM+RAM)",
    "select_all": "Select all",
    "select_none": "Select none",
    "auto_mmproj": "Auto-select the best mmproj",
    "mmproj_preference": "Preferred mmproj variant",
    "badge_best": "best quality runnable",
    "badge_balanced": "most balanced",
    "legend": "Green: fits in memory — Yellow: runs with offloading — Red: only with SSD-as-RAM (mmap), very slow",
    "fit_green": "Fits in memory (fast)",
    "fit_yellow": "Runs with offloading (medium)",
    "fit_red": "Does not fit VRAM+RAM — only special programs that use the SSD as memory (mmap) can run it, and it will be very slow",
    "raw_tree": "Repo files",
    "quant_picker": "Quant picker (recommended)",
    "repo_label": "Repo:",
    "scope_label": "Version:",
    "scope_root": "Root (default)",
    "col_quant": "Quantization",
    "n_files": "{n} files",
    "no_quant_scope": "No quantized file in this version — pick files from the tree.",
    "selected_summary": "{n} files • {size} • free: {free}",
    "no_files_selected": "Select at least one file first.",
    "dup_title": "Duplicate model",
    "dup_text": "'{repo}' is already in the queue. Add anyway?",
    "fetch_error": "Fetch failed",
    "invalid_lines": "Ignored lines",
    "start": "Start",
    "pause": "Pause",
    "retry": "Retry",
    "move_up": "Move up",
    "move_down": "Move down",
    "remove": "Remove",
    "remove_incomplete": "Remove + delete incomplete files",
    "open_folder": "Open folder",
    "check_updates": "Check for updates",
    "start_all": "Start all",
    "pause_all": "Pause all",
    "clear_completed": "Clear completed",
    "queue_empty": "Queue is empty — add models from the Download tab.",
    "state_Waiting": "Waiting",
    "state_Running": "Downloading",
    "state_Pausing": "Pausing...",
    "state_Paused": "Paused",
    "state_Failed": "Failed",
    "state_Completed": "Completed",
    "state_SpaceError": "Not enough disk space",
    "state_Conflict": "Needs your decision",
    "note_outside_schedule": "outside download window",
    "search_placeholder": "Search models (e.g. qwen3 gguf)...",
    "search_btn": "Search",
    "search_gguf": "GGUF only",
    "col_downloads": "Downloads",
    "col_likes": "Likes",
    "open_in_download": "Open in Download tab",
    "open_web": "Open web page",
    "search_first": "Type something to search.",
    "settings_general": "General",
    "settings_network": "Network",
    "settings_hw": "Hardware",
    "settings_behavior": "Behavior",
    "token": "Hugging Face token",
    "token_desc": "Stored once in the OS credential manager (keyring). It speeds downloads up and is required for gated repos.",
    "token_plain_warn": "keyring unavailable — token will be stored in a 0600 file in the settings folder.",
    "token_save": "Save token",
    "token_test": "Test",
    "token_ok": "Token OK — logged in as {name}",
    "token_fail": "Token test failed: {err}",
    "token_cleared": "Token cleared.",
    "endpoint": "Endpoint (mirror)",
    "mirror_warning": "A third-party mirror sees your token when resolving files.",
    "proxy": "Proxy (http://... or empty)",
    "test_connection": "Test connection",
    "conn_ok": "Connection OK.",
    "conn_fail": "Connection failed: {err}",
    "max_connections": "Max total connections",
    "max_connections_per_file": "Max connections per file (legacy)",
    "max_connections_per_task": "Max total connections per task",
    "auto_connections": "Tune total task connections automatically",
    "auto_connections_limited": "Automatic tuning is disabled while a speed limit is active.",
    "parallel_files": "Files in parallel",
    "chunks_per_file": "Connections per file",
    "chunk_size": "Chunk size (MB)",
    "speed_limit": "Speed limit (MB/s, 0 = off)",
    "output_dir": "Output folder",
    "browse": "Browse...",
    "folder_template": "Folder layout",
    "template_hint": "{owner}/{repo}, {repo} or {owner}/{repo}@{revision}",
    "include_patterns": "Include patterns (glob/regex, comma separated)",
    "exclude_patterns": "Exclude patterns (glob/regex, comma separated)",
    "auto_start_queue": "Auto-start queue when the app opens",
    "existing_policy": "When a different file already exists",
    "pol_ask": "Ask me",
    "pol_overwrite": "Overwrite",
    "pol_rename_old": "Keep both (rename old to .old)",
    "pol_skip": "Skip the file",
    "reserve_mb": "Keep free on disk (MB)",
    "context_length": "Context length (tokens)",
    "kv_per_b": "KV cache per 1B params @4k (GB)",
    "ram_reserve": "Reserve for OS (RAM, GB)",
    "vram_reserve": "Reserve for system (VRAM, GB)",
    "manual_vram": "VRAM override (GB, 0 = auto)",
    "manual_ram": "RAM override (GB, 0 = auto)",
    "auto_detect": "Auto-detect again",
    "verify_sha": "Verify SHA256 in background",
    "verify_sha_max": "Skip SHA256 above (MB, 0 = verify all)",
    "sha256": "SHA256",
    "verify_not_requested": "—",
    "verify_pending": "pending",
    "verify_verifying": "verifying {pct:.0f}%",
    "verify_verified": "OK",
    "verify_failed": "failed",
    "verify_disabled": "off",
    "verify_unavailable": "no hash",
    "verify_skipped_large": "skipped (large file)",
    "save_link_file": "Save a source link file next to each model (huggingface-link.txt)",
    "rebuild_link": "Rebuild link file",
    "notify": "Notify when the queue finishes",
    "minimize_tray": "Minimize to tray",
    "auto_shutdown": "Shut down the PC after the queue finishes",
    "shutdown_warn": "Windows will run 'shutdown /s /t 60'; cancel with 'shutdown /a' within one minute.",
    "schedule_enabled": "Download only during this window",
    "schedule_from": "From (HH:MM)",
    "schedule_to": "To (HH:MM)",
    "save": "Save",
    "cancel": "Cancel",
    "conflict_title": "File already exists",
    "conflict_text": "'{name}' exists on disk ({local}) but the repo has {remote}. What should be done?",
    "keep_both": "Keep both (rename old to .old)",
    "overwrite": "Overwrite and redownload",
    "skip_file": "Skip this file",
    "apply_all": "Apply to all files of this model",
    "update_result": "Update check: {changed} changed, {added} new, {removed} deleted",
    "no_changes": "Up to date — nothing changed.",
    "confirm_exit": "Downloads are in progress. Really exit?",
    "exit_title": "Exit",
    "tray_show": "Show window",
    "tray_pause_all": "Pause all",
    "tray_start_all": "Start all",
    "tray_exit": "Exit",
    "queue_done": "Queue finished!",
    "added_to_queue": "Added to queue: {repo}",
    "hardware_note_manual": "(manual override)",
    "yes": "Yes",
    "no": "No",
    "ok": "OK",
    "stop_shutdown": "Cancel",
    "log_hint": "Download activity and warnings",
    "log_filter": "Filter (text or level)",
    "log_copy": "Copy visible log",
    "log_clear": "Clear log",
    "log_save": "Save log...",
    "log_save_failed": "Could not save log: {err}",
    "fit_warning_low_ram": "(current free RAM is low; offloading may require freeing RAM or using disk)",
    "fit_warning_moe": "MoE yellow result: use llama.cpp --n-cpu-moe N or -ot to offload expert layers to CPU RAM; this is slower and needs enough RAM.",
}


_FA = {
    "app_title": "دانلودر هاگینگ فیس",
    "tab_download": "دانلود",
    "tab_queue": "صف",
    "tab_search": "جستجو",
    "tab_log": "لاگ",
    "settings": "تنظیمات",
    "language": "زبان",
    "fetch": "واکشی",
    "fetching": "در حال واکشی...",
    "clear": "پاک کردن",
    "add_to_queue": "افزودن به صف",
    "link_hint": "هر خط یک لینک یا شناسه مخزن:\nhttps://huggingface.co/owner/repo\nowner/repo:Q4_K_M  (تیک خودکار همان کوانت)",
    "repo": "مخزن",
    "files": "فایل",
    "size": "حجم",
    "progress": "پیشرفت",
    "speed": "سرعت",
    "eta": "زمان باقی‌مانده",
    "status": "وضعیت",
    "license": "لایسنس",
    "downloads": "دانلود",
    "gated": "گیت‌شده",
    "private": "خصوصی",
    "open_browser": "باز کردن در مرورگر",
    "vram": "VRAM",
    "ram": "RAM (آزاد)",
    "ctx": "طول context",
    "edit_hw": "تنظیمات سخت‌افزار...",
    "col_name": "نام فایل",
    "col_fit": "جایگیری در سخت‌افزار (VRAM+RAM)",
    "select_all": "انتخاب همه",
    "select_none": "لغو انتخاب",
    "auto_mmproj": "تیک خودکار بهترین mmproj",
    "mmproj_preference": "نسخه‌ی ترجیحی mmproj",
    "badge_best": "بهترین کیفیت قابل اجرا",
    "badge_balanced": "متعادل‌ترین",
    "legend": "سبز: کامل در حافظه جا می‌شود — زرد: با offloading اجرا می‌شود — قرمز: فقط با برنامه‌های خاصی که SSD را به‌جای RAM استفاده می‌کنند (mmap) و بسیار کند است",
    "fit_green": "کامل در حافظه جا می‌شود (سریع)",
    "fit_yellow": "با offloading بین GPU و RAM اجرا می‌شود (متوسط)",
    "fit_red": "در VRAM+RAM جا نمی‌شود",
    "fit_warning_low_ram": "(RAM آزاد فعلی کم است؛ offloading ممکن است به آزادسازی RAM یا دیسک نیاز داشته باشد)",
    "raw_tree": "فایل‌های ریپو",
    "quant_picker": "انتخابگر کوانتایز (پیشنهادی)",
    "repo_label": "ریپو:",
    "scope_label": "نسخه:",
    "scope_root": "ریشه (پیش‌فرض)",
    "col_quant": "کوانتایز",
    "n_files": "{n} فایل",
    "no_quant_scope": "در این نسخه فایل کوانتایز‌شده نیست — فایل‌ها را از درخت انتخاب کنید.",
    "selected_summary": "{n} فایل • {size} • آزاد: {free}",
    "no_files_selected": "اول حداقل یک فایل انتخاب کنید.",
    "dup_title": "مدل تکراری",
    "dup_text": "«{repo}» قبلاً در صف هست. باز هم اضافه شود؟",
    "fetch_error": "واکشی ناموفق بود",
    "invalid_lines": "خط‌های نادیده گرفته‌شده",
    "start": "شروع",
    "pause": "توقف",
    "retry": "تلاش دوباره",
    "move_up": "انتقال به بالا",
    "move_down": "انتقال به پایین",
    "remove": "حذف",
    "remove_incomplete": "حذف + پاک کردن فایل‌های ناقص",
    "open_folder": "باز کردن پوشه",
    "check_updates": "بررسی به‌روزرسانی",
    "start_all": "شروع همه",
    "pause_all": "توقف همه",
    "clear_completed": "پاک کردن تمام‌شده‌ها",
    "queue_empty": "صف خالی است — از تب دانلود مدل اضافه کنید.",
    "state_Waiting": "در انتظار",
    "state_Running": "در حال دانلود",
    "state_Pausing": "در حال توقف...",
    "state_Paused": "متوقف شد",
    "state_Failed": "ناموفق",
    "state_Completed": "تمام شد",
    "state_SpaceError": "جای دیسک کافی نیست",
    "state_Conflict": "نیاز به تصمیم شما",
    "note_outside_schedule": "بیرون از بازه‌ی زمانی دانلود",
    "search_placeholder": "جستجوی مدل (مثلاً qwen3 gguf)...",
    "search_btn": "جستجو",
    "search_gguf": "فقط GGUF",
    "col_downloads": "دانلود",
    "col_likes": "لایک",
    "open_in_download": "باز کردن در تب دانلود",
    "open_web": "باز کردن صفحه‌ی وب",
    "search_first": "چیزی برای جستجو بنویسید.",
    "settings_general": "عمومی",
    "settings_network": "شبکه",
    "settings_hw": "سخت‌افزار",
    "settings_behavior": "رفتار",
    "token": "توکن هاگینگ فیس",
    "token_desc": "یک بار ذخیره می‌شود (Credential Manager ویندوز). سرعت دانلود را بالا می‌برد و برای مخازن gated لازم است.",
    "token_plain_warn": "keyring در دسترس نیست — توکن در فایلی با دسترسی محدود در پوشه‌ی تنظیمات ذخیره می‌شود.",
    "token_save": "ذخیره توکن",
    "token_test": "آزمایش",
    "token_ok": "توکن معتبر است — ورود با نام {name}",
    "token_fail": "آزمایش توکن ناموفق: {err}",
    "token_cleared": "توکن پاک شد.",
    "endpoint": "نقطه‌ی اتصال (آینه)",
    "mirror_warning": "آینه‌ی شخص ثالث موقع واکشی، توکن شما را می‌بیند.",
    "proxy": "پروکسی (http://... یا خالی)",
    "test_connection": "آزمایش اتصال",
    "conn_ok": "اتصال برقرار است.",
    "conn_fail": "اتصال ناموفق: {err}",
    "max_connections": "سقف کل اتصال‌ها",
    "max_connections_per_file": "حداکثر اتصال برای هر فایل (قدیمی)",
    "max_connections_per_task": "حداکثر کل اتصال‌ها برای هر تسک",
    "auto_connections": "تنظیم خودکار کل اتصال‌های هر تسک",
    "auto_connections_limited": "تنظیم خودکار هنگام فعال بودن محدودیت سرعت غیرفعال است.",
    "parallel_files": "تعداد فایل هم‌زمان",
    "chunks_per_file": "اتصال برای هر فایل",
    "chunk_size": "اندازه‌ی قطعه (مگابایت)",
    "speed_limit": "محدودیت سرعت (MB/s، ۰ = بی‌نهایت)",
    "output_dir": "پوشه‌ی خروجی",
    "browse": "انتخاب...",
    "folder_template": "ساختار پوشه",
    "template_hint": "{owner}/{repo} یا {repo} یا {owner}/{repo}@{revision}",
    "include_patterns": "الگوهای شامل (glob/regex با ویرگول)",
    "exclude_patterns": "الگوهای حذف (glob/regex با ویرگول)",
    "auto_start_queue": "شروع خودکار صف هنگام باز شدن برنامه",
    "existing_policy": "وقتی فایل متفاوتی از قبل موجود است",
    "pol_ask": "بپرس",
    "pol_overwrite": "بازنویسی",
    "pol_rename_old": "هر دو نگه داشته شود (قبلی به .old تغییر نام یابد)",
    "pol_skip": "رد کردن فایل",
    "reserve_mb": "فضای آزاد باقی بماند (مگابایت)",
    "context_length": "طول context (توکن)",
    "kv_per_b": "حجم KV cache به‌ازای هر ۱ میلیارد پارامتر در ۴k (گیگابایت)",
    "ram_reserve": "ذخیره برای سیستم‌عامل (RAM، گیگابایت)",
    "vram_reserve": "ذخیره برای سیستم (VRAM، گیگابایت)",
    "manual_vram": "تعیین دستی VRAM (گیگابایت، ۰ = خودکار)",
    "manual_ram": "تعیین دستی RAM (گیگابایت، ۰ = خودکار)",
    "auto_detect": "تشخیص دوباره",
    "verify_sha": "بررسی SHA256 در پس‌زمینه",
    "verify_sha_max": "رد بررسی SHA256 برای فایل‌های بزرگ‌تر از (مگابایت، ۰ = همه)",
    "sha256": "SHA256",
    "verify_not_requested": "—",
    "verify_pending": "در انتظار",
    "verify_verifying": "بررسی {pct:.0f}%",
    "verify_verified": "صحیح",
    "verify_failed": "ناموفق",
    "verify_disabled": "خاموش",
    "verify_unavailable": "هش موجود نیست",
    "verify_skipped_large": "رد شده (فایل بزرگ)",
    "save_link_file": "کنار هر مدل یک فایل لینک منبع ذخیره شود (huggingface-link.txt)",
    "rebuild_link": "بازسازی فایل لینک",
    "notify": "پایان صف خبر بده",
    "minimize_tray": "کوچک شدن به سینی سیستم",
    "auto_shutdown": "خاموش کردن رایانه بعد از اتمام صف",
    "shutdown_warn": "ویندوز دستور shutdown /s /t 60 را اجرا می‌کند؛ تا یک دقیقه با shutdown /a لغو کنید.",
    "schedule_enabled": "دانلود فقط در این بازه‌ی زمانی",
    "schedule_from": "از (ساعت:دقیقه)",
    "schedule_to": "تا (ساعت:دقیقه)",
    "save": "ذخیره",
    "cancel": "انصراف",
    "conflict_title": "فایل از قبل موجود است",
    "conflict_text": "«{name}» روی دیسک هست ({local}) ولی نسخه‌ی مخزن {remote} است. چه کار شود؟",
    "keep_both": "هر دو نگه داشته شود (قبلی به .old تغییر نام یابد)",
    "overwrite": "بازنویسی و دانلود از نو",
    "skip_file": "رد کردن این فایل",
    "apply_all": "برای همه‌ی فایل‌های این مدل اعمال شود",
    "update_result": "بررسی به‌روزرسانی: {changed} تغییر کرده، {added} جدید، {removed} حذف‌شده",
    "no_changes": "به‌روز است — چیزی عوض نشده.",
    "confirm_exit": "دانلود در جریان است. واقعاً خارج می‌شوید؟",
    "exit_title": "خروج",
    "tray_show": "نمایش پنجره",
    "tray_pause_all": "توقف همه",
    "tray_start_all": "شروع همه",
    "tray_exit": "خروج",
    "queue_done": "صف تمام شد!",
    "added_to_queue": "به صف اضافه شد: {repo}",
    "hardware_note_manual": "(دستی)",
    "yes": "بله",
    "no": "خیر",
    "ok": "باشه",
    "stop_shutdown": "لغو",
    "log_hint": "فعّالیت و اخطار دانلودها",
    "log_filter": "پالایش متن یا سطح لاگ",
    "log_copy": "کپی لاگ فیلترشده",
    "log_clear": "پاک کردن لاگ",
    "log_save": "ذخیره لاگ...",
    "log_save_failed": "ذخیره لاگ ناموفق بود: {err}",
    "fit_warning_moe": "نتیجه‌ی زرد MoE: برای انتقال لایه‌های expert به RAM پردازنده از llama.cpp با --n-cpu-moe N یا -ot استفاده کنید؛ این روش کندتر است و به RAM کافی نیاز دارد.",
}


def _load_overrides(lang: str) -> dict:
    path = os.path.join(config.app_dir(), "locales", f"{lang}.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def set_language(lang: str) -> None:
    global _lang, _strings
    _lang = lang if lang in LANGS else "fa"
    base = dict(_EN if _lang == "en" else _FA)
    if _lang != "en":
        base.update(_load_overrides(_lang))
    _strings = base


def language() -> str:
    return _lang


def is_rtl() -> bool:
    return _lang in _RTL


def tr(key: str, **kwargs) -> str:
    s = _strings.get(key, _EN.get(key, key))
    if kwargs:
        try:
            s = s.format(**kwargs)
        except Exception:
            pass
    return s


def fmt_size(n: float) -> str:
    if n is None or n < 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d %s" % (int(n), unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "-"


def fmt_speed(bps: float) -> str:
    if not bps or bps <= 0:
        return "-"
    return fmt_size(bps) + "/s"


def fmt_eta(sec: float) -> str:
    if not sec or sec <= 0 or sec != sec:
        return "-"
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m {sec % 60:02d}s"
    h = sec // 3600
    m = (sec % 3600) // 60
    if h < 48:
        return f"{h}h {m:02d}m"
    return f"{h // 24}d {h % 24}h"


# Language initialization is performed by main.py / MainWindow after loading
# the saved configuration.  Keeping this module side-effect free also makes
# language changes deterministic in tests and embedders.
