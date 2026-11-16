# WinLinuxBridge - tunnel retry/backoff self check.
#
# Verifies the failure handling added for the "ghost listener" incident: a
# forward that cannot be established must NOT be retried every tick forever,
# and its real cause must reach the log instead of being truncated away.
#
# This runs the REAL supervisor functions in-process. Nothing is started and no
# network is touched: ssh is replaced by a stub that fails the way the real one
# did ("remote port forwarding failed for listen port 18080").
#
# Usage:  powershell -ExecutionPolicy Bypass -File tools\verify_tunnel.ps1
# Exit code 0 = all checks passed. ASCII comments only.

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$fail = 0
$pass = 0

function Check {
    param([string]$Name, [scriptblock]$Test)
    try {
        $r = & $Test
        $script:pass++
        Write-Host ('[PASS] {0}: {1}' -f $Name, $r) -ForegroundColor Green
    } catch {
        $script:fail++
        Write-Host ('[FAIL] {0}: {1}' -f $Name, $_.Exception.Message) -ForegroundColor Red
    }
}

# A throw-away app dir so the real logs are never touched.
$temp = Join-Path $env:TEMP ('wl_tunnel_' + [guid]::NewGuid().ToString('N').Substring(0, 12))
$null = New-Item -ItemType Directory -Path (Join-Path $temp 'logs') -Force
$env:USERPROFILE = $temp
$env:WL_QUIET = '1'

. (Join-Path $root 'win\winbridge_common.ps1')

# Load the supervisor's function definitions without running its main loop.
# The script body is a while($true) loop, so only the function blocks and the
# small preamble are evaluated.
$src = [IO.File]::ReadAllText((Join-Path $root 'win\winbridge_supervisor.ps1'))

function Get-FunctionText {
    param([string]$Source, [string]$Name)
    $pattern = '(?ms)^function\s+' + [regex]::Escape($Name) + '\s*\{.*?^\}'
    $m = [regex]::Match($Source, $pattern)
    if (-not $m.Success) { throw ('cannot extract function ' + $Name) }
    return $m.Value
}

$needed = @('Read-TunnelLog', 'Get-TunnelFailureHint', 'Start-Tunnel',
            'Wait-TunnelRetry', 'Set-TunnelFailure', 'Clear-TunnelFailure')
foreach ($fn in $needed) {
    . ([scriptblock]::Create((Get-FunctionText -Source $src -Name $fn)))
}

# Values the extracted functions close over.
$appDir = $temp
$conf = @{
    WL_LINUX_HOST = '10.55.90.28'
    WL_SSH_PORT   = '22'
}
$tunnelPort = 18080
$agentPort = 8787
$target = 'bob@10.55.90.28'
$knownHosts = Join-Path $temp 'known_hosts'
$sshKey = Join-Path $temp 'id_tunnel'
$ssh = 'ssh.exe'
$backgroundProcesses = New-Object 'Collections.Generic.List[object]'
$tunnelBackoffBase = 10
$tunnelBackoffMax = 120
$tunnelFailures = 0
$tunnelRetryAt = [DateTime]::MinValue
$tunnelFailureNote = ''

# Test doubles -------------------------------------------------------------
$origStart = ${function:Start-WbBackgroundProcess}
$origSleep = ${function:Start-Sleep}

function Set-TunnelStub {
    param([string]$Text, [int]$ExitCode = 255)
    $path = Join-Path $temp 'logs\tunnel.log'
    [IO.File]::WriteAllText($path, $Text, (New-Object Text.UTF8Encoding($false)))
}

