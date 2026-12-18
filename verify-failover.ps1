#Requires -Version 5.1

param(
    [ValidateRange(10, 600)]
    [int]$TimeoutSeconds = 120,
    [switch]$UseHostPsql
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$ComposeFile = Join-Path $PSScriptRoot 'compose.yaml'
$Nodes = @('pg1', 'pg2', 'pg3')
$script:ClientNode = 'pg1'
$null = Get-Command docker -ErrorAction Stop

function Invoke-Docker {
    param([string[]]$Arguments)

    # Windows PowerShell can turn redirected native stderr into a terminating error.
    if ($PSVersionTable.PSVersion.Major -lt 7) {
        $ErrorActionPreference = 'Continue'
    }

    $output = & docker @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "docker $($Arguments -join ' ') завершился с ошибкой: $($output -join ' ')"
    }
    $output -join "`n"
}

function Invoke-Sql {
    param(
        [string]$Server,
        [string]$Sql,
        [switch]$AllowFailure
    )

    # Windows PowerShell can turn redirected native stderr into a terminating error.
    if ($PSVersionTable.PSVersion.Major -lt 7) {
        $ErrorActionPreference = 'Continue'
    }

    $connection = "host=$Server port=5432 dbname=postgres user=postgres connect_timeout=2 options='-c statement_timeout=3000'"
    if ($UseHostPsql -and $Server -eq 'haproxy') {
        $connection = "host=127.0.0.1 port=15432 dbname=postgres user=postgres connect_timeout=2 options='-c statement_timeout=3000'"
        $output = & psql -X -qAt -v ON_ERROR_STOP=1 --dbname $connection -c $Sql 2>&1
    } else {
        $output = & docker compose -f $ComposeFile exec -T -e PGPASSWORD=lab-postgres $script:ClientNode psql -X -qAt -v ON_ERROR_STOP=1 --dbname $connection -c $Sql 2>&1
    }
    if ($LASTEXITCODE -ne 0) {
        $script:LastSqlError = $output -join ' '
        if ($AllowFailure) {
            return $null
        }
        throw "Ошибка SQL на ${Server}: $script:LastSqlError"
    }
    ($output -join "`n").Trim()
}

function Wait-Sql {
    param(
        [string]$Server,
        [string]$Sql,
        [string]$ExpectedPattern
    )

    $deadline = [DateTimeOffset]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        $result = Invoke-Sql -Server $Server -Sql $Sql -AllowFailure
        if ($null -ne $result -and $result -match $ExpectedPattern) {
            return $result
        }
        Start-Sleep -Milliseconds 500
    } while ([DateTimeOffset]::UtcNow -lt $deadline)

    throw "На $Server не получен результат '$ExpectedPattern'. Последний ответ: '$result'. Последняя ошибка SQL: $script:LastSqlError"
}

$previousPassword = $env:PGPASSWORD
$stoppedNode = $null
try {
    if ($UseHostPsql) {
        $null = Get-Command psql -ErrorAction Stop
        $env:PGPASSWORD = 'lab-postgres'
        Write-Host 'Адрес HAProxy для теста: 127.0.0.1:15432'
    } else {
        Write-Host 'Адрес HAProxy для теста: haproxy:5432 в сети Compose'
    }

    $roleQuery = 'SELECT CASE WHEN pg_is_in_recovery() THEN ''replica'' ELSE ''primary'' END || ''|'' || host(inet_server_addr())'
    $null = Wait-Sql -Server haproxy -Sql 'SELECT 1' -ExpectedPattern '^1$'
    $roles = @{}
    foreach ($node in $Nodes) {
        $roles[$node] = Wait-Sql -Server $node -Sql $roleQuery -ExpectedPattern '^(primary|replica)\|.+$'
        Write-Host "$node $($roles[$node])"
    }
    $leaders = @($Nodes | Where-Object { $roles[$_] -like 'primary|*' })
    if ($leaders.Count -ne 1) {
        throw 'Для проверки нужен один Primary и две реплики.'
    }
    $oldLeader = $leaders[0]
    $replicas = @($Nodes | Where-Object { $_ -ne $oldLeader })
    $proxyAddress = Invoke-Sql -Server haproxy -Sql 'SELECT host(inet_server_addr())'
    if ($roles[$oldLeader] -ne "primary|$proxyAddress") {
        throw 'HAProxy подключил клиента не к определённому Primary.'
    }

    $null = Invoke-Sql -Server haproxy -Sql (Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'schema.sql'))
    $oldId = [guid]::NewGuid().ToString()
    $newId = [guid]::NewGuid().ToString()
    $oldQuery = "SELECT subject FROM public.requests WHERE id = '$oldId'"
    $null = Invoke-Sql -Server haproxy -Sql "INSERT INTO public.requests (id, subject) VALUES ('$oldId', 'before failover')"
    foreach ($node in $replicas) {
        $null = Wait-Sql -Server $node -Sql $oldQuery -ExpectedPattern '^before failover$'
        Write-Host "Заявка $oldId подтверждена на $node"
    }

    $script:ClientNode = $replicas[0]
    $containerId = Invoke-Docker -Arguments @('compose', '-f', $ComposeFile, 'ps', '-q', $oldLeader)
    if (-not $containerId) {
        throw "Контейнер $oldLeader не найден."
    }
    Write-Host "Остановка Primary: $oldLeader"
    $stoppedNode = $oldLeader
    $null = Invoke-Docker -Arguments @('compose', '-f', $ComposeFile, 'stop', '--timeout', '0', $oldLeader)

    $writeQuery = @"
