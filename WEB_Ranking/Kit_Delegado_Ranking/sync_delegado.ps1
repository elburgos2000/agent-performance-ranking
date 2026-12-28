param(
    [ValidateSet("Once", "Bridge")]
    [string]$Mode = "Once",
    [string]$Source = ""
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$KitDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$SqlPath = Join-Path $KitDir "query_ranking_fcr_aht.sql"
$CsvPath = Join-Path $KitDir "ranking_diario.csv"

$VmBaseUrl   = "http://127.0.0.1/ranking"
$BridgeToken = "NC_RANKING_VDF_NLM_2026"
$PollSeconds = 20
$AutoHours   = @("08:00", "11:00", "15:00")

$UserTag = $env:USERNAME
if ([string]::IsNullOrWhiteSpace($Source)) {
    $Source = "Delegado ($UserTag)"
}

$Servers = @(
    "127.0.0.1,5081",
    "TPCCP-DB08.NovaCore BPO.co,5081",
    "TPCCP-DB08\SCDOM"
)

function Send-BridgeStatus {
    param([string]$Status, [string]$Message, [double]$DurationSec = 0)
    try {
        $payload = @{
            token        = $BridgeToken
            status       = $Status
            message      = $Message
            duration_sec = [math]::Round($DurationSec, 1)
        } | ConvertTo-Json -Compress
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($payload)
        Invoke-RestMethod -Uri "$VmBaseUrl/api/bridge/status" -Method Post -ContentType "application/json; charset=utf-8" -Body $bytes -TimeoutSec 15 | Out-Null
    } catch {
        Write-Host "[WARN] No se pudo reportar estado a la web: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

function Escape-CsvField {
    param($Val)
    if ($null -eq $Val -or $Val -is [System.DBNull]) { return "" }
    if ($Val -is [decimal] -or $Val -is [double] -or $Val -is [single] -or $Val -is [int] -or $Val -is [long]) {
        return [System.Convert]::ToString($Val, [System.Globalization.CultureInfo]::InvariantCulture)
    }
    $s = [string]$Val
    if ($s.Contains(",") -or $s.Contains('"') -or $s.Contains("`n") -or $s.Contains("`r")) {
        return '"' + $s.Replace('"', '""') + '"'
    }
    return $s
}

function Invoke-SqlExtract {
    if (-not (Test-Path $SqlPath)) {
        throw "No se encontro el archivo SQL en: $SqlPath"
    }
    $sql = [System.IO.File]::ReadAllText($SqlPath, [System.Text.Encoding]::UTF8)

    $conn = $null
    $lastErr = $null
    foreach ($srv in $Servers) {
        try {
            $cs = "Server=$srv;Database=Kestrel Telecom;Integrated Security=True;TrustServerCertificate=True;Connection Timeout=25;"
            $c = New-Object System.Data.SqlClient.SqlConnection($cs)
            $c.Open()
            $conn = $c
            Write-Host "[SQL] Conectado a $srv como $env:USERDOMAIN\$env:USERNAME" -ForegroundColor Cyan
            break
        } catch {
            $lastErr = $_.Exception.Message
        }
    }

    if ($null -eq $conn) {
        throw "No se pudo conectar a SQL Server (TPCCP-DB08\SCDOM). Verifica red corporativa/VPN y permisos de lectura. Ultimo error: $lastErr"
    }

    try {
        $cmd = $conn.CreateCommand()
        $cmd.CommandText = $sql
        $cmd.CommandTimeout = 180
        $reader = $cmd.ExecuteReader()

        # Avanzar por posibles resultsets vacios hasta el SELECT final
        while ($reader.FieldCount -eq 0 -and $reader.NextResult()) {}
        if ($reader.FieldCount -eq 0) {
            throw "La consulta SQL no devolvio columnas."
        }

        $utf8Bom = New-Object System.Text.UTF8Encoding($true)
        $writer = New-Object System.IO.StreamWriter($CsvPath, $false, $utf8Bom)
        try {
            $colCount = $reader.FieldCount
            $headers = New-Object string[] $colCount
            for ($i = 0; $i -lt $colCount; $i++) {
                $headers[$i] = Escape-CsvField $reader.GetName($i)
            }
            $writer.WriteLine(($headers -join ","))

            $rowCount = 0
            $vals = New-Object object[] $colCount
            $lineArr = New-Object string[] $colCount
            while ($reader.Read()) {
                $null = $reader.GetValues($vals)
                for ($i = 0; $i -lt $colCount; $i++) {
                    $lineArr[$i] = Escape-CsvField $vals[$i]
                }
                $writer.WriteLine(($lineArr -join ","))
                $rowCount++
            }
        } finally {
            $writer.Close()
            $reader.Close()
        }
        return $rowCount
    } finally {
        $conn.Close()
    }
}

function Upload-CsvToVm {
    param([string]$RunSource, [double]$DurationSec)

    $boundary = "----RankingPSBoundary" + [Guid]::NewGuid().ToString("N")
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $ms = New-Object System.IO.MemoryStream

    $fields = @{
        token        = $BridgeToken
        duration_sec = ([math]::Round($DurationSec, 1)).ToString([System.Globalization.CultureInfo]::InvariantCulture)
        source       = $RunSource
    }
    foreach ($k in $fields.Keys) {
        $part = "--$boundary`r`nContent-Disposition: form-data; name=`"$k`"`r`n`r`n$($fields[$k])`r`n"
        $b = $utf8NoBom.GetBytes($part)
        $ms.Write($b, 0, $b.Length)
    }

    $fileHeader = "--$boundary`r`nContent-Disposition: form-data; name=`"file`"; filename=`"ranking_diario.csv`"`r`nContent-Type: text/csv`r`n`r`n"
    $bh = $utf8NoBom.GetBytes($fileHeader)
    $ms.Write($bh, 0, $bh.Length)

    $fileBytes = [System.IO.File]::ReadAllBytes($CsvPath)
    $ms.Write($fileBytes, 0, $fileBytes.Length)

    $footer = "`r`n--$boundary--`r`n"
    $bf = $utf8NoBom.GetBytes($footer)
    $ms.Write($bf, 0, $bf.Length)

    $bodyBytes = $ms.ToArray()
    $ms.Close()

    $req = [System.Net.HttpWebRequest]::Create("$VmBaseUrl/api/bridge/upload")
    $req.Method = "POST"
    $req.ContentType = "multipart/form-data; boundary=$boundary"
    $req.ContentLength = $bodyBytes.Length
    $req.Timeout = 90000

    $reqStream = $req.GetRequestStream()
    $reqStream.Write($bodyBytes, 0, $bodyBytes.Length)
    $reqStream.Close()

    $resp = $req.GetResponse()
    try {
        $sr = New-Object System.IO.StreamReader($resp.GetResponseStream())
        $txt = $sr.ReadToEnd()
        $sr.Close()
        return ($txt | ConvertFrom-Json)
    } finally {
        $resp.Close()
    }
}

function Invoke-FullSync {
    param([string]$RunSource)
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    Write-Host ""
    Write-Host "[SYNC] Iniciando extraccion SQL ($RunSource)..." -ForegroundColor White
    Send-BridgeStatus -Status "running" -Message "Extrayendo datos desde SQL Server ($RunSource)..."

    try {
        $rows = Invoke-SqlExtract
        $elapsed = $sw.Elapsed.TotalSeconds
        $kb = [math]::Round(((Get-Item $CsvPath).Length / 1024.0), 1)
        Write-Host ("[SYNC] Extraidas {0:N0} filas ({1} KB) en {2:N1}s. Subiendo a la web..." -f $rows, $kb, $elapsed) -ForegroundColor Cyan

        $res = Upload-CsvToVm -RunSource $RunSource -DurationSec $elapsed
        $totalSec = $sw.Elapsed.TotalSeconds
        Write-Host ("[OK] Web actualizada en {0:N1}s -> {1:N0} filas | AHT al: {2} | FCR cerrado al: {3}" -f $totalSec, $res.rows, $res.last_aht_date, $res.last_fcr_closed_date) -ForegroundColor Green
        Write-Host "     URL: $VmBaseUrl/" -ForegroundColor Green
        return $res
    } catch {
        $elapsed = $sw.Elapsed.TotalSeconds
        $errMsg = $_.Exception.Message
        Write-Host "[ERROR] Fallo la sincronizacion: $errMsg" -ForegroundColor Red
        Send-BridgeStatus -Status "error" -Message ("Error SQL ({0}): {1}" -f $RunSource, $errMsg.Substring(0, [math]::Min(200, $errMsg.Length))) -DurationSec $elapsed
        throw
    }
}

if ($Mode -eq "Once") {
    Invoke-FullSync -RunSource $Source | Out-Null
    exit 0
}

# MODO PUENTE AUTOMATICO
Write-Host "========================================================================" -ForegroundColor Cyan
Write-Host "  PUENTE AUTO-SYNC DELEGADO - RANKING FCR & AHT (Kestrel Telecom UNIT_A)" -ForegroundColor Cyan
Write-Host "  Usuario    : $env:USERDOMAIN\$env:USERNAME" -ForegroundColor White
Write-Host "  Web        : $VmBaseUrl/" -ForegroundColor White
Write-Host "  Auto-horas : $($AutoHours -join ', ')" -ForegroundColor White
Write-Host "  Escuchando boton 'Actualizar Datos' de la web cada ${PollSeconds}s..." -ForegroundColor Green
Write-Host "========================================================================" -ForegroundColor Cyan

$ranToday = @{}
$lastDay = (Get-Date).ToString("yyyy-MM-dd")

while ($true) {
    try {
        $now = Get-Date
        $today = $now.ToString("yyyy-MM-dd")
        $hhmm = $now.ToString("HH:mm")

        if ($today -ne $lastDay) {
            $ranToday = @{}
            $lastDay = $today
        }

        foreach ($h in $AutoHours) {
            if ($hhmm -eq $h -and -not $ranToday.ContainsKey($h)) {
                $ranToday[$h] = $true
                Write-Host "[$($now.ToString('HH:mm:ss'))] Ejecutando actualizacion programada ($h)..." -ForegroundColor Cyan
                try { Invoke-FullSync -RunSource "Auto-Programado $h ($UserTag)" | Out-Null } catch {}
            }
        }

        $pollUrl = "$VmBaseUrl/api/bridge/poll?token=$([Uri]::EscapeDataString($BridgeToken))"
        $poll = Invoke-RestMethod -Uri $pollUrl -Method Get -TimeoutSec 12
        if ($poll.should_sync -eq $true) {
            $who = if ($poll.requested_by) { $poll.requested_by } else { "Operacion Web" }
            Write-Host "[$($now.ToString('HH:mm:ss'))] Solicitud recibida desde la web por: $who" -ForegroundColor Yellow
            try { Invoke-FullSync -RunSource "Web ($who via $UserTag)" | Out-Null } catch {}
        }
    } catch {
        Write-Host "[$((Get-Date).ToString('HH:mm:ss'))] Esperando conexion con la web ($($_.Exception.Message))" -ForegroundColor DarkYellow
    }
    Start-Sleep -Seconds $PollSeconds
}
