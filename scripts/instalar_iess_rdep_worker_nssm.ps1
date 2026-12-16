[CmdletBinding()]
param(
    [string]$ServiceName = "TtCWebIESSRDEP",
    [string]$BrowserRoot = ""
)

$ErrorActionPreference = "Stop"

$principal = New-Object Security.Principal.WindowsPrincipal(
    [Security.Principal.WindowsIdentity]::GetCurrent()
)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Ejecuta PowerShell como administrador."
}

$ProjectDir = "D:/Aplicaciones/TtCWeb"
if (-not (Test-Path (Join-Path $ProjectDir "manage.py"))) {
    throw "No se encontró manage.py en $ProjectDir."
}

$candidatosNssm = @(
    "C:/Program Files/NSSM/nssm.exe",
    "C:/NSSM/nssm.exe"
)
$Nssm = $candidatosNssm | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $Nssm) {
    throw "No se encontró nssm.exe en las rutas conocidas."
}

$PythonPath = (& $Nssm get TtCWeb Application 2>$null | Out-String).Trim()
$AppDirectory = (& $Nssm get TtCWeb AppDirectory 2>$null | Out-String).Trim()

if (-not (Test-Path $PythonPath -PathType Leaf)) {
    throw "No se pudo recuperar el Python configurado en el servicio TtCWeb: $PythonPath"
}
if (-not (Test-Path $AppDirectory -PathType Container)) {
    throw "No se pudo recuperar el directorio configurado en TtCWeb: $AppDirectory"
}

# El servicio web usa LocalSystem; se fija la ruta del navegador instalado
# en el perfil del usuario SERVER para que Playwright encuentre Chromium.
if (-not $BrowserRoot) {
    $BrowserRoot = Join-Path $env:LOCALAPPDATA "ms-playwright"
}
if (-not (Test-Path $BrowserRoot -PathType Container)) {
    throw "No existe el directorio de Playwright: $BrowserRoot"
}

$chromiumExe = $null
Get-ChildItem -Path $BrowserRoot -Directory -Filter "chromium-*" | ForEach-Object {
    foreach ($subruta in @("chrome-win64/chrome.exe", "chrome-win/chrome.exe")) {
        $candidato = Join-Path $_.FullName $subruta
        if ((-not $chromiumExe) -and (Test-Path $candidato -PathType Leaf)) {
            $chromiumExe = $candidato
        }
    }
}
if (-not $chromiumExe) {
    throw "No se encontró chrome.exe dentro de $BrowserRoot."
}

# Leer TOTALCOUNTS_DATA_ROOT desde Django sin mostrar secretos.
Push-Location $AppDirectory
try {
    $DataRootSalida = & $PythonPath -c "import os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','totalweb.settings'); import django; django.setup(); from django.conf import settings; print(settings.TOTALCOUNTS_DATA_ROOT)"
    if ($LASTEXITCODE -ne 0) {
        throw "No se pudo leer TOTALCOUNTS_DATA_ROOT desde Django."
    }
    $DataRoot = ($DataRootSalida | Select-Object -Last 1 | Out-String).Trim()
} finally {
    Pop-Location
}
if (-not $DataRoot) {
    throw "TOTALCOUNTS_DATA_ROOT está vacío."
}

New-Item -ItemType Directory -Force -Path $DataRoot | Out-Null
$LogDir = Join-Path $ProjectDir "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# Comprobar escritura con el usuario que instala el servicio.
$probe = Join-Path $DataRoot ("._rdep_setup_" + [guid]::NewGuid().ToString("N") + ".tmp")
try {
    Set-Content -LiteralPath $probe -Value "RDEP worker setup check" -Encoding ASCII
} finally {
    Remove-Item -LiteralPath $probe -Force -ErrorAction SilentlyContinue
}

if (Get-Service -Name $ServiceName -ErrorAction SilentlyContinue) {
    throw "El servicio $ServiceName ya existe. No se sobrescribirá automáticamente."
}

$stdout = Join-Path $LogDir "iess-rdep-worker.log"
$stderr = Join-Path $LogDir "iess-rdep-worker-error.log"

Write-Host "Instalando servicio RDEP..." -ForegroundColor Cyan
Write-Host "Python: $PythonPath"
Write-Host "Proyecto: $AppDirectory"
Write-Host "Chromium: $chromiumExe"
Write-Host "Almacenamiento: $DataRoot"
Write-Host "Identidad: LocalSystem (igual que TtCWeb)"

& $Nssm install $ServiceName $PythonPath "manage.py iess_rdep_worker --interval 5"
if ($LASTEXITCODE -ne 0) {
    throw "NSSM no pudo crear el servicio."
}

try {
    & $Nssm set $ServiceName AppDirectory $AppDirectory
    if ($LASTEXITCODE -ne 0) { throw "No se pudo configurar AppDirectory." }

    & $Nssm set $ServiceName AppEnvironmentExtra "PLAYWRIGHT_BROWSERS_PATH=$BrowserRoot"
    if ($LASTEXITCODE -ne 0) { throw "No se pudo configurar PLAYWRIGHT_BROWSERS_PATH." }

    & $Nssm set $ServiceName AppStdout $stdout
    if ($LASTEXITCODE -ne 0) { throw "No se pudo configurar el log estándar." }

    & $Nssm set $ServiceName AppStderr $stderr
    if ($LASTEXITCODE -ne 0) { throw "No se pudo configurar el log de errores." }

    & $Nssm set $ServiceName AppRotateFiles 1
    & $Nssm set $ServiceName AppRotateOnline 1
    & $Nssm set $ServiceName AppRotateBytes 10485760
    & $Nssm set $ServiceName AppExit Default Restart
    & $Nssm set $ServiceName AppRestartDelay 5000
    & $Nssm set $ServiceName AppKillProcessTree 1
    & $Nssm set $ServiceName Start SERVICE_AUTO_START

    if ($LASTEXITCODE -ne 0) {
        throw "No se pudo completar la configuración de recuperación e inicio automático."
    }

    & $Nssm start $ServiceName
    if ($LASTEXITCODE -ne 0) {
        throw "NSSM no pudo iniciar el worker. Revisa los logs."
    }
} catch {
    & $Nssm stop $ServiceName 2>$null | Out-Null
    & $Nssm remove $ServiceName confirm 2>$null | Out-Null
    throw
}

Start-Sleep -Seconds 3
$service = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'"

if (-not $service) {
    throw "No se encontró el servicio después de instalarlo."
}
if ($service.StartName -ne "LocalSystem") {
    Write-Warning "El servicio se instaló con identidad $($service.StartName); comprueba permisos del almacenamiento."
}

Write-Host "Servicio RDEP instalado." -ForegroundColor Green
$service | Select-Object Name, State, StartMode, StartName, PathName | Format-List
Write-Host "Log: $stdout"
Write-Host "Errores: $stderr"
