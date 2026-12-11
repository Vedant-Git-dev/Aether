@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul 2>&1

REM ===========================================================================
REM  Aether deploy engine (Windows 10/11) - the Render/UptimeRobot step behind
REM  the wizard.
REM
REM  The interactive setup is scripts\setup.bat, which runs the keyboard-driven
REM  wizard (src\aether\setup) and writes its answers to
REM  %USERPROFILE%\.aether-setup\answers.env and its secrets to
REM  %USERPROFILE%\.aether-setup\deployment.env. This engine takes those files and
REM  deploys non-interactively:
REM
REM    scripts\deploy.bat --answers %USERPROFILE%\.aether-setup\answers.env
REM
REM  Run it without --answers only for the legacy terminal prompts; the wizard
REM  is the supported way to answer the questions.
REM ===========================================================================

set "SCRIPT_DIR=%~dp0"
REM Capture the script path before the argument loop: SHIFT moves %0 along
REM with the arguments, so %~f0 later would name the last option, not this file.
set "SELF=%~f0"
for %%I in ("%SCRIPT_DIR%..") do set "REPO_ROOT=%%~fI"
set "TMPBASE=%TEMP%/aether-setup"
if not exist "%TMPBASE%" mkdir "%TMPBASE%" >nul 2>&1
set "HELPER=%TMPBASE%/helper-%RANDOM%%RANDOM%.ps1"
set "STATE_DIR=%USERPROFILE%/.aether-setup"
if not exist "%STATE_DIR%" mkdir "%STATE_DIR%" >nul 2>&1
set "STATE_FILE=%STATE_DIR%/deployment-state.env"
set "SECRETS_FILE=%STATE_DIR%/deployment.env"

set "DRY_RUN=0"
set "NON_INTERACTIVE=0"
set "FORCE=0"
set "ANSWERS_FILE="
set "SECRETS_INPUT="
set "DATABASE_MODE="
set "PLAN="
set "SERVICE_NAME="
set "REGION="
set "DEPLOY_SOURCE="
set "REPO_URL="
set "UPTIME_MODE="
set "ALERT_EMAIL="
set "LOCAL_COPY="
:parse_args
if "%~1"=="" goto args_done
set "_a=%~1"
if "!_a:~0,1!"=="/" set "_a=--!_a:~1!"
if /i "!_a!"=="--dry-run" (
  set "DRY_RUN=1"
  shift
  goto parse_args
)
if /i "!_a!"=="--non-interactive" (
  set "NON_INTERACTIVE=1"
  shift
  goto parse_args
)
if /i "!_a!"=="--force" (
  set "FORCE=1"
  shift
  goto parse_args
)
if /i "!_a!"=="--answers" (
  set "ANSWERS_FILE=%~2"
  set "NON_INTERACTIVE=1"
  shift
  shift
  goto parse_args
)
if /i "!_a!"=="--secrets" (
  set "SECRETS_INPUT=%~2"
  shift
  shift
  goto parse_args
)
if /i "!_a!"=="--set" (
  for /f "tokens=1* delims==" %%A in ("%~2") do (
    set "_input_name=%%A"
    set "_input_value=%%B"
    call :deployment_input
  )
  set "NON_INTERACTIVE=1"
  shift
  shift
  goto parse_args
)
if /i "!_a!"=="--state-dir" (
  set "STATE_DIR=%~2"
  set "STATE_FILE=%~2/deployment-state.env"
  set "SECRETS_FILE=%~2/deployment.env"
  shift
  shift
  goto parse_args
)
if /i "!_a!"=="--help" goto usage
if /i "!_a!"=="-h" goto usage
echo [stop] unknown option: %~1
exit /b 2

:usage
echo Aether deploy engine (Windows)
echo.
echo Deploy what the setup wizard collected. Run scripts\setup.bat first; it
echo writes the answers to %USERPROFILE%\.aether-setup\answers.env and the
echo secrets to %USERPROFILE%\.aether-setup\deployment.env, then:
echo.
echo   scripts\deploy.bat --answers %USERPROFILE%\.aether-setup\answers.env
echo.
echo Usage: deploy.bat [--dry-run] [--answers FILE] [--secrets FILE]
echo                   [--set KEY=VALUE] [--non-interactive] [--state-dir DIR]
echo                   [--force] [--help]
echo.
echo The answers file uses KEY=value lines and is the same format as setup.sh.
echo --force runs even when this machine already has setup state. Without it,
echo a second run exits without changing anything.
echo See docs/start/setup-wizard.md.
exit /b 0

:args_done
if not exist "%REPO_ROOT%/pyproject.toml" (
  echo [stop] pyproject.toml not found above %SCRIPT_DIR%
  exit /b 1
)

if not defined AETHER_SETUP_PYTHON set "AETHER_SETUP_PYTHON=python"
set "PYTHONPATH=%REPO_ROOT%\src;%PYTHONPATH%"