INSERT INTO public.requests (id, subject)
SELECT '$newId', 'after failover'
WHERE EXISTS (SELECT 1 FROM public.requests WHERE id = '$oldId')
ON CONFLICT (id) DO UPDATE SET subject = EXCLUDED.subject
RETURNING host(inet_server_addr())
"@
    $newAddress = Wait-Sql -Server haproxy -Sql $writeQuery -ExpectedPattern '^[0-9a-fA-F.:]+$'
    $firstWriteAt = [DateTimeOffset]::UtcNow
    $finishedAtText = Invoke-Docker -Arguments @('inspect', '--format', '{{.State.FinishedAt}}', $containerId)
    $finishedAtText = $finishedAtText -replace '(\.\d{7})\d+Z$', '$1Z'
    $finishedAt = [DateTimeOffset]::Parse($finishedAtText, [Globalization.CultureInfo]::InvariantCulture)
    $elapsed = $firstWriteAt - $finishedAt
    if ($elapsed.TotalSeconds -lt 0) {
        throw 'Часы Docker Engine и клиента не согласованы.'
    }

    $newLeader = $null
    foreach ($node in $replicas) {
        if ((Invoke-Sql -Server $node -Sql $roleQuery) -eq "primary|$newAddress") {
            $newLeader = $node
        }
    }
    if (-not $newLeader) {
        throw "Не удалось сопоставить адрес $newAddress с новым Primary."
    }

    $newQuery = "SELECT subject FROM public.requests WHERE id = '$newId'"
    if ((Invoke-Sql -Server haproxy -Sql $oldQuery) -ne 'before failover' -or
        (Invoke-Sql -Server haproxy -Sql $newQuery) -ne 'after failover') {
        throw 'Через HAProxy не подтверждено чтение обеих заявок.'
    }
    Write-Host "Новый Primary: $newLeader. Через HAProxy прочитаны заявки $oldId и $newId"
    Write-Host "Остановка контейнера (UTC): $($finishedAt.ToString('o'))"
    Write-Host "Первая успешная запись (UTC): $($firstWriteAt.ToString('o'))"
    Write-Host ('Наблюдаемое время переключения: {0:F2} с' -f $elapsed.TotalSeconds)

    $null = Invoke-Docker -Arguments @('compose', '-f', $ComposeFile, 'start', $oldLeader)
    $stoppedNode = $null
    $streamingQuery = "SELECT pg_is_in_recovery() AND EXISTS (SELECT FROM pg_stat_wal_receiver WHERE status = 'streaming')"
    $null = Wait-Sql -Server $oldLeader -Sql $streamingQuery -ExpectedPattern '^t$'
    $null = Wait-Sql -Server $oldLeader -Sql $newQuery -ExpectedPattern '^after failover$'
    Write-Host "$oldLeader вернулся как реплика и получил заявку $newId"
} finally {
    $env:PGPASSWORD = $previousPassword
    if ($stoppedNode) {
        try {
            $null = Invoke-Docker -Arguments @('compose', '-f', $ComposeFile, 'start', $stoppedNode)
        } catch {
            Write-Warning "Не удалось запустить ${stoppedNode}: $_"
        }
    }
}
