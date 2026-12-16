[CmdletBinding()]
param(
    [string]$ServiceName = "TtCWebIESSRDEP",
    [string]$BrowserRoot = ""
)

$ErrorActionPreference = "Stop"

$principal = [Security.Principal.WindowsPrincipal]::new(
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

# Obtener el Python directamente del entorno Poetry del proyecto. No se
# consulta NSSM para este dato: su salida en esta instalación está llegando
# con un valor de ruta inconsistente, aunque Poetry ya fue verificado.
Push-Location $ProjectDir
try {
    $pythonOutput = & poetry env info --executable 2>$null
    $poetryExitCode = $LASTEXITCODE
    $PythonPath = ([string]($pythonOutput -join "`n")).Trim().Trim('"')
} finally {
    Pop-Location
}

if ($poetryExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($PythonPath)) {
    throw "Poetry no pudo devolver el ejecutable Python del proyecto."
}
if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw "El Python devuelto por Poetry no existe: [$PythonPath]"
}

# El servicio web TtCWeb tiene configurado este mismo directorio de proyecto.
$AppDirectory = $ProjectDir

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

# Confirmar que el mismo Python de TtCWeb reconoce el navegador configurado.
$BrowserRootAnterior = $env:PLAYWRIGHT_BROWSERS_PATH
try {
    $env:PLAYWRIGHT_BROWSERS_PATH = $BrowserRoot
    $PlaywrightCheck = & $PythonPath -c "from playwright.sync_api import sync_playwright; import os; p=sync_playwright().start(); ruta=p.chromium.executable_path; print('Chromium reconocido por Playwright:', ruta); print(os.path.isfile(ruta)); p.stop()"
    $PlaywrightExiste = ($PlaywrightCheck | Select-Object -Last 1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $PlaywrightExiste -ne "True") {
        throw "Playwright no pudo resolver un Chromium existente con el Python de TtCWeb."
    }
} finally {
    if ($null -eq $BrowserRootAnterior) {
        Remove-Item Env:PLAYWRIGHT_BROWSERS_PATH -ErrorAction SilentlyContinue
    } else {
        $env:PLAYWRIGHT_BROWSERS_PATH = $BrowserRootAnterior
    }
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

function Invoke-NssmCommand {
    param([string[]]$Arguments)
    & $Nssm @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Falló NSSM: $($Arguments -join ' ')"
    }
}

Invoke-NssmCommand -Arguments @(
    "install", $ServiceName, $PythonPath, "manage.py iess_rdep_worker --interval 5"
)

try {
    Invoke-NssmCommand -Arguments @("set", $ServiceName, "AppDirectory", $AppDirectory)
    Invoke-NssmCommand -Arguments @("set", $ServiceName, "AppEnvironmentExtra", "PLAYWRIGHT_BROWSERS_PATH=$BrowserRoot")
    Invoke-NssmCommand -Arguments @("set", $ServiceName, "AppStdout", $stdout)
    Invoke-NssmCommand -Arguments @("set", $ServiceName, "AppStderr", $stderr)
    Invoke-NssmCommand -Arguments @("set", $ServiceName, "AppRotateFiles", "1")
    Invoke-NssmCommand -Arguments @("set", $ServiceName, "AppRotateOnline", "1")
    Invoke-NssmCommand -Arguments @("set", $ServiceName, "AppRotateBytes", "10485760")
    Invoke-NssmCommand -Arguments @("set", $ServiceName, "AppExit", "Default", "Restart")
    Invoke-NssmCommand -Arguments @("set", $ServiceName, "AppRestartDelay", "5000")
    Invoke-NssmCommand -Arguments @("set", $ServiceName, "AppKillProcessTree", "1")
    Invoke-NssmCommand -Arguments @("set", $ServiceName, "Start", "SERVICE_AUTO_START")
    Invoke-NssmCommand -Arguments @("start", $ServiceName)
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
