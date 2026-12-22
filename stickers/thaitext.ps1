# วาดข้อความไทยเป็น PNG พื้นใส ด้วย GDI+ ของ Windows (วางสระและวรรณยุกต์ถูกตำแหน่ง)
# -Font เป็นชื่อฟอนต์ที่ติดตั้งในเครื่อง หรือ path ไฟล์ .ttf (เช่น Google Font ที่ดาวน์โหลดไว้)
param([string]$Text, [string]$Out, [string]$Font = 'Leelawadee UI', [float]$Size = 56,
      [string]$Color = '#C2187A', [string]$StrokeColor = '#FFFFFF', [float]$Stroke = 7)
Add-Type -AssemblyName System.Drawing
if (Test-Path $Font) {
    $pfc = New-Object System.Drawing.Text.PrivateFontCollection
    $pfc.AddFontFile((Resolve-Path $Font).Path)
    $fam = $pfc.Families[0]
} else { $fam = New-Object System.Drawing.FontFamily($Font) }
$style = if ($fam.IsStyleAvailable([System.Drawing.FontStyle]::Bold)) { [System.Drawing.FontStyle]::Bold } else { [System.Drawing.FontStyle]::Regular }
$path = New-Object System.Drawing.Drawing2D.GraphicsPath
$fmt = [System.Drawing.StringFormat]::GenericTypographic
$path.AddString($Text, $fam, [int]$style, $Size, (New-Object System.Drawing.PointF(0, 0)), $fmt)
$b = $path.GetBounds()
$pad = [int]($Stroke + 4)
$w = [int][math]::Ceiling($b.Width) + $pad * 2; $h = [int][math]::Ceiling($b.Height) + $pad * 2
$m = New-Object System.Drawing.Drawing2D.Matrix
$m.Translate($pad - $b.X, $pad - $b.Y); $path.Transform($m)
$bmp = New-Object System.Drawing.Bitmap($w, $h, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.SmoothingMode = 'AntiAlias'; $g.Clear([System.Drawing.Color]::Transparent)
if ($Stroke -gt 0) {
$pen = New-Object System.Drawing.Pen([System.Drawing.ColorTranslator]::FromHtml($StrokeColor), ($Stroke * 2))
$pen.LineJoin = 'Round'
$g.DrawPath($pen, $path)
}
$g.FillPath((New-Object System.Drawing.SolidBrush([System.Drawing.ColorTranslator]::FromHtml($Color))), $path)
$bmp.Save($Out, [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose(); $bmp.Dispose()
