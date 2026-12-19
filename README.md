# HF Downloader v2

دانلودر گرافیکی، سریع و حرفه‌ای برای هاگینگ فیس — نسخه‌ی بازنویسی‌شده بر اساس بررسی ۲۷ موردی کد قبلی. رابط کاربری با **PySide6 (Qt)**، فارسی/انگلیسی با **RTL کامل** و تم تیره‌ی یکپارچه.

---

## تغییرات نسبت به نسخه‌ی قبل (نگاشت کامل مشکلات)

### مشکلات حیاتی
| # | مشکل | راه‌حل اعمال‌شده |
|---|---|---|
| ۱ | پاک شدن تنظیمات در نسخه‌ی EXE | تنظیمات در `%APPDATA%\HFDownloader` (ویندوز) یا `~/.config/hfdownloader` ذخیره می‌شود؛ حالت پرتابل با فایل `portable.flag` کنار exe |
| ۲ | ارسال توکن به هر هاست ریدایرکتی | کلاس NoStrip حذف شد. توکن فقط در درخواست `resolve` می‌رود؛ درخواست‌های قطعه‌ها با سشن جدا و **بدون هدر احراز هویت** به CDN امضاشده می‌روند. برای آینه‌ی شخص ثالث هشدار داده می‌شود |
| ۳ | درصد و ETA غلط بعد از ادامه | `done_bytes` بعد از خواندن وضعیت قطعه‌ها بازسازی می‌شود (`sum(chunks.done)`) |
| ۴ | شروع خودکار صف و پاک شدن وضعیت | وضعیت واقعی (Paused/Failed/Completed) و حجم دانلودشده در `tasks.json` ذخیره می‌شود؛ گزینه‌ی «شروع خودکار» پیش‌فرض خاموش است |
| ۵ | پاک شدن بی‌اجازه‌ی فایل کاربر | فایل موجود هرگز بدون اجازه حذف نمی‌شود: بازنویسی / نگه‌داشتن هر دو (`.old`) / رد کردن — با دیالوگ و گزینه‌ی «برای همه‌ی فایل‌ها اعمال شود» |
| ۶ | مسیر `../../..` مخرب | هر مسیر با `safe_join` اعتبارسنجی می‌شود؛ نام‌های رزروشده‌ی ویندوز و کاراکترهای ممنوع هم اصلاح می‌شوند |

