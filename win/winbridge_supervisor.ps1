# WinLinuxBridge supervisor (Windows side).
#
# Responsibilities, in a single always-on loop (no admin, no service):
#   1. keep the control agent alive on 127.0.0.1:<WL_AGENT_PORT>
#   2. keep the reverse SSH tunnel alive so Linux can reach that agent
#   3. refresh the local mirror of the Linux delivery folder and run the
#      shared-folder lanes
#
# Start it with start-win.cmd (hidden window) or from the Startup folder.
# ASCII comments only.

param(
    [switch]$Once,
    [int]$TickSeconds = 10
)

. (Join-Path $PSScriptRoot 'winbridge_common.ps1')

$conf = Get-WbConf -WinDir $PSScriptRoot
$agentPort = [int]$conf['WL_AGENT_PORT']
$tunnelPort = [int]$conf['WL_TUNNEL_PORT']
$target = Get-WbTarget -Conf $conf
$localRoot = $conf['WL_LOCAL_ROOT']
$remoteRoot = $conf['WL_REMOTE_ROOT']
$syncKey = $conf['WL_SYNC_KEY']
$sshKey = $conf['WL_SSH_KEY']
$knownHosts = Join-Path $env:USERPROFILE '.ssh\known_hosts'

$appDir = Get-WbAppDir
foreach ($d in @($appDir, (Join-Path $appDir 'logs'), $localRoot,
                 (Join-Path $localRoot 'shared\from_win'),
                 (Join-Path $localRoot 'shared\to_win'),
                 (Join-Path $localRoot 'shared\shared'))) {
    if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
}

# Single instance guard.
#
# A duplicate start is a NORMAL, expected event: the 5 minute watchdog
# (WinLinuxBridge-Watchdog -> start-win.vbs) relaunches this script whether or
# not it is already running, and the GUI's Start button does the same. Logging
# it produced 12 identical lines per hour in supervisor.log - 8517 in total -
# which buried the lines that actually matter. Exit quietly instead; set
# WL_SUPERVISOR_VERBOSE=1 to get the line back while debugging a launcher.
$mutex = New-Object Threading.Mutex($false, 'Local\WinLinuxBridgeSupervisor')
try {
    $owned = $mutex.WaitOne(0)
} catch {
    $owned = $false
}
if (-not $owned) {
    if ($env:WL_SUPERVISOR_VERBOSE) {
        Write-WbLog 'another supervisor instance is already running; exiting'
    }
    exit 0
}

$py = Get-WbPython
$ssh = Get-WbSshExe

Write-WbLog ('supervisor start: agent=127.0.0.1:{0} tunnel=127.0.0.1:{1} target={2}' -f $agentPort, $tunnelPort, $target)

# Clean slate: an agent left over from an earlier run may hold the port with an
# old token, which looks like "agent down" forever. Matched by command line so a
# differently named python build is still found.
$stale = @(Get-WbProcessByCommandLine -Text 'winbridge_agent.py')
if ($stale.Count -gt 0) {
    Stop-WbProcess $stale
    Write-WbLog ('agent: stopped {0} stale instance(s)' -f $stale.Count)
    Start-Sleep -Milliseconds 700
}
$lastAgentStart = Get-Date
$backgroundProcesses = New-Object 'Collections.Generic.List[object]'

function Start-Agent {
    if (-not $py) {
        Write-WbLog 'agent: no usable python interpreter found (tried python / py -3 / python3)'
        return
    }
    $agentPy = Join-Path $PSScriptRoot 'winbridge_agent.py'
    if (-not (Test-Path -LiteralPath $agentPy)) {
        Write-WbLog ('agent: missing ' + $agentPy)
        return
    }
    $env:WL_AGENT_PORT = [string]$agentPort
    $env:WL_BRIDGE_DIR = $localRoot
    try {
        $child = Start-WbBackgroundProcess -FilePath $py.Exe -Arguments (@($py.Args) + @($agentPy)) `
            -StderrPath (Join-Path $appDir 'logs\agent-stderr.log') `
            -StdoutPath (Join-Path $appDir 'logs\agent-stdout.log')
        $backgroundProcesses.Add($child)
        Write-WbLog 'agent: started'
        $script:lastAgentStart = Get-Date
    } catch {
        Write-WbLog ('agent: start failed: ' + $_.Exception.Message)
    }
}

function Get-TunnelProcesses {
    return @(Get-WbProcess -Name 'ssh.exe' -Match @(
        ('127.0.0.1:{0}:127.0.0.1:{1}' -f $tunnelPort, $agentPort), $conf['WL_LINUX_HOST']
    ))
}

# Reads what ssh has written so far. The child opens the file with
# FileShare.ReadWrite, so this does not disturb it; a plain Get-Content would
# fail while the writer holds the handle.
function Read-TunnelLog {
    $path = Join-Path $appDir 'logs\tunnel.log'
    if (-not (Test-Path -LiteralPath $path)) { return '' }
    try {
        $fs = [IO.FileStream]::new($path, [IO.FileMode]::Open, [IO.FileAccess]::Read,
                                   [IO.FileShare]::ReadWrite)
        try { return (New-Object IO.StreamReader($fs)).ReadToEnd() } finally { $fs.Dispose() }
    } catch { return '' }
}

