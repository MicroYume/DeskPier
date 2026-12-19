"""Optional local Windows OCR of a validated, metadata-free window frame only."""

import os
import re
import subprocess

from ..config import UserError
from .toolcheck import POWERSHELL, SYSTEM32, SYSTEM_ROOT

OCR_LIMIT = 4096
OCR_ERROR = "本机文字识别不可用，请检查 Windows OCR 语言包，或改用 PNG。"

# Only the fixed script goes on the command line. No file, URL, user script or
# image bytes are interpolated into the command. Both pipes are memory-only.
_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Foundation,ContentType=WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Length -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Wait-For($operation, [Type]$type) {
    $asTask.MakeGenericMethod($type).Invoke($null, @($operation)).GetAwaiter().GetResult()
}
$language = [Windows.Globalization.Language,Windows.Globalization,ContentType=WindowsRuntime]::new('zh-Hans-CN')
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language)
if ($null -eq $engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if ($null -eq $engine) { exit 2 }
$png = [Convert]::FromBase64String([Console]::In.ReadToEnd())
$stream = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
try {
    $writer = [IO.WindowsRuntimeStreamExtensions]::AsStream($stream)
    $writer.Write($png, 0, $png.Length)
    $writer.Flush()
    $stream.Seek(0)
    $decoder = Wait-For ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $max = [Windows.Media.Ocr.OcrEngine]::MaxImageDimension
    $scale = [Math]::Min(1.75, $max / [Math]::Max($decoder.PixelWidth, $decoder.PixelHeight))
    $transform = [Windows.Graphics.Imaging.BitmapTransform]::new()
    $transform.ScaledWidth = [Math]::Max(1.0, [Math]::Floor($decoder.PixelWidth * $scale))
    $transform.ScaledHeight = [Math]::Max(1.0, [Math]::Floor($decoder.PixelHeight * $scale))
    $transform.InterpolationMode = [Windows.Graphics.Imaging.BitmapInterpolationMode]::Linear
    $op = $decoder.GetSoftwareBitmapAsync(
        [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8, [Windows.Graphics.Imaging.BitmapAlphaMode]::Ignore,
        $transform, [Windows.Graphics.Imaging.ExifOrientationMode]::IgnoreExifOrientation,
        [Windows.Graphics.Imaging.ColorManagementMode]::DoNotColorManage)
    $bitmap = Wait-For $op ([Windows.Graphics.Imaging.SoftwareBitmap])
    $result = Wait-For ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    [Console]::Out.Write(($result.Lines.Text -join "`n"))
} finally {
    if ($bitmap) { $bitmap.Dispose() }
    if ($writer) { $writer.Dispose() }
    $stream.Dispose()
}
"""


def clean_lines(text: str) -> str:
    # The Chinese recognizer spaces individual ideographs. Preserve Latin words,
    # code, single-character labels and numbers; drop only small icon clusters.
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line or re.fullmatch(r"[《》〔〕囗℃◯◀▶□■●○◆◇▽△×\s]{2,12}", line):
            continue
        lines.append(re.sub(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])", "", line))
    return "\n".join(lines)


def read_ocr(data: str) -> str:
    """Send only the clean PNG base64 on stdin; never forward system errors."""
    if os.name != "nt":
        raise UserError(OCR_ERROR)
    try:
        proc = subprocess.run(
            [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _SCRIPT],
            input=data.encode("ascii"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"SystemRoot": str(SYSTEM_ROOT), "WINDIR": str(SYSTEM_ROOT), "PATH": str(SYSTEM32),
                 "PSModulePath": str(SYSTEM32 / "WindowsPowerShell" / "v1.0" / "Modules")},
            cwd=str(SYSTEM32), timeout=6, check=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return clean_lines(proc.stdout.decode("utf-8"))
    except (OSError, ValueError, subprocess.SubprocessError):
        raise UserError(OCR_ERROR) from None
