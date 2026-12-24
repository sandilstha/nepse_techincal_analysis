# Registers the daily post-close sync tasks, the checklist snapshot, the daily hydro
# research sync and the weekly reference sync
# with Windows Task Scheduler.
# Run once, from an ordinary (non-admin) PowerShell:
#     powershell -ExecutionPolicy Bypass -File scripts\register_sync_tasks.ps1
# Re-running is safe: existing tasks of the same name are replaced.
#
# Times are LOCAL machine time. This box runs on Nepal time, so 15:15 local is
# 15:15 NPT. If the machine is ever moved to another timezone, shift these.
#
# Remove them again with:
#     Get-ScheduledTask -TaskPath '\NEPSE\' | Unregister-ScheduledTask -Confirm:$false

$root = Split-Path -Parent $PSScriptRoot
$bat  = Join-Path $root 'scripts\market_close_sync.bat'
$path = '\NEPSE\'

# Every day except Saturday. Friday sessions are irregular but real (16 in the
# last 260 trading days), so Friday must be included. The command itself detects
# a holiday and exits without syncing, so extra days cost nothing.
$days = 'Sunday','Monday','Tuesday','Wednesday','Thursday','Friday'

$jobs = @(
    # --with-adjustments: also refresh bonus/rights-adjusted prices
    # (StockPriceAdjustment). The A/D Radar's Quiet Accumulation list and the
    # portfolio desk both read the adjusted series; a stale table silently
    # falls back to raw closes, which book every bonus ex-date as a crash.
    @{ Name = 'NEPSE Sync 1515 Full';   Time = '15:15'; Args = '--with-adjustments'; Desc = 'Price + floorsheet + adjusted-price sync right after close.' },
    @{ Name = 'NEPSE Sync 1530 Verify'; Time = '15:30'; Args = '--verify'; Desc = 'Verify completeness; re-sync only what is missing.' },
    @{ Name = 'NEPSE Sync 1600 Verify'; Time = '16:00'; Args = '--verify'; Desc = 'Final verification sweep.' }
)

foreach ($j in $jobs) {
    $action  = New-ScheduledTaskAction -Execute 'cmd.exe' `
                   -Argument "/c `"$bat`" $($j.Args)" -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At $j.Time
    # StartWhenAvailable: if the machine was asleep at 15:15, run on wake rather
    # than silently skipping the day.
    $set     = New-ScheduledTaskSettingsSet -StartWhenAvailable `
                   -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
                   -MultipleInstances IgnoreNew -DontStopOnIdleEnd

    Register-ScheduledTask -TaskName $j.Name -TaskPath $path -Action $action `
        -Trigger $trigger -Settings $set -Description $j.Desc -Force | Out-Null
    Write-Host "registered $($j.Time)  $($j.Name)"
}

# Daily Checklist snapshot at 16:20, after the 16:00 verify sweep: saves the session's
# picks for the track record even on days nobody opens the tab.
$snap    = Join-Path $root 'scripts\checklist_snapshot.bat'
$action  = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$snap`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At '16:20'
$set     = New-ScheduledTaskSettingsSet -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 15) `
               -MultipleInstances IgnoreNew -DontStopOnIdleEnd
Register-ScheduledTask -TaskName 'NEPSE Checklist Snapshot 1620' -TaskPath $path -Action $action `
    -Trigger $trigger -Settings $set -Force `
    -Description 'Saves Daily Checklist picks for the track record. Log: logs\checklist_snapshot.log' | Out-Null
Write-Host "registered 16:20  NEPSE Checklist Snapshot 1620"

# Weekly reference data: company details (NEPSE code / trading / listing date) and
# promoter lock-ins. Monday 10:00, before the session; StartWhenAvailable runs it
# on the next start-up if the PC was off. Separate from the daily sync on purpose.
$weekly  = Join-Path $root 'scripts\weekly_reference_sync.bat'
$action  = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$weekly`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At '10:00'
$set     = New-ScheduledTaskSettingsSet -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 45) `
               -MultipleInstances IgnoreNew -DontStopOnIdleEnd
Register-ScheduledTask -TaskName 'NEPSE Weekly Reference Sync' -TaskPath $path -Action $action `
    -Trigger $trigger -Settings $set -Force `
    -Description 'Company details + promoter lock-ins (Hathway Stock) + power-grid map (OpenStreetMap) + DoED hydro energy & disruption record. Log: logs\weekly_reference_sync.log' | Out-Null
Write-Host "registered Mon 10:00  NEPSE Weekly Reference Sync"

# Hydropower analyst Google Sheet (Hydropower desk -> Analyst research): every day 09:00.
# The sheet can be edited any day; one small request, so daily is cheap. StartWhenAvailable
# runs it on the next start-up if the PC was off at 09:00.
$hydro   = Join-Path $root 'scripts\hydro_research_sync.bat'
$action  = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$hydro`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At '09:00'
$set     = New-ScheduledTaskSettingsSet -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
               -MultipleInstances IgnoreNew -DontStopOnIdleEnd
Register-ScheduledTask -TaskName 'NEPSE Hydro Research Sync' -TaskPath $path -Action $action `
    -Trigger $trigger -Settings $set -Force `
    -Description 'Hydropower analyst Google Sheet + NEA daily energy panel. Log: logs\hydro_research_sync.log' | Out-Null
Write-Host "registered daily 09:00  NEPSE Hydro Research Sync"

# NRB monthly bank statistics (Stock 360 "NRB Monthly" card, Fundamentals -> Banks (NRB)): every day
# 09:05. NRB publishes about once a month; a run with nothing new is one list-page request.
$nrb     = Join-Path $root 'scripts\nrb_monthly_sync.bat'
$action  = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$nrb`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At '09:05'
$set     = New-ScheduledTaskSettingsSet -StartWhenAvailable `
               -ExecutionTimeLimit (New-TimeSpan -Minutes 15) `
               -MultipleInstances IgnoreNew -DontStopOnIdleEnd
Register-ScheduledTask -TaskName 'NEPSE NRB Monthly Sync' -TaskPath $path -Action $action `
    -Trigger $trigger -Settings $set -Force `
    -Description 'NRB Banking and Financial Statistics, Monthly (bank-wise sheets). Log: logs\nrb_monthly_sync.log' | Out-Null
Write-Host "registered daily 09:05  NEPSE NRB Monthly Sync"

# Live floorsheet: every minute 10:45 (pre-open)-15:40, Monday-Friday. Each run is one quick poll of
# NEPSE-API; after the 15:00 close it copies the broker numbers NEPSE publishes then (Broker Grip etc.
# show today from ~15:05). Outside that window the command exits at once.
$live    = Join-Path $root 'scripts\live_floorsheet_sync.bat'
$action  = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$live`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '10:45'
$trigger.Repetition = (New-ScheduledTaskTrigger -Once -At '10:45' `
    -RepetitionInterval (New-TimeSpan -Minutes 1) -RepetitionDuration (New-TimeSpan -Hours 4 -Minutes 56)).Repetition
$set     = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 3) `
               -MultipleInstances IgnoreNew -DontStopOnIdleEnd
Register-ScheduledTask -TaskName 'NEPSE Live Floorsheet' -TaskPath $path -Action $action `
    -Trigger $trigger -Settings $set -Force `
    -Description 'Live floorsheet capture every minute in market hours. Log: logs\live_floorsheet.log' | Out-Null
Write-Host "registered Mon-Fri 10:45-15:40 every 1 min  NEPSE Live Floorsheet"

Get-ScheduledTask -TaskPath $path | Select-Object TaskName, State