try {
    $null = New-Item -ItemType File -Path $sshKey -Force

    Check 'ssh refusal is turned into an actionable hint' {
        Set-TunnelStub "Error: remote port forwarding failed for listen port 18080`r`n"
        $hint = Get-TunnelFailureHint
        if ($hint -notmatch 'port 18080') { throw ('no port in hint: ' + $hint) }
        if ($hint -notmatch 'ss -tlnp') { throw ('no recovery command in hint: ' + $hint) }
        if ($hint -notmatch 'release|held|never') { throw ('does not explain the cause: ' + $hint) }
        'port + cause + recovery command'
    }

    Check 'auth failure gets its own hint' {
        Set-TunnelStub "bob@10.55.90.28: Permission denied (publickey).`r`n"
        $hint = Get-TunnelFailureHint
        if ($hint -notmatch 'install-win') { throw ('missing remedy: ' + $hint) }
        'remedy names the installer'
    }

    Check 'unreachable host gets its own hint' {
        Set-TunnelStub "ssh: connect to host 10.55.90.28 port 22: Connection refused`r`n"
        $hint = Get-TunnelFailureHint
        if ($hint -notmatch '10.55.90.28:22') { throw ('missing target: ' + $hint) }
        'hint names the target and port'
    }

    Check 'empty stderr produces no hint' {
        Set-TunnelStub ''
        $hint = Get-TunnelFailureHint
        if ($hint) { throw ('unexpected hint: ' + $hint) }
        'silent when ssh said nothing'
    }

    Check 'backoff doubles and stops at the cap' {
        $script:tunnelFailures = 0
        $script:tunnelRetryAt = [DateTime]::MinValue
        $delays = @()
        for ($i = 1; $i -le 8; $i++) {
            $before = Get-Date
            Set-TunnelFailure 'some failure'
            $delays += [Math]::Round(($script:tunnelRetryAt - $before).TotalSeconds)
        }
        if ($delays[0] -ne 10) { throw ('first delay not 10s: ' + $delays[0]) }
        if ($delays[1] -ne 20) { throw ('second delay not 20s: ' + $delays[1]) }
        if ($delays[2] -ne 40) { throw ('third delay not 40s: ' + $delays[2]) }
        if ($delays[-1] -gt 120) { throw ('delay exceeded the cap: ' + $delays[-1]) }
        # 8 attempts over doubling delays should take minutes, not 80 seconds.
        $total = ($delays | Measure-Object -Sum).Sum
        if ($total -lt 240) { throw ('total backoff too short: ' + $total) }
        ('{0}s, total {1}s' -f ($delays -join '/'), $total)
    }

    Check 'a retry is not due before its delay' {
        $script:tunnelFailures = 1
        $script:tunnelRetryAt = (Get-Date).AddSeconds(60)
        if (-not (Wait-TunnelRetry)) { throw 'retried immediately after a failure' }
        $script:tunnelRetryAt = (Get-Date).AddSeconds(-1)
        if (Wait-TunnelRetry) { throw 'kept waiting after the delay elapsed' }
        'waits, then retries on time'
    }

    Check 'success clears the backoff' {
        $script:tunnelFailures = 4
        $script:tunnelFailureNote = 'something'
        $script:tunnelRetryAt = (Get-Date).AddSeconds(90)
        Clear-TunnelFailure
        if ($script:tunnelFailures -ne 0) { throw 'failure count not reset' }
        if (Wait-TunnelRetry) { throw 'a stale delay survived recovery' }
        'state fully reset'
    }

    Check 'a failed start does not claim success' {
        # ssh that exits at once: this is what a refused forward looks like.
        $script:fakeExited = $true
        Set-TunnelStub "Error: remote port forwarding failed for listen port 18080`r`n"
        function Start-WbBackgroundProcess {
            param([string]$FilePath, [string[]]$Arguments, [string]$StdoutPath, [string]$StderrPath)
            $process = New-Object Diagnostics.Process
            $info = New-Object Diagnostics.ProcessStartInfo
            $info.FileName = (Join-Path $env:SystemRoot 'System32\cmd.exe')
            $info.Arguments = '/c exit 255'
            $info.UseShellExecute = $false
            $info.CreateNoWindow = $true
            $process.StartInfo = $info
            $null = $process.Start()
            $null = $process.WaitForExit(5000)
            return @{ Process = $process; StdoutTask = $null; StderrTask = $null;
                      StdoutStream = $null; StderrStream = $null }
        }
        function Start-Sleep { param($Seconds, $Milliseconds) }
        $ok = Start-Tunnel
        if ($ok) { throw 'Start-Tunnel reported success for a refused forward' }
        'refusal reported as failure'
    }

    Check 'a live ssh is reported as started' {
        function Start-WbBackgroundProcess {
            param([string]$FilePath, [string[]]$Arguments, [string]$StdoutPath, [string]$StderrPath)
            $process = New-Object Diagnostics.Process
            $info = New-Object Diagnostics.ProcessStartInfo
            $info.FileName = (Join-Path $env:SystemRoot 'System32\cmd.exe')
            $info.Arguments = '/c ping -n 20 127.0.0.1 >nul'
            $info.UseShellExecute = $false
            $info.CreateNoWindow = $true
            $process.StartInfo = $info
            $null = $process.Start()
            return @{ Process = $process; StdoutTask = $null; StderrTask = $null;
                      StdoutStream = $null; StderrStream = $null }
        }
        function Start-Sleep { param($Seconds, $Milliseconds) }
        try {
            $ok = Start-Tunnel
            if (-not $ok) { throw 'a running ssh was reported as failed' }
        } finally {
            foreach ($c in $backgroundProcesses) {
                try { if (-not $c.Process.HasExited) { $c.Process.Kill() } } catch { }
            }
        }
        'running ssh accepted'
    }

    Check 'the log shows one cause, not one line per tick' {
        # Simulates the observed incident: 20 consecutive failed attempts.
        # The log is cleared first: earlier checks in this file legitimately
        # write the same hint, and the claim here is about repetition *within*
        # one failure streak, not about the file being pristine.
        $logPath = Join-Path (Get-WbAppDir) 'logs\supervisor.log'
        if (Test-Path -LiteralPath $logPath) { Remove-Item -LiteralPath $logPath -Force }
        $script:tunnelFailures = 0
        $script:tunnelFailureNote = ''
        $script:tunnelRetryAt = [DateTime]::MinValue
        $script:tunnelBackoffBase = 10
        $script:tunnelBackoffMax = 120
        Set-TunnelStub "Error: remote port forwarding failed for listen port 18080`r`n"
        for ($i = 0; $i -lt 20; $i++) {
            Set-TunnelFailure (Get-TunnelFailureHint) | Out-Null
        }
        $lines = @(Get-Content -LiteralPath $logPath)
        $causeLines = @($lines | Where-Object { $_ -match 'remote port forwarding failed|port 18080 is still held' })
        $retryLines = @($lines | Where-Object { $_ -match 'retrying in' })
        if ($causeLines.Count -gt 1) { throw ('cause repeated {0} times' -f $causeLines.Count) }
        # Attempts 1, 5, 10, 15 and 20 report the delay, so five lines is the
        # designed maximum here. The behaviour being rejected is the old one:
        # twenty lines, one per tick, plus twenty "started" claims.
        if ($retryLines.Count -gt 6) {
            throw ('retry noise: {0} lines for 20 attempts (was 20 before)' -f $retryLines.Count)
        }
        ('{0} cause line(s), {1} retry line(s) for 20 attempts (was 20+20)' -f $causeLines.Count, $retryLines.Count)
    }
} finally {
    Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host ''
if ($fail -gt 0) {
    Write-Host ('{0} passed, {1} FAILED' -f $pass, $fail) -ForegroundColor Red
    exit 1
}
Write-Host ('all {0} tunnel checks passed' -f $pass) -ForegroundColor Green
exit 0