### سرعت و دانلود
| # | مشکل | راه‌حل |
|---|---|---|
| ۷ | درخواست به `resolve` برای هر قطعه | آدرس نهایی CDN یک بار با `allow_redirects=False` گرفته و برای همه‌ی قطعه‌ها استفاده می‌شود؛ با ۴۰۳ (انقضای امضا) دوباره گرفته می‌شود. اندازه‌ی قطعه ۱ تا ۲۵۶ مگابایت قابل تنظیم (پیش‌فرض ۳۲) |
| ۸ | ۴۲۹ و قطعی اینترنت | خطای شبکه = تلاش نامحدود با backoff (۵ تا ۶۰ ثانیه)؛ ۴۲۹ = انتظار طبق هدر `Retry-After` |
| ۹ | دانلود پشت‌سرهم فایل‌ها | چند فایل هم‌زمان (قابل تنظیم) + سقف سراسری اتصال‌ها؛ قطعه‌ها بین همه‌ی فایل‌ها توزیع می‌شوند |
| ۱۰ | فضای دیسک فقط لاگ | قبل از شروع: `نیاز = باقی‌مانده − دانلودشده + ذخیره`؛ در نبود فضا تسک با وضعیت «فضای دیسک کافی نیست» می‌ایستد. فضای آزاد در پایین صفحه‌ی انتخاب هم دیده می‌شود |
| ۱۱ | مسیر طولانی ویندوز | پیشوند `\\?\` روی همه‌ی عملیات فایل |
| ۱۲ | فایل موقت | `FSCTL_SET_SPARSE` روی ویندوز + `fsync` قبل از تغییر نام نهایی (مقاوم به قطع برق) |
| ۱۳ | Pause/Start هم‌زمان | وضعیت «در حال توقف...» + اگر Start بزنید تا توقف کامل، بعد از توقف خودکار ادامه می‌یابد |

### کوانت و سخت‌افزار
| # | مشکل | راه‌حل |
|---|---|---|
| ۱۴ | تشخیص ناقص کوانت | regex بی‌حساسیت به حروف با فرمت‌های جدید: `MXFP4(_MOE)`، `NVFP4`، `TQ1_0/TQ2_0`، `IQ*`، `UD-*`، پسوند شارد حذف می‌شود؛ فایل بدون برچسب = گروه جدا |
| ۱۵ | mmproj با هم تیک می‌خوردند | هر mmproj یک گروه جدا (mmproj-F16 ≠ BF16 ≠ F32) + گزینه‌ی «تیک خودکار بهترین mmproj» (پیش‌فرض F16) |
| ۲۸ | **کوانت‌های نسخه‌های مختلف با هم ادغام می‌شدند** (ریپوی تستی شما: ۶ شارد UD-Q4_K_XL از root+v1+v2 در یک گروه ۱۰۱ گیگی) | گروه‌بندی با کلید (نوع، **نسخه/scope**، برچسب): scope = مسیر پوشه‌ی فایل منهای پوشه‌هایی که خودشان نام کوانت هستند (ساختار TheBloke/unsloth). نتیجه: سه گروه ۳۳.۷ گیگی جدا با برچسب `[root]/[v1]/[v2]`؛ LoRA و mmproj هم scope جدا دارند. تست رگرسیون با سناریوی دقیق ریپوی شما اضافه شد |
| ۱۶ | محاسبه‌ی رنگ ساده | ورودی طول context، RAM **آزاد** (نه کل)، ذخیره برای سیستم‌عامل، تخمین KV-cache، تشخیص NVIDIA/AMD/Intel/Apple Silicon (حافظه یکپارچه) + امکان مقدار دستی. متن قرمز مطابق درخواست شما: «فقط با برنامه‌های خاصی که SSD را به‌جای RAM استفاده می‌کنند (mmap) قابل اجراست و بسیار کند خواهد بود» |
| ۱۷ | ستاره‌ی Best | دو نشان جدا: **بهترین کیفیت قابل اجرا** و **متعادل‌ترین** بر پایه‌ی رتبه‌ی کیفیت و حاشیه‌ی امنیت |

### رابط کاربری
| # | مشکل | راه‌حل |
|---|---|---|
| ۱۸ | چک‌باکس متنی | مهاجرت به PySide6: چک‌باکس واقعی سه‌حالته؛ کلیک روی کل ردیف و کلید Space |
| ۱۹ | ظاهر قدیمی | تم تیره‌ی کامل QSS (لیست Combobox، اسکرول‌بار، Spinbox، منو، Tooltip...) + فونت وزیرمتن (داخل بسته)؛ DPI با Qt درست است |
| ۲۰ | زبان فارسی | سیستم i18n با `tr()` + دکمه‌ی تغییر زبان + RTL کامل |
| ۲۱ | بازسازی کل جدول هر نیم ثانیه | فقط ردیف‌های تغییرکرده درجا به‌روز می‌شوند |
| ۲۲ | تجربه‌ی چندمدلی ناقص | نوار پایین: «n فایل، حجم کل، فضای آزاد»، پذیرش چند لینک چندخطی، هشدار مدل تکراری، ورودی اخیر |
| ۲۳ | پارسر لینک ناقص | `hf.co/...`، بدون `https://`، شاخه‌ی چندبخشی، دیتاست، `blob/resolve`، `owner/repo@rev` و سبک ollama با `:Q4_K_M` (تیک خودکار همان کوانت) |

### ذخیره‌سازی و معماری
| # | مشکل | راه‌حل |
|---|---|---|
| ۲۴ | ساختار پوشه | قالب قابل تنظیم `{owner}/{repo}` یا `{repo}`؛ برای revision غیر از main پسوند `@rev` |
| ۲۵ | فایل موقت پخش‌شده | همه‌ی فایل‌های موقت/وضعیت در یک پوشه‌ی پنهان `<مدل>/.hfd_tmp` (همان درایو)؛ حذف تسک با گزینه‌ی «حذف فایل‌های ناقص» |
| ۲۶ | استفاده نشدن از huggingface_hub | فهرست فایل‌ها، متادیتا، احراز هویت و ساخت URL از `HfApi.list_repo_tree` / `model_info` / `hf_hub_url` (جدیدترین نسخه)؛ خودِ انتقال با موتور Range سفارشی؛ `HF_HUB_DISABLE_XET=1` |
| ۲۷ | توکن متن ساده | `keyring` (Credential Manager ویندوز)؛ جایگزین‌ها: متغیر محیطی `HF_TOKEN` و فایل توکن هاگینگ فیس |

