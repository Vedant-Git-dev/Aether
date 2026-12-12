# Windows release installer, checkout wizard, and Render deployment.
& {
    $ErrorActionPreference = 'Stop'
    function Invoke-AetherTool($executable) {
        & $executable @args
        if ($LASTEXITCODE -ne 0) { throw "$executable failed with exit code $LASTEXITCODE." }
    }

    function Read-Kv([string]$path) {
      $h = @{}
      if (Test-Path -LiteralPath $path) {
        foreach ($line in Get-Content -Encoding UTF8 -LiteralPath $path) {
          if ($line -match '^\s*#' -or $line -notmatch '=') { continue }
          $i = $line.IndexOf('=')
          $k = $line.Substring(0, $i).Trim()
          $v = $line.Substring($i + 1)
          if ($k -match '^[A-Za-z_][A-Za-z0-9_]*$') { $h[$k] = $v }
        }
      }
      return $h
    }

    function Write-Utf8Lines([string]$path, [object[]]$lines) {
      [IO.File]::WriteAllLines($path, $lines, (New-Object Text.UTF8Encoding($false)))
    }

    function Protect-OwnerOnly([string]$path) {
      # Restrict a secrets file to the current user. Uses the resolved identity,
      # not the bare USERNAME, so the grant cannot silently fail and leave the
      # file with no access control entry.
      try {
        $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
        $acl = Get-Acl -LiteralPath $path
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule($me, "FullControl", "Allow")
        $acl.AddAccessRule($rule)
        $acl.SetAccessRuleProtection($true, $false)
        Set-Acl -LiteralPath $path -AclObject $acl
      } catch {
        Write-Warning "Check file permissions. Could not restrict access to $path."
      }
    }

    function Write-Kv([string]$path, [hashtable]$data) {
      $dir = Split-Path -Parent $path
      if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
      $existing = Read-Kv $path
      if ($null -eq $existing) { $existing = @{} }
      foreach ($k in $data.Keys) { $existing[$k] = $data[$k] }
      $lines = foreach ($k in ($existing.Keys | Sort-Object)) { "$k=$($existing[$k])" }
      Write-Utf8Lines $path $lines
    }

    function Invoke-AetherRender([string]$Answers, [string]$StateDir, [bool]$dry) {
      if (!(Test-Path -LiteralPath $Answers -PathType Leaf)) { throw 'Missing setup answers.' }
      $e = Read-Kv $Answers
      foreach ($file in 'state.env','secrets.env') {
        $values = Read-Kv (Join-Path $StateDir $file)
        foreach ($key in $values.Keys) { $e[$key] = $values[$key] }
      }
      if (!$dry -and (!$e.AETHER_TOKEN -or !$e.AETHER_ENCRYPTION_KEY)) { throw 'Missing setup secrets.' }
      function G([string]$k, [string]$d = "") { if ($e.ContainsKey($k) -and $e[$k]) { return $e[$k] } return $d }
      function HasList([string]$csv, [string]$needle) {
        $x = "," + ($csv -replace '\s', '') + ","
        return $x.ToLower().Contains("," + $needle.ToLower() + ",")
      }
      function Out([string]$s) { Write-Host $s }
      function Hr { Write-Host "------------------------------------------------------------" }

      $services = G "SERVICES"
      $apps = G "APPS"
      $channels = G "CHANNELS"
      $plan = G "PLAN" "free"
      $region = G "REGION" "oregon"
      $name = G "SERVICE_NAME" "aether"
      $uptimeMode = G "UPTIME_MODE" "skip"
      $email = G "ALERT_EMAIL"
      $token = G "AETHER_TOKEN"
      $enc = G "AETHER_ENCRYPTION_KEY"
      $db = G "DATABASE_URL"
      if (-not $db -and -not $dry) {
        throw "DATABASE_URL is required."
      }
      $tokKey = G "TOKEN_ENC_KEY"
      $tokKeyId = G "TOKEN_ENC_KEY_ID"
      $renderKey = G "RENDER_API_KEY"
      $savedSid = G "SERVICE_ID"
      $urKey = G "UPTIME_API_KEY"

      $wb = G "WORKBENCH_PROVIDER" "none"
      $needsPublic = ($apps -ne "") -or ($wb -eq "github_actions")

      $configPath = Join-Path $StateDir 'config.generated.yaml'
      $b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($configPath))

      $envp = [ordered]@{}
      if ($db) { $envp["DATABASE_URL"] = $db }
      if ($enc) { $envp["AETHER_ENCRYPTION_KEY"] = $enc }
      if ($token) { $envp["AETHER_TOKEN"] = $token }
      if ($b64) { $envp["AETHER_CONFIG_B64"] = $b64 }
      $envp["PYTHON_VERSION"] = "3.12.11"
      $envp["NODE_VERSION"] = "22.12.0"
      switch (G "LLM_PROVIDER") {
        "anthropic" { if (G "ANTHROPIC_KEY") { $envp["ANTHROPIC_API_KEY"] = G "ANTHROPIC_KEY" } }
        "openai" { if (G "OPENAI_KEY") { $envp["OPENAI_API_KEY"] = G "OPENAI_KEY" } }
        "gemini" { if (G "GEMINI_KEY") { $envp["GEMINI_API_KEY"] = G "GEMINI_KEY" } }
        "groq" { if (G "GROQ_KEY") { $envp["GROQ_API_KEY"] = G "GROQ_KEY" } }
        "nvidia" { if (G "NVIDIA_KEY") { $envp["NVIDIA_API_KEY"] = G "NVIDIA_KEY" } }
      }
      if (HasList $services "web search") { if (G "TAVILY_KEY") { $envp["TAVILY_API_KEY"] = G "TAVILY_KEY" } }
      if (HasList $services "voice-note transcription") { if (G "GROQ_KEY") { $envp["GROQ_API_KEY"] = G "GROQ_KEY" } }
      if (G "GEMINI_KEY") { $envp["GEMINI_API_KEY"] = G "GEMINI_KEY" }
      if (HasList $services "background jobs") {
        if ($wb -eq "modal") {
          if (G "MODAL_TOKEN_ID") { $envp["MODAL_TOKEN_ID"] = G "MODAL_TOKEN_ID" }
          if (G "MODAL_TOKEN_SECRET") { $envp["MODAL_TOKEN_SECRET"] = G "MODAL_TOKEN_SECRET" }
        } elseif ($wb -eq "vercel") {
          if (G "VERCEL_TOKEN") { $envp["VERCEL_TOKEN"] = G "VERCEL_TOKEN" }
        }
      }
      if ($tokKey) { $envp["AETHER_TOKEN_ENCRYPTION_KEY"] = $tokKey }
      if ($tokKeyId) { $envp["AETHER_TOKEN_ENCRYPTION_KEY_ID"] = $tokKeyId }
      foreach ($pair in @(@("TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN"), @("DISCORD_BOT_TOKEN", "DISCORD_TOKEN"),
                         @("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_ID"), @("GOOGLE_CLIENT_SECRET", "GOOGLE_CLIENT_SECRET"),
                         @("GOOGLE_PICKER_API_KEY", "GOOGLE_PICKER_KEY"), @("GOOGLE_PICKER_APP_ID", "GOOGLE_PICKER_APP_ID"),
                         @("GITHUB_CLIENT_ID", "GITHUB_CLIENT_ID"), @("GITHUB_CLIENT_SECRET", "GITHUB_CLIENT_SECRET"),
                         @("LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_ID"), @("LINKEDIN_CLIENT_SECRET", "LINKEDIN_CLIENT_SECRET"))) {
        $v = G $pair[1]
        if ($v) { $envp[$pair[0]] = $v }
      }

      function OpenUrl([string]$u) {
        if ($dry) { Out "  [dry-run] would open: $u"; return }
        Out "  Open $u"
      }

      $buildCmd = 'if [ -n "$AETHER_CONFIG_B64" ]; then printf %s "$AETHER_CONFIG_B64" | base64 -d > config.yaml; fi; cd webapp && npm ci && npm run build && cd .. && pip install .'
      $sid = ""; $url = ""; $depId = ""

      function Api([string]$method, [string]$path, $body = $null) {
        $headers = @{ Authorization = "Bearer $renderKey"; Accept = "application/json" }
        $uri = "https://api.render.com/v1$path"
        if ($null -ne $body) {
          return Invoke-RestMethod -Method $method -Uri $uri -Headers $headers -ContentType "application/json" -Body $body
        }
        return Invoke-RestMethod -Method $method -Uri $uri -Headers $headers
      }

      if (-not $dry -and -not $renderKey) { throw "A Render API key is required." }
      $repo = "https://github.com/Vedant-Git-dev/Aether"
      Out "Using the Render API."
      $owner = "tea-dryrun"
      if (-not $dry) {
        $owners = @(Api "GET" "/owners?limit=1")
        $owner = $owners[0].owner.id
        if (-not $owner) { $owner = $owners[0].id }
        if ($savedSid) {
          try { $e0 = Api "GET" "/services/$savedSid"; if ($e0.id) { $sid = $e0.id } } catch { }
        }
        if (-not $sid) {
          $list = @(Api "GET" ("/services?name=" + [uri]::EscapeDataString($name) + "&limit=20"))
          foreach ($row in $list) { if ($row.service.name -eq $name) { $sid = $row.service.id } }
        }
      }

      if ($sid) {
        Out "Found existing service $sid (updating, not creating)."
        if (-not $dry) {
          $svc = Api "GET" "/services/$sid"
          if (($svc.repo -replace '\.git/?$|/$', '') -ne $repo) {
            throw "Check the existing Render service settings and rerun the installer."
          }
          $cur = Api "GET" "/services/$sid/env-vars/AETHER_ENCRYPTION_KEY"
          if (!$cur.value) { throw "Cannot verify the existing encryption key. No settings were changed." }
          if ($cur.value -ne $enc) {
            Out "[warn] Keeping the deployed encryption key so existing data stays readable."
            $enc = $cur.value
            $envp["AETHER_ENCRYPTION_KEY"] = $enc
          }
          Api "PATCH" "/services/$sid" (@{ autoDeployTrigger = "off" } | ConvertTo-Json) | Out-Null
          $url = $svc.serviceDetails.url
          foreach ($k in $envp.Keys) {
            Api "PUT" "/services/$sid/env-vars/$k" (@{ value = $envp[$k] } | ConvertTo-Json) | Out-Null
          }
          $dep = Api "POST" "/services/$sid/deploys" (@{ clearCache = "do_not_clear" } | ConvertTo-Json)
          $depId = $dep.id
        } else {
          $url = "https://$name.onrender.com"
        }
      } else {
        $sd = [ordered]@{
          runtime = "python"; plan = $plan; region = $region; healthCheckPath = "/healthz"
          envSpecificDetails = [ordered]@{ buildCommand = $buildCmd; startCommand = "aether" }
        }
        $arr = @()
        foreach ($k in $envp.Keys) { $arr += @{ key = $k; value = $envp[$k] } }
        if ($plan -ne "free") {
          $sd["disk"] = @{ name = "workspace"; mountPath = "/opt/render/project/src/aether-workspace"; sizeGB = 1 }
        }
        if ($dry) {
          Out "  [dry-run] would POST /services to create '$name' on plan '$plan' in $region"
          $sid = "srv-dryrun"
          $url = "https://$name.onrender.com"
        } else {
          $payload = @{ type = "web_service"; name = $name; ownerId = $owner; repo = $repo; autoDeployTrigger = "off"; envVars = $arr; serviceDetails = $sd } | ConvertTo-Json -Depth 12
          Out "Creating Render service '$name'..."
          try {
            $resp = Api "POST" "/services" $payload
            $sid = $resp.service.id
            OpenUrl "https://dashboard.render.com/web/$sid"
          } catch {
            throw "Render service creation failed: $($_.Exception.Message)"
          }
          $svc = Api "GET" "/services/$sid"
          $url = $svc.serviceDetails.url
          if (-not $url) { $url = "https://$name.onrender.com" }
          Api "PUT" "/services/$sid/env-vars/AETHER_PUBLIC_URL" (@{ value = $url } | ConvertTo-Json) | Out-Null
          if ($needsPublic) {
            $dep = Api "POST" "/services/$sid/deploys" (@{ clearCache = "do_not_clear" } | ConvertTo-Json)
            $depId = $dep.id
          } else {
            $first = @(Api "GET" "/services/$sid/deploys?limit=1")
            if ($first.Count -and $first[0].deploy.id) {
              $depId = $first[0].deploy.id
            } else {
              $dep = Api "POST" "/services/$sid/deploys" (@{ clearCache = "do_not_clear" } | ConvertTo-Json)
              $depId = $dep.id
            }
          }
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
          if ($status) { Out "  ... $status" }
          Start-Sleep -Seconds 10
          $tries++
        }
        if ($status -eq "live") { Out "[ ok ] deploy is live" }
        else {
          Out "[warn] deploy ended with status: $status"
          try { (Api "GET" "/services/$sid/events?limit=30") | ForEach-Object { if ($_.event) { Out ("  " + $_.event) } } } catch { }
          throw "Render deployment failed. See https://dashboard.render.com/web/$sid/deploys."
        }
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

      # OAuth redirect URIs (the code path is /api/oauth/<provider>/callback)
      if ($apps) {
        Out ""
        Out "OAuth redirect URIs to register:"
        if ($apps -match 'gmail|calendar|drive|docs') {
          Out "  Google:   $url/api/oauth/google/callback"
          Out "  Origin:   $url  (authorized JavaScript origin for the Drive picker)"
          OpenUrl "https://console.cloud.google.com/apis/credentials"
        }
        if ($apps -match 'github') {
          Out "  GitHub:   $url/api/oauth/github/callback"
          OpenUrl "https://github.com/settings/developers"
        }
        if ($apps -match 'linkedin') {
          Out "  LinkedIn: $url/api/oauth/linkedin/callback"
          OpenUrl "https://www.linkedin.com/developers/apps"
        }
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
        if ($healthy) { Out '[ ok ] healthz returned {"ok":true}' } else { Out "[warn] healthz did not return ok in time" }

        if ($sid -and $renderKey) {
          try {
            $evtxt = (Api "GET" "/services/$sid/events?limit=40" | Out-String)
            if ($evtxt -match 'database ready' -or $evtxt -match 'migrations applied') {
              Out "[ ok ] migrations ran (the boot log shows the database ready line)"
            } else {
              Out "  Migrations run on boot; confirm in the Render logs: https://dashboard.render.com/web/$sid/logs"
            }
            if (-not $healthy -and $evtxt -match 'DATABASE_URL is not set') {
              Out "[warn] The app is failing because DATABASE_URL is not set on the Render service."
              Out "  Fix: Render Dashboard, the service, Environment: add DATABASE_URL,"
              Out "  AETHER_ENCRYPTION_KEY, AETHER_TOKEN, AETHER_CONFIG_B64, PYTHON_VERSION, and NODE_VERSION."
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

        try {
          Invoke-RestMethod "$url/api/config" -Headers @{ "x-aether-token" = $token } -TimeoutSec 25 | Out-Null
          Out "[ ok ] AETHER_TOKEN is accepted by the API"
        } catch { Out "[warn] could not confirm the token against /api/config" }

        if ($monitorId -and $urKey) {
          try {
            $st = ((Ur "getMonitors" @{ monitors = $monitorId }).monitors | Select-Object -First 1).status
            if ($st -eq 2) { Out "[ ok ] monitor reports UP" }
            elseif ($st -in @(8, 9)) { Out "[warn] monitor reports DOWN; the service may still be starting" }
            else { Out "  Monitor created; its first check (up to 5 minutes) is pending." }
          } catch { }
        }
      } else {
        Out "  [dry-run] would verify healthz, the panel, the token, migrations, and the monitor"
      }

      $masked = if ($token -and $token.Length -gt 8) { $token.Substring(0, 4) + "..." + $token.Substring($token.Length - 4) } else { "********" }
      Out ""
      Hr
      Out "Done"
      Hr
      Out "  Live URL:   $url"
      Out "  Panel:      $url  (paste the token under Settings > Access)"
      Out "  Health:     $url/healthz"
      if ($sid) { Out "  Render:     https://dashboard.render.com/web/$sid" }
      Out "  AETHER_TOKEN: $masked"
      Out "  Back up AETHER_ENCRYPTION_KEY outside Render now (password manager)."
      Out "  Losing it makes every stored message, memory, and token unrecoverable."
      Out ""
      Out "Created or updated:"
      Out "  - Render web service '$name' (plan $plan, region $region)"
      Out "  - config delivered as AETHER_CONFIG_B64 (no secrets, not in the repo)"
      if ($uptimeMode -eq "api" -or $uptimeMode -eq "email") { Out "  - UptimeRobot monitor on $target (5-minute checks)" }
      elseif ($uptimeMode -eq "manual") { Out "  - manual UptimeRobot steps printed above" }
      else { Out "  - no uptime monitor" }
      Out ""
      Out "Skipped:"
      if (-not $services) { Out "  - optional services (none chosen)" }
      if (-not $apps) { Out "  - direct apps (none chosen)" }
      if (-not $channels) { Out "  - chat channels (none chosen)" }
      if ($uptimeMode -eq "skip") { Out "  - uptime monitoring" }
      Out ""
      Out "Plan limits to remember:"
      if ($plan -eq "free") {
        Out "  - Free instances can sleep while idle."
      } else {
        Out "  - The selected paid plan includes a 1 GB workspace disk."
      }
      Out "Next three things to try:"
      Out "  1. Save the token in Settings > Access. Send /status in chat."
      Out "  2. Send /apps and connect one direct app."
      Out "  3. Ask a real question and watch the Audit Log and Decision Traces pages."

      if (-not $dry) {
        Write-Kv (Join-Path $StateDir "state.env") @{ SERVICE_ID = $sid; SERVICE_URL = $url; MONITOR_ID = $monitorId }
        $secPath = Join-Path $StateDir "secrets.env"
        $sec = @{ AETHER_ENCRYPTION_KEY = $enc; AETHER_TOKEN = $token; DATABASE_URL = $db }
        if ($tokKey) { $sec["AETHER_TOKEN_ENCRYPTION_KEY"] = $tokKey }
        if ($tokKeyId) { $sec["AETHER_TOKEN_ENCRYPTION_KEY_ID"] = $tokKeyId }
        Write-Kv $secPath $sec
        Protect-OwnerOnly $secPath
        Out ""
        Out "Resume state lives in $StateDir."
      }
    }

    if ($env:AETHER_INSTALL_RENDER -eq '1') {
        $answersIndex = [array]::IndexOf($args, '--answers')
        $stateIndex = [array]::IndexOf($args, '--state-dir')
        if ($answersIndex -lt 0 -or $stateIndex -lt 0) { throw 'Missing Render setup paths.' }
        Invoke-AetherRender $args[$answersIndex + 1] $args[$stateIndex + 1] ($args -contains '--dry-run')
        return
    }

    if ($PSCommandPath -and $PSScriptRoot -and (Test-Path -LiteralPath "$PSScriptRoot/../src/aether/setup/__main__.py") -and $args[0] -ne '--release') {
        $previous = $env:PYTHONPATH
        try {
            $env:PYTHONPATH = (Resolve-Path -LiteralPath "$PSScriptRoot/../src").Path
            if (Get-Command python -ErrorAction SilentlyContinue) {
                Invoke-AetherTool python -m aether.setup @args
            } else {
                Invoke-AetherTool py.exe -3 -m aether.setup @args
            }
        } finally {
            $env:PYTHONPATH = $previous
        }
        return
    }
    if ($args -contains '--dev') { throw 'Run --dev from a source checkout.' }
    $repo = 'https://github.com/Vedant-Git-dev/Aether.git'
    $release = Invoke-RestMethod 'https://api.github.com/repos/Vedant-Git-dev/Aether/releases/latest'
    $tag = $release.tag_name
    if ($release.draft -or $release.prerelease -or $tag -cnotmatch '^v[0-9]+\.[0-9]+\.[0-9]+$') {
        throw 'GitHub did not return a stable Aether release.'
    }

    $state = Join-Path $HOME '.aether-setup'
    $root = Join-Path $state 'source'
    $runtime = Join-Path $state 'runtime'
    $python = Join-Path $runtime 'Scripts\python.exe'
    $marker = Join-Path $state 'installed-release'
    $answers = Join-Path $state 'answers.env'
    $ref = "refs/tags/$tag"
    Write-Host "Latest Aether release: $tag"
    if ($args -contains '--dry-run') { Write-Host "Install directory: $state"; return }
    if (Test-Path -LiteralPath $root) {
        if (!(Test-Path -LiteralPath "$root\.git") -or (Invoke-AetherTool git -C $root remote get-url origin) -cne $repo) {
            throw "Refusing to change an unrelated directory: $root"
        }
        $current = Invoke-AetherTool git -C $root rev-parse HEAD
        Invoke-AetherTool git -C $root fetch --no-tags origin "${ref}:$ref"
        $target = Invoke-AetherTool git -C $root rev-parse "$ref^{commit}"
        if ($current -ne $target) {
            git -C $root merge-base --is-ancestor $target $current
            if ($LASTEXITCODE -eq 0) {
                Write-Host "This checkout is ahead of $tag. Leaving it unchanged."
                return
            }
            git -C $root merge-base --is-ancestor $current $target
            if ($LASTEXITCODE -ne 0) { throw "Cannot fast-forward to $tag. Leaving this checkout unchanged." }
        }
        git -C $root diff --quiet HEAD --
        if ($LASTEXITCODE -ne 0) { throw "Save tracked changes in $root before updating." }
        if ($current -ne $target) { Invoke-AetherTool git -C $root merge --ff-only $target }
    } else {
        foreach ($file in 'answers.toml','state.env','secrets.env','runtime') {
            if (Test-Path -LiteralPath (Join-Path $state $file)) {
                throw 'Existing setup found without its managed checkout. Use the original installer.'
            }
        }
        New-Item -ItemType Directory -Force -Path $state | Out-Null
        Invoke-AetherTool git clone --filter=blob:none --single-branch --no-checkout --branch $tag $repo $root
        Invoke-AetherTool git -C $root checkout --detach $ref
    }

    if (!(Test-Path -LiteralPath $python)) {
        if (Get-Command py.exe -ErrorAction SilentlyContinue) {
            Invoke-AetherTool py.exe -3 -m venv $runtime
        } else {
            Invoke-AetherTool python.exe -m venv $runtime
        }
    }
    $saved = (Test-Path -LiteralPath $answers) -and (Get-Content -LiteralPath $answers) -contains 'SETUP_TARGET=local'
    $installed = $saved -and (Test-Path -LiteralPath $marker) -and (Get-Content -LiteralPath $marker) -eq $tag -and (Test-Path "$runtime\Scripts\aether.exe")
    if (!$installed) {
        if ($saved) {
            Invoke-AetherTool npm ci --prefix "$root\webapp"
            Invoke-AetherTool npm run build --prefix "$root\webapp"
        } else {
            $previous = $env:PYTHONPATH
            try {
                $env:PYTHONPATH = Join-Path $root 'src'
                Invoke-AetherTool $python -P -m aether.setup.requirements --mode setup
                if (Test-Path -LiteralPath "$root/scripts/install.ps1") {
                    Invoke-AetherTool $python -P -m aether.setup --state-dir $state
                } else {
                    # v0.1.0 hands deployment back to this PowerShell process via exit code 42.
                    $wizard = @'
import sys
from aether.setup import cli
cli.deploy_engine = lambda *args, **kwargs: sys.exit(42)
sys.exit(cli.main())
'@
                    & $python -P -c $wizard --state-dir $state
                    if ($LASTEXITCODE -eq 42) { Invoke-AetherRender $answers $state $false }
                    elseif ($LASTEXITCODE -ne 0) { throw "Setup failed with exit code $LASTEXITCODE." }
                }
            } finally {
                $env:PYTHONPATH = $previous
            }
            if ((Get-Content -LiteralPath $answers) -notcontains 'SETUP_TARGET=local') { return }
        }
        Invoke-AetherTool $python -m pip install $root
        Set-Content -LiteralPath $marker -Value $tag -Encoding Ascii
    }

    $bin = Join-Path $env:LOCALAPPDATA 'Aether\bin'
    New-Item -ItemType Directory -Force -Path $bin | Out-Null
    @'
$state = Join-Path $HOME '.aether-setup'
Push-Location -LiteralPath $state
try {
    & "$state/runtime/Scripts/python.exe" -I -c @"
import os
from pathlib import Path
for line in Path('secrets.env').read_text(encoding='utf-8').splitlines():
    key, value = line.split('=', 1)
    os.environ[key] = value
os.environ['AETHER_CONFIG'] = str(Path('config.generated.yaml').resolve())
from aether.main import main
main()
"@ @args
} finally {
    Pop-Location
}
'@ | Set-Content -LiteralPath "$bin\aether.ps1" -Encoding Ascii
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if (($userPath -split ';') -notcontains $bin) {
        [Environment]::SetEnvironmentVariable('Path', "$bin;$userPath", 'User')
    }
    if (($env:Path -split ';') -notcontains $bin) { $env:Path = "$bin;$env:Path" }
    Write-Host "Aether $tag is ready. Run aether to start."
} @args