# Turns ssh's stderr into one actionable sentence. A failed forward used to be
# invisible: the message only reached tunnel.log, which is truncated by the next
# attempt, so all the user saw was "started" every 10 seconds forever.
function Get-TunnelFailureHint {
    $raw = Read-TunnelLog
    if (-not $raw.Trim()) { return '' }
    if ($raw -match 'remote port forwarding failed for listen port (\d+)') {
        $p = $Matches[1]
        return ('port {0} is still held on the Linux side by an earlier tunnel that never ' +
                'closed (killed ssh, sleep, network drop). The new forward is refused and ' +
                '{0} leads nowhere until sshd reaps the old session - usually under a ' +
                'minute. To free it now, on Linux: ss -tlnp | grep :{0}') -f $p, $p
    }
    if ($raw -match 'Permission denied|publickey|Too many authentication failures') {
        return ('authentication refused - the tunnel key is not authorised on the Linux ' +
                'side; re-run install-win.ps1')
    }
    if ($raw -match 'Could not resolve hostname|No route to host|Connection timed out|Connection refused') {
        return ('cannot reach {0}:{1} - check the host is up and WL_SSH_PORT is correct' -f `
                $conf['WL_LINUX_HOST'], $conf['WL_SSH_PORT'])
    }
    if ($raw -match 'Host key verification failed') {
        return ('host key mismatch for ' + $conf['WL_LINUX_HOST'] +
                ' - remove the stale entry from ' + $knownHosts + ' and retry')
    }
    $last = ($raw.Trim() -split "`r?`n" | Where-Object { $_.Trim() } | Select-Object -Last 1)
    return ('ssh said: ' + $last)
}

function Start-Tunnel {
    # Returns $true only when ssh survived long enough to have bound the forward.
    # ssh -N aborts immediately when -R cannot be established
    # (ExitOnForwardFailure=yes), so liveness after a short settle is the proof;
    # logging "started" before checking is what made a hard failure look healthy.
    if (-not $ssh) { Write-WbLog 'tunnel: ssh.exe not found'; return $false }
    if (-not (Test-Path -LiteralPath $sshKey)) {
        Write-WbLog ('tunnel: key missing: ' + $sshKey + ' - run install-win.ps1')
        return $false
    }
    $forward = '127.0.0.1:{0}:127.0.0.1:{1}' -f $tunnelPort, $agentPort
    $tunnelArgs = @(
        '-N', '-T',
        '-i', $sshKey,
        '-o', 'BatchMode=yes',
        '-o', 'ExitOnForwardFailure=yes',
        '-o', 'StrictHostKeyChecking=accept-new',
        '-o', 'ServerAliveInterval=20',
        '-o', 'ServerAliveCountMax=3',
        '-o', 'ConnectTimeout=10',
        '-o', 'IdentitiesOnly=yes',
        '-o', ('UserKnownHostsFile=' + $knownHosts),
        '-R', $forward,
        $target
    )
    try {
        $child = Start-WbBackgroundProcess -FilePath $ssh -Arguments $tunnelArgs `
            -StderrPath (Join-Path $appDir 'logs\tunnel.log')
        $backgroundProcesses.Add($child)
        Start-Sleep -Milliseconds 1200
        if ($child.Process.HasExited) {
            $code = $child.Process.ExitCode
            if ($code -eq 0) {
                Write-WbLog 'tunnel: ssh exited at once without an error message'
            } else {
                Write-WbLog ('tunnel: ssh exited during setup (code {0})' -f $code)
            }
            $hint = Get-TunnelFailureHint
            if ($hint) { Write-WbLog ('tunnel: ' + $hint) }
            return $false
        }
        Write-WbLog ('tunnel: started (-R ' + $forward + ')')
        return $true
    } catch {
        Write-WbLog ('tunnel: start failed: ' + $_.Exception.Message)
        return $false
    }
}

function Test-TunnelRemote {
    # Asks the Linux side to call the agent through the forwarded port.
    if (-not (Test-Path -LiteralPath $syncKey)) { return $true }  # cannot verify, do not kill
    $cmd = ('{0}/linux/wl ping >/dev/null 2>&1 && echo OK' -f $remoteRoot)
    $r = Invoke-WbRemote -Conf $conf -Command $cmd -TimeoutSec 25
    return ($r.out -match 'OK')
}

$tick = 0
$failStreak = 0
$syncEvery = [Math]::Max([int]$conf['WL_SYNC_INTERVAL'] / $TickSeconds, 1)
$programEvery = [Math]::Max([int]$conf['WL_PROGRAM_REFRESH'] / $TickSeconds, 1)
$firstProgram = $true

# Retry backoff for the tunnel.
#
# A forward that cannot be established fails the SAME way every 10 s: in the
# observed incident (remote port still held by a dead sshd session) that
# produced 101 identical "tunnel: started" lines in two hours, each one
# truncating tunnel.log so the actual error was never visible. Retrying on a
# doubling delay keeps the self-healing behaviour for a transient failure while
# making a persistent one cost a handful of lines and one actionable message.
# It resets as soon as a tunnel lives long enough to pass the health check.
$tunnelBackoffBase = [Math]::Max($TickSeconds, 1)   # one tick, 10 s by default
$tunnelBackoffMax = 120                             # never wait longer than 2 min
$tunnelRetryAt = [DateTime]::MinValue
$tunnelFailures = 0
$tunnelFailureNote = ''

function Wait-TunnelRetry {
    # True when a retry is not due yet; logs the first and every fifth skip so
    # the log shows the bridge is alive without repeating itself.
    # All state is $script:-scoped: a bare assignment inside a function would
    # create a local and the caller would never see the backoff.
    if ($script:tunnelFailures -eq 0) { return $false }
    if ((Get-Date) -ge $script:tunnelRetryAt) { return $false }
    return $true
}

function Set-TunnelFailure {
    param([string]$Note)
    $script:tunnelFailures++
    $delay = [Math]::Min($tunnelBackoffBase * [Math]::Pow(2, $script:tunnelFailures - 1), $tunnelBackoffMax)
    $script:tunnelRetryAt = (Get-Date).AddSeconds($delay)
    if ($Note -and $Note -ne $script:tunnelFailureNote) {
        $script:tunnelFailureNote = $Note
        Write-WbLog ('tunnel: ' + $Note)
    }
    if ($script:tunnelFailures -eq 1 -or ($script:tunnelFailures % 5) -eq 0) {
        Write-WbLog ('tunnel: retrying in {0:N0}s (attempt {1})' -f $delay, ($script:tunnelFailures + 1))
    }
}

function Clear-TunnelFailure {
    if ($script:tunnelFailures -gt 0) {
        Write-WbLog ('tunnel: recovered after {0} failed attempt(s)' -f $script:tunnelFailures)
    }
    $script:tunnelFailures = 0
    $script:tunnelFailureNote = ''
    $script:tunnelRetryAt = [DateTime]::MinValue
}

while ($true) {
    try {
        for ($index = $backgroundProcesses.Count - 1; $index -ge 0; $index--) {
            $child = $backgroundProcesses[$index]
            if (-not $child.Process.HasExited) { continue }
            if ($child.StdoutTask -and -not $child.StdoutTask.IsCompleted) { continue }
            if ($child.StderrTask -and -not $child.StderrTask.IsCompleted) { continue }
            if ($child.StdoutStream) { $child.StdoutStream.Dispose() }
            if ($child.StderrStream) { $child.StderrStream.Dispose() }
            $child.Process.Dispose()
            $backgroundProcesses.RemoveAt($index)
        }
        if (-not (Test-WbAgent -Conf $conf)) {
            # Only one path leads to a restart: either nothing is running, or a
            # process holds the port but never answers (stale token) for 30s.
            $procs = @(Get-WbProcessByCommandLine -Text 'winbridge_agent.py')
            $ageSeconds = ((Get-Date) - $lastAgentStart).TotalSeconds
            if ($procs.Count -eq 0) {
                Start-Agent
            } elseif ($ageSeconds -gt 30) {
                Write-WbLog ('agent: unresponsive after {0:N0}s, restarting' -f $ageSeconds)
                Stop-WbProcess $procs
                Start-Sleep -Milliseconds 500
                Start-Agent
            }
        }

        $tunnels = Get-TunnelProcesses
        if ($tunnels.Count -eq 0) {
            if (-not (Wait-TunnelRetry)) {
                if (Start-Tunnel) { Clear-TunnelFailure } else { Set-TunnelFailure (Get-TunnelFailureHint) }
            }
        } elseif (($tick % 6) -eq 0) {
            if (Test-TunnelRemote) {
                $failStreak = 0
                Clear-TunnelFailure
            } else {
                $failStreak++
                Write-WbLog ('tunnel: remote health check failed ({0}/2)' -f $failStreak)
                if ($failStreak -ge 2) {
                    Write-WbLog 'tunnel: restarting'
                    Stop-WbProcess $tunnels
                    $failStreak = 0
                    # A forward that binds but does not reach the agent is still
                    # a failure: record it so a broken rebuild is retried with the
                    # same backoff instead of hot-looping every tick.
                    if (Start-Tunnel) { Clear-TunnelFailure } else { Set-TunnelFailure (Get-TunnelFailureHint) }
                }
            }
        }

        if ($firstProgram -or (($tick % $programEvery) -eq 0 -and $tick -gt 0)) {
            $firstProgram = $false
            & (Join-Path $PSScriptRoot 'winbridge_sync.ps1') -Mode program 6>$null
        }
        if (($tick % $syncEvery) -eq 0) {
            & (Join-Path $PSScriptRoot 'winbridge_sync.ps1') -Mode lanes 6>$null
        }
    } catch {
        Write-WbLog ('supervisor loop error: ' + $_.Exception.Message)
    }

    if ($Once) { break }
    $tick++
    Start-Sleep -Seconds $TickSeconds
}

$mutex.ReleaseMutex()
Write-WbLog 'supervisor exit'