### قابلیت‌های حرفه‌ای اضافه‌شده
- جستجوی مدل داخل برنامه (فیلتر GGUF، مرتب‌سازی بر اساس دانلود)
- کارت مدل: لایسنس، تعداد دانلود، gated/خصوصی + دکمه‌ی باز کردن در مرورگر
- محدودیت سرعت (token-bucket) و بازه‌ی زمانی دانلود (مثلاً فقط شب)
- جابه‌جایی ترتیب صف (بالا/پایین)
- اعلان پایان صف، سینی سیستم، خاموش‌کردن خودکار رایانه (با فاصله‌ی لغو)
- بررسی SHA256 موازی در پس‌زمینه (نه بلافاصله بعد از هر فایل)
- تاریخچه‌ی مدل‌های اخیر و دکمه‌ی «بررسی به‌روزرسانی» (مقایسه‌ی SHA/حجم)
- ETA هموارشده (میانگین متحرک) و سرعت سراسری در نوار وضعیت
- پروکسی + دکمه‌ی آزمایش اتصال، لاگ چرخشی در فایل
- تست خودکار برای پارسر لینک، تشخیص کوانت، رنگ‌بندی و منطق resume
- **فایل لینک منبع**: در پوشه‌ی هر مدل یک فایل `huggingface-link.txt` ساخته می‌شود که آدرس کامل مخزن داخلش است (برای شاخه‌ی غیر main با پسوند `/tree/<شاخه>` و برای دیتاست با پیشوند `datasets/`). از تنظیمات قابل خاموش کردن است و از منوی راست‌کلیک هر تسک می‌توانید آن را بازسازی کنید.

> موارد عمداً برای نسخه‌های بعد: توقف/ادامه‌ی هر فایل به‌تنهایی، نمودار زنده‌ی سرعت، علاقه‌مندی‌ها.

---

## اجرا

### ویندوز
1. پایتون ۳.۱۰+ از python.org (تیک **Add python.exe to PATH**).
2. دابل‌کلیک روی `run_windows.bat` (دفعه‌ی اول کتابخانه‌ها را نصب می‌کند).

یا دستی:
```bat
pip install -r requirements.txt
python main.py
```

### لینوکس / مک
```bash
pip3 install -r requirements.txt
python3 main.py
```

### ساخت EXE تک‌فایلی
دابل‌کلیک روی `build_exe_windows.bat` → خروجی `dist\HF-Downloader.exe`.
تنظیمات/توکن/صف در `%APPDATA%\HFDownloader` ذخیره می‌شوند و با بستن برنامه پاک نمی‌شوند.
برای حالت پرتابل (تنظیمات کنار exe) یک فایل خالی با نام `portable.flag` کنار exe بسازید.

### ساخت خودکار EXE و release
workflow ی `.github/workflows/windows-exe-release.yml` روی هر push/pull request تست می‌گیرد و EXE می‌سازد. برای انتشار عمومی، تگ `v*` (مثلاً `v2.0.1`) بسازید و push کنید؛ job ویندوز پس از گذراندن تست‌ها فایل `HF-Downloader.exe` را به GitHub Release همان تگ اضافه می‌کند. artifact EXE نیز برای اجرای دستی در دسترس است.

---

## استفاده

1. **تب دانلود**: لینک را بدهید — چند لینک در چند خط هم قبول است. هر دو شکل کامل (`https://huggingface.co/unsloth/...`) و کوتاه (`unsloth/...`) پارس می‌شود.
2. بعد از واکشی، صفحه به **دو بخش** تقسیم می‌شود:
   - **فایل‌های ریپو** — درختِ واقعی پوشه‌های ریپو؛ هر فایل زیر پوشه‌ی واقعی خودش (root، `v1/`، `v2/`، …) با تیک سه‌حالته. هیچ گروه‌بندی‌ای اینجا انجام نمی‌شود.
   - **انتخابگر کوانتایز (پیشنهادی)** — لیست مسطح کوانت‌ها با رنگ سبز/زرد/قرمز بر اساس VRAM+RAM شما و نشان‌های «بهترین کیفیت قابل اجرا» / «متعادل‌ترین». با انتخابگرِ **«نسخه»** فقط کوانت‌های همان نسخه (ریشه / v1 / v2) لیست می‌شوند؛ هر نسخه تیک و نشان مخصوص خودش را دارد. تیک یک ردیف = دقیقاً فایل‌های همان نسخه در درخت (همه‌ی شارد‌ها)؛ تیک دستی در درخت هم به‌صورت دوطرفه روی همین لیست منعکس می‌شود (تیک کامل/بخشی).
