# fonts (Vazirmatn)

The official **Vazirmatn** Regular and Bold TTF files are bundled in this
repository, so Windows EXE builds do not need a network download:

- `Vazirmatn-Regular.ttf`
- `Vazirmatn-Bold.ttf`
- `OFL.txt` — the SIL Open Font License

Both build paths already include this directory with PyInstaller's
`--add-data "fonts;fonts"` option (`.github/workflows/windows-exe-release.yml`
and `build_exe_windows.bat`). The theme loader falls back to an installed
system font only if a bundled file cannot be loaded.

Upstream: https://github.com/rastikerdar/vazirmatn

## فارسی

فونت‌های رسمی وزیرمتن (Regular و Bold) همراه برنامه و بیلد ویندوز بسته‌بندی
شده‌اند و نیازی به دانلود در زمان build نیست. مجوز SIL Open Font License در
`OFL.txt` قرار دارد. در صورت خرابی یا نبود فایل، تم از فونت سیستم fallback
می‌کند.