REM ---------------------------------------------------------------------------
REM Extract the embedded PowerShell helper and run it on the operator workstation.
REM ---------------------------------------------------------------------------
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p=$env:SELF; $s=[IO.File]::ReadAllText($p); $a=('<#PS'+'HELPER#>'); $b=('<#END'+'PS#>'); $i=$s.IndexOf($a); $j=$s.IndexOf($b); if($i -lt 0 -or $j -lt 0){exit 2}; [IO.File]::WriteAllText($env:HELPER, $s.Substring($i+$a.Length, $j-$i-$a.Length), (New-Object Text.UTF8Encoding($false)))"
if errorlevel 1 (
  echo [stop] could not extract the PowerShell helper
  exit /b 1
)
set "PS=powershell -NoProfile -ExecutionPolicy Bypass -File "%HELPER%""

if defined ANSWERS_FILE call :load_kv "%ANSWERS_FILE%"
if defined SECRETS_INPUT call :load_kv "%SECRETS_INPUT%"
if exist "%STATE_DIR%/state.env" call :load_kv "%STATE_DIR%/state.env"
if exist "%STATE_FILE%" call :load_kv "%STATE_FILE%"
if exist "%SECRETS_FILE%" call :load_kv "%SECRETS_FILE%"

REM A machine that already has setup state is not set up again by accident.
REM A dry-run is allowed because it changes nothing; everything else needs the
REM explicit --force.
if exist "%STATE_FILE%" if "%FORCE%"=="0" if "%DRY_RUN%"=="0" (
  echo [ ok ] Aether setup has already run on this machine.
  echo State: %STATE_FILE%
  echo Nothing was changed. Re-run with --force to update the deployment.
  exit /b 0
)

REM Q prefixes question-time echoes; in a non-interactive run they go to nul.
set "Q="
if "%NON_INTERACTIVE%"=="1" set "Q=>nul "

goto questions

REM Load KEY=value lines without executing them.
:load_kv
for /f "usebackq tokens=1* delims==" %%A in ("%~1") do (
  set "_input_name=%%A"
  set "_input_value=%%B"
  call :deployment_input
)
exit /b 0

:deployment_input
if /i "!_input_name!"=="DATABASE_MODE" set "DATABASE_MODE=!_input_value!"
if /i "!_input_name!"=="PLAN" set "PLAN=!_input_value!"
if /i "!_input_name!"=="SERVICE_NAME" set "SERVICE_NAME=!_input_value!"
if /i "!_input_name!"=="REGION" set "REGION=!_input_value!"
if /i "!_input_name!"=="DEPLOY_SOURCE" set "DEPLOY_SOURCE=!_input_value!"
if /i "!_input_name!"=="REPO_URL" set "REPO_URL=!_input_value!"
if /i "!_input_name!"=="UPTIME_MODE" set "UPTIME_MODE=!_input_value!"
if /i "!_input_name!"=="ALERT_EMAIL" set "ALERT_EMAIL=!_input_value!"
if /i "!_input_name!"=="LOCAL_COPY" set "LOCAL_COPY=!_input_value!"
if /i "!_input_name!"=="RENDER_API_KEY" set "RENDER_API_KEY=!_input_value!"
if /i "!_input_name!"=="UPTIME_API_KEY" set "UPTIME_API_KEY=!_input_value!"
if /i "!_input_name!"=="SERVICE_ID" set "SERVICE_ID=!_input_value!"
if /i "!_input_name!"=="SERVICE_URL" set "SERVICE_URL=!_input_value!"
if /i "!_input_name!"=="MONITOR_ID" set "MONITOR_ID=!_input_value!"
if /i "!_input_name!"=="DATABASE_URL" set "DATABASE_URL=!_input_value!"
if /i "!_input_name!"=="AETHER_SETUP_EMBEDDING_MODEL" set "AETHER_SETUP_EMBEDDING_MODEL=!_input_value!"
if /i "!_input_name!"=="AETHER_SETUP_EMBEDDING_CUSTOM_MODEL" set "AETHER_SETUP_EMBEDDING_CUSTOM_MODEL=!_input_value!"
if /i "!_input_name!"=="AETHER_EMBEDDING_CUSTOM_URL" set "AETHER_EMBEDDING_CUSTOM_URL=!_input_value!"
if /i "!_input_name!"=="AETHER_VAULT_REQUEST_SIGNING_KEY" set "AETHER_VAULT_REQUEST_SIGNING_KEY=!_input_value!"
if /i "!_input_name!"=="AETHER_VAULT_DELEGATE_ORIGIN" set "AETHER_VAULT_DELEGATE_ORIGIN=!_input_value!"
if /i "!_input_name!"=="AETHER_VAULT_DELEGATE_SIGNER" set "AETHER_VAULT_DELEGATE_SIGNER=!_input_value!"
if /i "!_input_name!"=="AETHER_VAULT_DELEGATE_RECIPIENT" set "AETHER_VAULT_DELEGATE_RECIPIENT=!_input_value!"
if /i "!_input_name!"=="AETHER_VAULT_PENDING_WAIT_SECONDS" set "AETHER_VAULT_PENDING_WAIT_SECONDS=!_input_value!"
if /i "!_input_name!"=="AETHER_VAULT_FCM_SERVICE_ACCOUNT" set "AETHER_VAULT_FCM_SERVICE_ACCOUNT=!_input_value!"
if /i "!_input_name!"=="AETHER_VAULT_INGRESS_QUOTA_BYTES" set "AETHER_VAULT_INGRESS_QUOTA_BYTES=!_input_value!"
if /i "!_input_name!"=="AETHER_VAULT_INGRESS_IDENTITY_KEY" set "AETHER_VAULT_INGRESS_IDENTITY_KEY=!_input_value!"
if /i "!_input_name!"=="TELEGRAM_BOT_TOKEN" set "TELEGRAM_BOT_TOKEN=!_input_value!"
if /i "!_input_name!"=="TELEGRAM_INGRESS_OWNERS" set "TELEGRAM_INGRESS_OWNERS=!_input_value!"
if /i "!_input_name!"=="DISCORD_BOT_TOKEN" set "DISCORD_BOT_TOKEN=!_input_value!"
if /i "!_input_name!"=="DISCORD_INGRESS_OWNERS" set "DISCORD_INGRESS_OWNERS=!_input_value!"
exit /b 0