3. **افزودن به صف** → مدل بعدی را واکشی کنید و تکرار کنید.
4. **تب صف**: شروع/توقف/تلاش دوباره، جابه‌جایی ترتیب، حذف (با یا بدون فایل‌های ناقص)، بررسی به‌روزرسانی. با راست‌کلیک منوی عمل‌ها باز می‌شود.
5. **تب جستجو**: جستجوی مدل با فیلتر GGUF و باز کردن مستقیم در تب دانلود.

## نکته‌ها

- توکن را در تنظیمات ذخیره کنید (Credential Manager)؛ اگر keyring در دسترس نباشد، fallback محدود به ۰۶۰۰ در پوشه‌ی تنظیمات ذخیره و دوباره خوانده می‌شود. توکن هیچ‌وقت در `config.json` نوشته نمی‌شود. برای مخازن gated و کاهش محدودیت نرخ لازم است.
- اگر از آینه‌ی `hf-mirror.com` استفاده می‌کنید، بدانید توکن شما موقع واکشی به آن هاست هم می‌رود (برنامه هشدار می‌دهد).
- فونت‌های رسمی وزیرمتن (`Vazirmatn-Regular.ttf` و `Vazirmatn-Bold.ttf`) همراه برنامه و بیلد ویندوز بسته‌بندی شده‌اند؛ مجوز آن‌ها در `fonts/OFL.txt` است. راهنما در `fonts/README.md`.
- برای تغییرات بازبینی و عیب‌یابی reset `10054` (ISP/VPN/DNS/آینه‌ی HF) سند `REVIEW_FOLLOWUP.md` را ببینید.
- تست‌ها: `python -m pytest tests/` — بدون نیاز به اینترنت (سرور HTTP محلی). smoke-testQt در CI ویندوز اجرا می‌شود و در سیستم بدون libGL skip می‌شود.
- لاگ برنامه: `~/.config/hfdownloader/logs/hfd.log` یا `%APPDATA%\HFDownloader\logs\hfd.log`.

---

## English summary

A professional GUI downloader for Hugging Face built with **PySide6** (dark theme, Persian/English + full RTL), using the latest `huggingface_hub` for listing/auth/URLs and a custom parallel-HTTP-Range engine for transfer (no hf_xet, no hf_transfer; `HF_HUB_DISABLE_XET=1`). All 27 issues from the code review are fixed — settings now live in `%APPDATA%/HFDownloader` or `~/.config/hfdownloader` (portable via `portable.flag`), tokens go to the OS keyring and are never leaked to CDN hosts, existing files are never deleted without asking (overwrite / keep-both / skip, with a dialog), repo paths are validated against traversal, the CDN URL is resolved once per file and reused for all chunks, 429/network outages retry with backoff + `Retry-After`, a global connection cap spans files, free disk space is enforced, temp files live in one hidden `.hfd_tmp` folder, quant detection covers IQ/TQ/MXFP4/NVFP4/UD labels with per-variant mmproj groups, green/yellow/red hardware-fit uses free RAM + KV-cache estimate + multi-vendor GPU detection, the UI has real tri-state checkboxes, in-place row updates, in-app model search, queue reorder, speed limit, schedule window, tray icon, background SHA256 verification, update check and unit tests (`python -m pytest tests/`).

**Two-panel file view (v2.1):** the download tab is split into a **raw repo tree** (every file under its real folder — root, `v1/`, `v2/` — no grouping) and a **quant picker** (flat list with green/yellow/red verdicts, best/balanced badges and a Version selector that shows only the quants of the chosen version). Groups are keyed by (kind, version-scope, label) so copies of the same quant in different version folders never merge again (the "101 GB Q4" bug); TheBloke/unsloth layouts where the folder name *is* the quant are unaffected. Ticks sync both ways between the panels, and each version gets its own badges.

Run: `pip install -r requirements.txt && python main.py` — build EXE: `build_exe_windows.bat`.
