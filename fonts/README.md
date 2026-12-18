# fonts (Vazirmatn)

فونت‌های وزیرمتن به دلیل حجم باینری در مخزن گیت‌هاب آپلود نشده‌اند.

- برنامه بدون این فایل‌ها هم درست کار می‌کند و به‌طور خودکار از فونت سیستم (Vazirmatn نصب‌شده، IRANSans، Segoe UI یا Tahoma) استفاده می‌کند (`hfd/ui/theme.py::_load_font`).
- برای فونت اصلی، دو فایل زیر را از مخزن رسمی دانلود و در همین پوشه قرار دهید:
  - `Vazirmatn-Regular.ttf`
  - `Vazirmatn-Bold.ttf`
  - https://github.com/rastikerdar/vazirmatn/releases

## English

The Vazirmatn TTF files are not stored in this repository (binary size).
The app falls back to system fonts automatically. To use the bundled font,
put `Vazirmatn-Regular.ttf` and `Vazirmatn-Bold.ttf` in this folder from
https://github.com/rastikerdar/vazirmatn/releases
