# คำสั่งลัดสำหรับดูแล Lek-AI บน Windows
# ใช้ผ่าน  ai <คำสั่ง>  ใน Terminal (คำสั่ง update / restart / backup ต้องเปิด Terminal แบบ Administrator)
param([string]$Command = 'help', [string]$Arg = '')
[Console]::OutputEncoding = [Text.Encoding]::UTF8   # ให้ภาษาไทยแสดงถูกเมื่อสั่งผ่าน SSH
. "$PSScriptRoot\common.ps1"

function Show-Section([string]$t) { Write-Host "`n== $t ==" -ForegroundColor Cyan }

switch ($Command) {
    'status' {
        Show-Section 'Open WebUI'
        if (Test-OpenWebUI) { Write-Host 'ทำงานปกติ  http://127.0.0.1:3000' -ForegroundColor Green }
        else { Write-Host 'ไม่ตอบ: ลอง  ai restart  แล้วดู  ai logs' -ForegroundColor Red }

        Show-Section 'LM Studio'
        try {
            $m = Invoke-RestMethod -Uri 'http://127.0.0.1:1234/v1/models' -TimeoutSec 5
            Write-Host 'server ทำงานปกติ โมเดลที่เรียกใช้ได้:' -ForegroundColor Green
            $m.data | ForEach-Object { Write-Host "  - $($_.id)" }
        } catch { Write-Host 'server ไม่ตอบ: เปิด LM Studio แล้วเปิด server ที่แท็บ Developer' -ForegroundColor Red }

        Show-Section 'GPU'
        nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv,noheader

        Show-Section 'ดิสก์'
        Get-Volume | Where-Object { $_.DriveLetter -and $_.DriveType -eq 'Fixed' } |
            Select-Object DriveLetter, @{n='FreeGB';e={[math]::Round($_.SizeRemaining/1GB)}}, @{n='SizeGB';e={[math]::Round($_.Size/1GB)}} |
            Format-Table -AutoSize

        Show-Section 'Backup ล่าสุด'
        $bl = Join-Path $LogDir 'backup.log'
        if (Test-Path $bl) { Get-Content $bl -Tail 3 } else { Write-Host 'ยังไม่เคย backup: รัน scripts\setup-backup.ps1' }

        Show-Section 'Tailscale'
        $ts = "$env:ProgramFiles\Tailscale\tailscale.exe"
        if (Test-Path $ts) { & $ts status | Select-Object -First 5 }
    }
    'logs' {
        Get-Content (Join-Path $LogDir 'open-webui.log') -Tail 100 -Wait
    }
    'restart' {
        Stop-OpenWebUI; Start-OpenWebUI
        Write-Host 'รีสตาร์ต Open WebUI แล้ว รอราว 1 นาทีแล้วตรวจด้วย  ai status'
    }
    'models' {
        $lms = Get-LmsPath
        if ($lms) { & $lms ls } else { Write-Host 'ไม่พบคำสั่ง lms: เปิด LM Studio หนึ่งครั้ง แล้วรัน  %USERPROFILE%\.lmstudio\bin\lms.exe bootstrap' }
    }
    'free-gpu' {
        $lms = Get-LmsPath
        if ($lms) {
            & $lms unload --all
            Write-Host 'คืน VRAM จาก LM Studio แล้ว'
            Write-Host 'ใช้ ComfyUI เสร็จแล้วให้รัน  ai load-model  เพื่อโหลดโมเดลแชทกลับด้วย context เต็ม (ถ้าปล่อยให้โหลดเอง context จะเล็กลง)'
        }
        else { Write-Host 'ไม่พบคำสั่ง lms: ใช้ปุ่ม Eject ในหน้าจอ LM Studio แทน' }
    }
    'load-model' {
        # โหลดโมเดลแชทด้วยค่าที่เหมาะกับเครื่องนี้ (context ยาว, ทีละ 1 แชท) และไม่ปลดเองเมื่อว่าง
        # MTP เดาล่วงหน้าทีละ 1 โทเค็น: วัดบน RTX 6000 ได้ 35.8 tok/s เทียบกับ 27.6 แบบปิด (ทดสอบ 2026-12-21, เดา 2 = 33.6, เดา 4 = 27.0)
        $lms = Get-LmsPath
        if (-not $lms) { Write-Host 'ไม่พบคำสั่ง lms' -ForegroundColor Red; break }
        $m = Get-ChatModelConfig
        & $lms unload --all 2>&1 | Out-Null
        & $lms load $m.Model -c $m.ContextLength --parallel 1 --gpu max --speculative-draft-mtp --speculative-draft-max-tokens 1 -y
        & $lms ps
    }
    'ensure-model' {
        # ตัวเช็กอัตโนมัติ: ถ้าโมเดลแชทหายหรือโดนโหลดใหม่ด้วยค่าเริ่มต้นของ LM Studio (context เล็ก, หลายงานพร้อมกัน) ให้โหลดกลับ
        $lms = Get-LmsPath
        if (-not $lms) { break }
        # ระหว่างสร้างรูป (ai stickers) การ์ดจอถูกใช้อยู่: ไม่โหลดโมเดลแชท (lock เก่าเกิน 3 ชม. ถือว่าค้าง)
        $lock = Join-Path $AiRoot 'gpu-busy.lock'
        if ((Test-Path $lock) -and (Get-Item $lock).LastWriteTime -gt (Get-Date).AddHours(-3)) { break }
        $busy = Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match 'ai\.ps1.*(load-model|ensure-model)|lms(\.exe)?"? load' }
        if ($busy) { break }   # กำลังโหลดอยู่ ไม่ซ้ำ
        $m = Get-ChatModelConfig
        $line = (& $lms ps 2>&1 | Out-String) -split "`n" | Where-Object { $_ -match [regex]::Escape($m.Model) } | Select-Object -First 1
        $ok = $false
        if ($line -match 'GB\s+(\d+)\s+(\d+)\s') {
            $ok = ([int]$Matches[1] -eq $m.ContextLength) -and ([int]$Matches[2] -eq 1)
        }
        if ($ok) { break }
        Write-AiLog 'model-check.log' "พบโมเดลไม่ตรงค่า ($($line.Trim())) -> โหลดใหม่ context $($m.ContextLength)"
        & $lms unload --all 2>&1 | Out-Null
        & $lms load $m.Model -c $m.ContextLength --parallel 1 --gpu max --speculative-draft-mtp --speculative-draft-max-tokens 1 -y 2>&1 | Out-Null
        Write-AiLog 'model-check.log' 'โหลดใหม่เสร็จ'
    }
    'stickers' {
        # สร้างสติ๊กเกอร์ LINE ด้วย ComfyUI: ai stickers mascot | ai stickers set <รูปมาสคอต> | ai stickers text <โฟลเดอร์ชุด>
        $py = Join-Path $AiRoot 'stickers\venv\Scripts\python.exe'
        & $py (Join-Path $AiRoot 'stickers\make_stickers.py') $Arg @args
    }
    'backup' {
        & "$PSScriptRoot\backup-to-nas.ps1"
    }
    'update' {
        Write-Host 'สำรองข้อมูลก่อนอัปเดต...'
        & "$PSScriptRoot\backup-to-nas.ps1"
        if ($LASTEXITCODE -ne 0) { Write-Host 'backup ไม่สำเร็จ: ยกเลิกการอัปเดต' -ForegroundColor Red; break }
        Stop-OpenWebUI
        & (Join-Path $AiRoot 'open-webui\venv\Scripts\python.exe') -m pip install --upgrade open-webui
        Start-OpenWebUI
        Write-Host 'อัปเดต Open WebUI แล้ว · LM Studio อัปเดตผ่านหน้าจอของโปรแกรมเอง · ตรวจด้วย  ai status'
    }
    default {
        Write-Host @'
คำสั่ง ai:
  ai status      ดูสถานะ Open WebUI, LM Studio, GPU, ดิสก์, backup และ Tailscale
  ai logs        ดู log ของ Open WebUI (กด Ctrl+C เพื่อออก)
  ai restart     รีสตาร์ต Open WebUI                       (ต้องใช้ Terminal แบบ Administrator)
  ai models      ดูโมเดลที่ดาวน์โหลดไว้ใน LM Studio
  ai free-gpu    คืน VRAM ทันที (ก่อนใช้ ComfyUI)
  ai load-model  โหลดโมเดลแชทด้วย context เต็ม (หลังใช้ ComfyUI เสร็จ)
  ai ensure-model  เช็กว่าโมเดลแชทโหลดด้วยค่าที่ตั้งไว้ ถ้าไม่ตรงให้โหลดใหม่ (ตัวตั้งเวลาเรียกให้ทุก 10 นาที)
  ai stickers mascot          สร้างมาสคอตให้เลือก 4 แบบ (หยุดโมเดลแชทระหว่างวาด แล้วโหลดกลับเอง)
  ai stickers set <รูป>       สร้างสติ๊กเกอร์ LINE ทั้งชุดจากมาสคอตที่เลือก (แก้ข้อความ/ท่าใน C:\ai\stickers\stickers.json)
  ai backup      สำรองข้อมูลไป NAS ทันที                    (ต้องใช้ Terminal แบบ Administrator)
  ai update      backup แล้วอัปเดต Open WebUI                (ต้องใช้ Terminal แบบ Administrator)
'@
    }
}