REM ---------------------------------------------------------------------------
REM Question helpers
REM ---------------------------------------------------------------------------
:pick_fixed
set "_var=%~1"
set "_title=%~2"
set "_def=%~3"
set "_opts=%~4"
set "_cur=!%_var%!"
if not "!_cur!"=="" exit /b 0
set /a "_i=0"
for %%O in ("!_opts:|=" "!") do (
  set /a "_i+=1"
  set "_o[!_i!]=%%~O"
)
if "%NON_INTERACTIVE%"=="1" (
  call set "%_var%=%%_o[!_def!]%%"
  exit /b 0
)
echo.
echo !_title!
for /l %%i in (1,1,!_i!) do (
  if "%%i"=="!_def!" ( echo   %%i^) !_o[%%i]! ^(default^) ) else ( echo   %%i^) !_o[%%i]! )
)
set /p "_choice=Choose [!_def!]: "
if "!_choice!"=="" set "_choice=!_def!"
call set "%_var%=%%_o[!_choice!]%%"
exit /b 0

:ask_line
set "_var=%~1"
set "_q=%~2"
set "_def=%~3"
set "_cur=!%_var%!"
if not "!_cur!"=="" exit /b 0
if "%NON_INTERACTIVE%"=="1" (
  set "%_var%=!_def!"
  exit /b 0
)
set /p "_ans=!_q! [!_def!]: "
if "!_ans!"=="" set "_ans=!_def!"
set "%_var%=!_ans!"
exit /b 0

REM ---------------------------------------------------------------------------
REM The questions, in the same order as setup.sh
REM ---------------------------------------------------------------------------
:questions
%Q%echo.
%Q%echo ------------------------------------------------------------
%Q%echo Aether hosted setup
%Q%echo ------------------------------------------------------------

call :pick_fixed DATABASE_MODE "1. Database" 1 "neon|existing|render"
if /i "!DATABASE_MODE!"=="render" (
  echo [warn] Render's free Postgres expires 30 days after creation. Neon is recommended.
)

call :pick_fixed PLAN "6. Render plan" 1 "free|starter"

call :ask_line SERVICE_NAME "7a. Render service name" "aether"
set "SUBCODE=000"
if "%DRY_RUN%"=="0" if "%NON_INTERACTIVE%"=="0" for /f "usebackq delims=" %%C in (`%PS% status -Url "https://!SERVICE_NAME!.onrender.com"`) do set "SUBCODE=%%C"
if "!SUBCODE!"=="200" echo [warn] https://!SERVICE_NAME!.onrender.com already answers; Render may append a suffix.
if "!SUBCODE!"=="301" echo [warn] https://!SERVICE_NAME!.onrender.com already answers; Render may append a suffix.
if "!SUBCODE!"=="302" echo [warn] https://!SERVICE_NAME!.onrender.com already answers; Render may append a suffix.
if "!SUBCODE!"=="403" echo [warn] https://!SERVICE_NAME!.onrender.com already answers; Render may append a suffix.
if "!SUBCODE!"=="503" echo [warn] https://!SERVICE_NAME!.onrender.com already answers; Render may append a suffix.
call :pick_fixed REGION "7b. Render region" 1 "oregon|ohio|virginia|frankfurt|singapore"
%Q%echo.
%Q%echo   7c. Deploy source
%Q%echo     public - deploy the upstream repo (https://github.com/Vedant-Git-dev/Aether)
%Q%echo     fork   - deploy your own fork (required for full API automation)
call :pick_fixed DEPLOY_SOURCE "  Deploy source" 1 "public|fork"
if /i "!DEPLOY_SOURCE!"=="fork" (
  call :ask_line REPO_URL "  Your fork URL" "https://github.com/CHANGE_ME/Aether"
  %Q%echo   When Render asks, authorize the GitHub app so it can see your fork.
  %Q%echo   Dashboard: New, Blueprint, connect GitHub, pick the fork.
) else (
  set "REPO_URL=https://github.com/Vedant-Git-dev/Aether"
)

%Q%echo.
%Q%echo   8. Uptime monitoring
%Q%echo     api     - create a keyword monitor with your UptimeRobot API key
%Q%echo     email   - no API key: UptimeRobot emails a one-click confirm link
%Q%echo     manual  - print the exact steps and open the page
%Q%echo     skip    - do nothing
call :pick_fixed UPTIME_MODE "  Uptime monitoring" 1 "api|email|manual|skip"
if /i "!UPTIME_MODE!"=="api" call :ask_line ALERT_EMAIL "  Alert email address" ""
if /i "!UPTIME_MODE!"=="email" call :ask_line ALERT_EMAIL "  Alert email address" ""

call :pick_fixed LOCAL_COPY "9. Also set up a local copy for testing?" 1 "no|yes"

%Q%echo.
%Q%echo ------------------------------------------------------------
%Q%echo Choices
%Q%echo ------------------------------------------------------------
%Q%echo   database:        !DATABASE_MODE!
%Q%echo   plan:            !PLAN!
%Q%echo   service name:    !SERVICE_NAME!
%Q%echo   region:          !REGION!
%Q%echo   deploy source:   !DEPLOY_SOURCE! (!REPO_URL!)
%Q%echo   uptime:          !UPTIME_MODE!
%Q%echo   local copy:      !LOCAL_COPY!
if "%NON_INTERACTIVE%"=="0" if "%DRY_RUN%"=="0" (
  set /p "_go=Proceed? [Y/n]: "
  if /i "!_go!"=="n" ( echo [stop] nothing was changed & exit /b 1 )
)
goto credentials

REM ---------------------------------------------------------------------------
REM Credentials (hidden input via PowerShell)
REM ---------------------------------------------------------------------------
:ask_secret
set "_var=%~1"
set "_q=%~2"
set "_cur=!%_var%!"
if not "!_cur!"=="" (
  if "%NON_INTERACTIVE%"=="0" echo [ok] already set
  exit /b 0
)
if "%NON_INTERACTIVE%"=="1" (
  echo [warn] no value supplied for %_var% ^(non-interactive^)
  exit /b 0
)
for /f "usebackq delims=" %%V in (`%PS% hidden "!_q!"`) do set "%_var%=%%V"
exit /b 0

:open_url
if "%DRY_RUN%"=="1" ( echo   [dry-run] would open: %~1 & exit /b 0 )
if "%NON_INTERACTIVE%"=="1" exit /b 0
start "" "%~1"
exit /b 0

:credentials
%Q%echo.
%Q%echo ------------------------------------------------------------
%Q%echo Credentials
%Q%echo ------------------------------------------------------------
%Q%echo.
%Q%echo A Render account is required. If you do not have one, create it first:
%Q%echo   https://dashboard.render.com/register
%Q%echo   Render dashboard: https://dashboard.render.com
%Q%echo.
%Q%echo A Render API key lets this script create and configure everything.
%Q%echo Without one, a Blueprint and dashboard walkthrough are used.
call :open_url "https://dashboard.render.com/u/settings#api-keys"
%Q%echo Dashboard, top right, Account Settings, API Keys, Create API Key.
call :ask_secret RENDER_API_KEY "Render API key (Enter to skip and use the dashboard)"
if not "!RENDER_API_KEY!"=="" if "%NON_INTERACTIVE%"=="0" echo   Render API key set.

if /i "!DATABASE_MODE!"=="neon" (
  %Q%echo.
  %Q%echo Neon free Postgres: create a project at https://console.neon.tech
  %Q%echo Copy the connection string and keep sslmode=require.
  call :open_url "https://console.neon.tech"
  call :ask_secret DATABASE_URL "Paste the Neon connection string"
)
if /i "!DATABASE_MODE!"=="existing" call :ask_secret DATABASE_URL "Paste your Postgres connection string"
if /i "!DATABASE_MODE!"=="render" (
  %Q%echo Create it in the dashboard: New, Postgres. Copy the External Connection String.
  call :open_url "https://dashboard.render.com/new/database"
  call :ask_secret DATABASE_URL "Paste the Render Postgres external connection string"
)

call :ask_secret AETHER_VAULT_REQUEST_SIGNING_KEY "Vault request signing key from your operator workstation"
if /i "!UPTIME_MODE!"=="api" (
  call :open_url "https://dashboard.uptimerobot.com/integrations"
  call :ask_secret UPTIME_API_KEY "UptimeRobot API key"
)

:run_env
%PS% run -StateDir "%STATE_DIR%" -DryRun %DRY_RUN%
set "RC=!errorlevel!"
del /q "%HELPER%" >nul 2>&1
exit /b !RC!

<#PSHELPER#>
$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

$AllArgs = @($args)
function Get-Arg([string]$name, $default = $null) {
  for ($i = 0; $i -lt $AllArgs.Count; $i++) {
    if ($AllArgs[$i] -eq $name) { if ($i + 1 -lt $AllArgs.Count) { return $AllArgs[$i + 1] } }
  }
  return $default
}

$Command = if ($args.Count -gt 0) { $args[0] } else { "" }
$StateDir = Get-Arg "-StateDir" (Join-Path $env:USERPROFILE ".aether-setup")
$DryRun = (Get-Arg "-DryRun" "0") -eq "1"

function Write-Kv([string]$path, [hashtable]$data) {
  $dir = Split-Path -Parent $path
  if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
  $lines = foreach ($k in ($data.Keys | Sort-Object)) { "$k=$($data[$k])" }
  [IO.File]::WriteAllLines($path, [string[]]$lines, (New-Object Text.UTF8Encoding($false)))
}

function Invoke-Run {
  if (-not $DryRun) { [IO.Directory]::CreateDirectory($StateDir) | Out-Null }
  function G([string]$k, [string]$d = "") {
    $value = [Environment]::GetEnvironmentVariable($k)
    if ($value) { return $value }
    return $d
  }
  function Out([string]$s) { Write-Host $s }
  function Hr { Write-Host "------------------------------------------------------------" }

  $plan = G "PLAN" "free"
  $region = G "REGION" "oregon"
  $name = G "SERVICE_NAME" "aether"
  $repo = G "REPO_URL" "https://github.com/Vedant-Git-dev/Aether"
  $repo = $repo -replace '^git@github.com:', 'https://github.com/' -replace '\.git$', ''
  $uptimeMode = G "UPTIME_MODE" "skip"
  $email = G "ALERT_EMAIL"
  $dry = $DryRun
  $renderKey = G "RENDER_API_KEY"
  $savedSid = G "SERVICE_ID"
  if ($env:AETHER_UPGRADE_SERVICE -and ($savedSid -ne $env:AETHER_UPGRADE_SERVICE -or -not $renderKey)) {
    throw "Could not identify the saved Render service for upgrade."
  }
  $urKey = G "UPTIME_API_KEY"
  if (-not (G "AETHER_VAULT_REQUEST_SIGNING_KEY") -and -not $dry) { throw "AETHER_VAULT_REQUEST_SIGNING_KEY is required." }
  if (-not (G "DATABASE_URL") -and -not $dry) { throw "DATABASE_URL is required." }
  $bootstrap = @("DATABASE_URL", "AETHER_VAULT_REQUEST_SIGNING_KEY", "AETHER_VAULT_PENDING_WAIT_SECONDS", "AETHER_VAULT_FCM_SERVICE_ACCOUNT", "AETHER_VAULT_INGRESS_QUOTA_BYTES", "AETHER_VAULT_INGRESS_IDENTITY_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_INGRESS_OWNERS", "DISCORD_BOT_TOKEN", "DISCORD_INGRESS_OWNERS")
  $embeddingModel = G "AETHER_SETUP_EMBEDDING_MODEL"
  if ($embeddingModel -and $embeddingModel -notin @("off", "custom", "gemini-embedding-001", "gemini-embedding-2", "openai/text-embedding-3-small", "openai/text-embedding-3-large")) {
    throw "Choose an embedding model, custom, or off."
  }
  $delegatePins = @("AETHER_VAULT_DELEGATE_ORIGIN", "AETHER_VAULT_DELEGATE_SIGNER", "AETHER_VAULT_DELEGATE_RECIPIENT")
  $bootstrap += $delegatePins
  $envp = [ordered]@{}
  foreach ($key in $bootstrap) {
    if (G $key) { $envp[$key] = G $key }
  }

  if ($embeddingModel) { $envp["AETHER_SETUP_EMBEDDING_MODEL"] = $embeddingModel }

  if ($embeddingModel -eq "custom") {
    $embeddingCustomModel = G "AETHER_SETUP_EMBEDDING_CUSTOM_MODEL"
    if ($embeddingCustomModel -notmatch '^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,159}$') {
      throw "Enter the other embedding model name."
    }
    $envp["AETHER_SETUP_EMBEDDING_CUSTOM_MODEL"] = $embeddingCustomModel
    if (G "AETHER_EMBEDDING_CUSTOM_URL") {
      $envp["AETHER_EMBEDDING_CUSTOM_URL"] = G "AETHER_EMBEDDING_CUSTOM_URL"
    }
  }

  function OpenUrl([string]$u) {
    if ($dry) { Out "  [dry-run] would open: $u"; return }
    Out "  Opening: $u"
    if ((G "NON_INTERACTIVE") -eq "1") { return }
    try { Start-Process $u | Out-Null } catch { Out "  open this link: $u" }
  }

  $sid = ""; $url = ""; $depId = ""

  function Api([string]$method, [string]$path, $body = $null) {
    $headers = @{ Authorization = "Bearer $renderKey"; Accept = "application/json" }
    $base = if ($env:AETHER_RENDER_API) { $env:AETHER_RENDER_API.TrimEnd("/") } else { "https://api.render.com/v1" }
    $uri = "$base$path"
    if ($null -ne $body) {
      return Invoke-RestMethod -Method $method -Uri $uri -Headers $headers -ContentType "application/json" -Body $body
    }
    return Invoke-RestMethod -Method $method -Uri $uri -Headers $headers
  }

  if ($renderKey) {
    Out "Using the Render API (own fork detected)."
    $owner = "tea-dryrun"
    if (-not $dry) {
      $owners = @(Api "GET" "/owners?limit=1")
      $owner = $owners[0].owner.id
      if (-not $owner) { $owner = $owners[0].id }
      if ($savedSid) {
        try { $e0 = Api "GET" "/services/$savedSid"; if ($e0.id) { $sid = $e0.id } } catch { }
      }
      if ($env:AETHER_UPGRADE_SERVICE -and $sid -ne $env:AETHER_UPGRADE_SERVICE) {
        throw "Could not access the saved Render service."
      }
      if (-not $sid) {
        $list = @(Api "GET" ("/services?name=" + [uri]::EscapeDataString($name) + "&limit=20"))
        foreach ($row in $list) { if ($row.service.name -eq $name) { $sid = $row.service.id } }
      }
    }

    if ($sid) {
      Out "Found existing service $sid (updating, not creating)."
      if (-not $dry) {
        & $env:AETHER_SETUP_PYTHON -m aether.setup.deploy $sid
        if ($LASTEXITCODE -ne 0) { throw "Existing service needs operator review. Follow DEPLOYMENT.md before updating." }
        $svc = Api "GET" "/services/$sid"
        $url = $svc.serviceDetails.url
        foreach ($k in $envp.Keys) {
          Api "PUT" "/services/$sid/env-vars/$k" (@{ value = $envp[$k] } | ConvertTo-Json) | Out-Null
        }
        $dep = Api "POST" "/services/$sid/deploys" (@{ clearCache = "clear" } | ConvertTo-Json)
        $depId = $dep.id
      } else {
        $url = "https://$name.onrender.com"
      }
    } else {
      $sd = [ordered]@{
        runtime = "docker"; plan = $plan; region = $region; healthCheckPath = "/healthz"
        envSpecificDetails = [ordered]@{ dockerfilePath = "./Dockerfile"; dockerContext = "." }
      }
      $arr = @()
      foreach ($k in $envp.Keys) { $arr += @{ key = $k; value = $envp[$k] } }
      if ($dry) {
        Out "  [dry-run] would POST /services to create '$name' on plan '$plan' in $region"
        $sid = "srv-dryrun"
        $url = "https://$name.onrender.com"
      } else {
        $payload = @{ type = "web_service"; name = $name; ownerId = $owner; repo = $repo; autoDeploy = "yes"; envVars = $arr; serviceDetails = $sd } | ConvertTo-Json -Depth 12
        Out "Creating Render service '$name'..."
        try {
          $resp = Api "POST" "/services" $payload
          $sid = $resp.service.id
          if (-not $sid) { throw "Missing service ID." }
          Write-Kv (Join-Path $StateDir "deployment-state.env") @{ SERVICE_ID = $sid }
          OpenUrl "https://dashboard.render.com/web/$sid"
        } catch {
          throw "Service creation failed. Check the Render dashboard."
        }
        $svc = Api "GET" "/services/$sid"
        $url = $svc.serviceDetails.url
        if (-not $url) { $url = "https://$name.onrender.com" }
        Api "PUT" "/services/$sid/env-vars/AETHER_PUBLIC_URL" (@{ value = $url } | ConvertTo-Json) | Out-Null
      }
    }

    if (-not $dry) {
      Out "Waiting for the deploy (the first build takes a few minutes)..."
      $status = ""; $tries = 0
      while ($tries -lt 120) {
        try {
          if ($depId) { $d = Api "GET" "/services/$sid/deploys/$depId"; $status = $d.status }
          else { $d = @(Api "GET" "/services/$sid/deploys?limit=1")[0]; $status = $d.deploy.status }
        } catch { $status = "" }
        if ($status -eq "live") { break }
        if ($status -in @("build_failed", "update_failed", "pre_deploy_failed", "canceled", "deactivated")) { break }
        if ($status -in @("created", "build_in_progress", "update_in_progress", "pre_deploy_in_progress")) { Out "  ... $status" }
        Start-Sleep -Seconds 10
        $tries++
      }
      if ($status -eq "live") { Out "[ ok ] deploy is live" }
      else {
        Out "  Build log: https://dashboard.render.com/web/$sid/deploys"
        throw "Deployment failed or timed out."
      }
    }
  } else {
    Out "[warn] No Render API key: creating the service with a Blueprint."
    $required = @("DATABASE_URL", "AETHER_VAULT_REQUEST_SIGNING_KEY")
    if (G "AETHER_VAULT_DELEGATE_ORIGIN") { $required += $delegatePins }
    $y = @()
    $y += "# Generated by scripts/setup.bat for Aether. No secrets live here."
    $y += "services:"
    $y += "  - type: web"
    $y += "    name: $name"
    $y += "    runtime: docker"
    $y += "    plan: $plan"
    $y += "    region: $region"
    $y += "    dockerfilePath: ./Dockerfile"
    $y += "    dockerContext: ."
    $y += "    healthCheckPath: /healthz"
    $y += "    envVars:"
    foreach ($k in $required) {
      $y += "      - key: $k"
      $y += "        sync: false"
    }
    if ($embeddingModel) {
      $y += "      - key: AETHER_SETUP_EMBEDDING_MODEL"
      $y += "        value: '$embeddingModel'"
    }
    if ($embeddingModel -eq "custom") {
      $y += "      - key: AETHER_SETUP_EMBEDDING_CUSTOM_MODEL"
      $y += "        value: '$embeddingCustomModel'"
      $y += "      - key: AETHER_EMBEDDING_CUSTOM_URL"
      $y += "        sync: false"
    }
    $y += "      - key: AETHER_PUBLIC_URL"
    $y += "        fromService:"
    $y += "          name: $name"
    $y += "          type: web"
    $y += "          envVarKey: RENDER_EXTERNAL_URL"
    $bp = Join-Path $StateDir "render.yaml"
    if ($dry) {
      Out "  [dry-run] would write a bootstrap-only Render blueprint"
    } else {
      [IO.File]::WriteAllLines($bp, $y, (New-Object Text.UTF8Encoding($false)))
      Out "[ ok ] Blueprint written to $bp"
    }
    Out "  1. Push $bp as render.yaml to the repo ($repo)."
    Out "  2. Open https://dashboard.render.com/blueprints and connect it."
    Out "  3. Render prompts only for the variables this plan uses."
    OpenUrl "https://dashboard.render.com/blueprints"
    $url = "https://$name.onrender.com"
  }

  function Solve-Pow([string]$nonce, [int]$difficulty) {
    $counter = 0
    $sha = [Security.Cryptography.SHA256]::Create()
    while ($true) {
      $h = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes("$nonce|$counter"))
      $z = 0
      foreach ($b in $h) {
        if ($b -eq 0) { $z += 8 } else { $z += 8 - [Convert]::ToString($b, 2).Length; break }
      }
      if ($z -ge $difficulty) { return $counter }
      $counter++
    }
  }

  function Ur([string]$endpoint, [hashtable]$params) {
    $params["api_key"] = $urKey
    $params["format"] = "json"
    return Invoke-RestMethod -Method Post -Uri "https://api.uptimerobot.com/v2/$endpoint" -Body $params
  }

  $target = "$url/healthz"
  $monitorId = ""
  Out ""
  Hr
  Out "Uptime monitoring"
  Hr
  switch ($uptimeMode) {
    "api" {
      if (-not $urKey) { Out "[warn] no UptimeRobot API key; skipping."; break }
      Out "  Alerts go to the email on your UptimeRobot account; make sure it is the address you want."
      if ($dry) { Out "  [dry-run] would create or update an UptimeRobot keyword monitor on $target"; break }
      try {
        $mons = @((Ur "getMonitors" @{ limit = 50 }).monitors)
        $found = $mons | Where-Object { $_.url -eq $target } | Select-Object -First 1
        if ($found) {
          $monitorId = $found.id
          Out "  Updating existing monitor $monitorId"
          Ur "editMonitor" @{ id = $monitorId; friendly_name = "aether $name"; url = $target; interval = 300 } | Out-Null
        } else {
          Out "  Creating keyword monitor on $target"
          $r = Ur "newMonitor" @{ friendly_name = "aether $name"; url = $target; type = 2; keyword_type = 1; keyword_value = "ok"; interval = 300 }
          $monitorId = $r.monitor.id
        }
        Out "[ ok ] monitor ready (id $monitorId)"
      } catch { Out "[warn] UptimeRobot: $($_.Exception.Message)" }
    }
    "email" {
      if ($env:AETHER_SETUP_MANAGES_UPTIME_EMAIL -eq "1") { break }
      if ($dry) { Out "  [dry-run] would submit the no-API-key monitor request"; break }
      $chUrl = "https://api.uptimerobot.com/agentic/agent-monitor/challenge?email=" + [uri]::EscapeDataString($email) + "&url=" + [uri]::EscapeDataString($target)
      try {
        $ch = Invoke-RestMethod -Uri $chUrl -TimeoutSec 30
        $counter = Solve-Pow $ch.nonce ([int]$ch.difficulty)
        $body = @{ email = $email; url = $target; nonce = $ch.nonce; timestamp = $ch.timestamp; counter = $counter; signature = $ch.signature } | ConvertTo-Json
        Invoke-RestMethod -Method Post -Uri "https://api.uptimerobot.com/agentic/agent-monitor" -ContentType "application/json" -Body $body -TimeoutSec 30 | Out-Null
        Out "[ ok ] request accepted; check $email for the activation link"
      } catch {
        Out "[warn] $($_.Exception.Message); opening the browser flow"
        OpenUrl ("https://uptimerobot.com/quick-start?url=" + [uri]::EscapeDataString($target) + "&email=" + [uri]::EscapeDataString($email))
      }
      Out "  Click Activate in the UptimeRobot email (the link expires in 24h)."
    }
    "manual" {
      Out "  Manual monitoring steps:"
      Out "    1. Open https://uptimerobot.com and create a free account."
      Out "    2. New Monitor, type Keyword."
      Out "    3. URL: $target"
      Out "    4. Keyword type: exists; keyword: ok"
      Out "    5. Interval: 5 minutes."
      Out "    6. Save. The 5-minute check keeps the free instance from spinning down."
      OpenUrl "https://dashboard.uptimerobot.com/integrations"
    }
    default { Out "  Uptime monitoring skipped at your request." }
  }

  Out ""
  Hr
  Out "Verification"
  Hr
  if (-not $dry) {
    $healthy = $false
    for ($i = 0; $i -lt 40; $i++) {
      try {
        $r = Invoke-WebRequest -UseBasicParsing "$url/healthz" -TimeoutSec 25
        if ($r.Content -match '"ok"\s*:\s*true') { $healthy = $true; break }
      } catch { }
      Start-Sleep -Seconds 10
    }
    if (-not $healthy) { throw "Health check did not return ok in time." }
    Out '[ ok ] healthz returned {"ok":true}'

    if ($sid -and $renderKey) {
      try {
        $evtxt = (Api "GET" "/services/$sid/events?limit=40" | Out-String)
        if ($evtxt -match 'database ready' -or $evtxt -match 'migrations applied') {
          Out "[ ok ] migrations ran (the boot log shows the database ready line)"
        } else {
          Out "  Migrations run on boot; confirm in the Render logs: https://dashboard.render.com/web/$sid/logs"
        }
      } catch { }
    }

    try {
      $p = Invoke-WebRequest -UseBasicParsing "$url/" -TimeoutSec 25
      Out "[ ok ] panel is served (HTTP $($p.StatusCode))"
    } catch {
      $code = 0
      try { $code = $_.Exception.Response.StatusCode.value__ } catch { }
      if ($code -eq 503) { Out "[warn] panel build is missing (HTTP 503); the npm build step likely failed" }
      else { Out "[warn] panel returned HTTP $code" }
    }

    if ($monitorId -and $urKey) {
      try {
        $st = ((Ur "getMonitors" @{ monitors = $monitorId }).monitors | Select-Object -First 1).status
        if ($st -eq 2) { Out "[ ok ] monitor reports UP" }
        elseif ($st -in @(8, 9)) { Out "[warn] monitor reports DOWN; the service may still be starting" }
        else { Out "  Monitor created; its first check (up to 5 minutes) is pending." }
      } catch { }
    }
  } else {
    Out "  [dry-run] would verify healthz, the panel, migrations, and the monitor"
  }

  Out "Panel: $url"
  Out "Health: $url/healthz"
  Out "Enroll the phone and approve panel sign-in there."
  Out "Configure processors in the paired panel."

  if (-not $dry) {
    Write-Kv (Join-Path $StateDir "deployment-state.env") @{ SERVICE_ID = $sid; SERVICE_URL = $url; MONITOR_ID = $monitorId }
  }
}
switch ($Command) {
  "hidden" {
    $p = if ($AllArgs.Count -gt 1) { $AllArgs[1] } else { "Secret" }
    $sec = Read-Host -Prompt $p -AsSecureString
    $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try { [Runtime.InteropServices.Marshal]::PtrToStringBSTR($b) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }
    exit 0
  }
  "status" {
    $u = Get-Arg "-Url" ""
    try {
      $r = Invoke-WebRequest -Method Head -UseBasicParsing -Uri $u -TimeoutSec 8
      [Console]::Out.WriteLine([int]$r.StatusCode)
    } catch {
      $code = 0
      try { $code = [int]$_.Exception.Response.StatusCode } catch { }
      if ($code -gt 0) { [Console]::Out.WriteLine($code) } else { [Console]::Out.WriteLine("000") }
    }
    exit 0
  }
  "run" {
    try { Invoke-Run; exit 0 } catch {
      Write-Host "[stop] Deployment failed. Check the Render dashboard and DEPLOYMENT.md."
      exit 1
    }
  }
  default {
    Write-Output "unknown helper command: $Command"
    exit 2
  }
}

<#ENDPS#>
