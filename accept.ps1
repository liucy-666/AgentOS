$ErrorActionPreference = 'Stop'
$image = 'openeuler/openeuler@sha256:222de5517286fddcd8af26b4ccddd4776f6bc2865a4f0f48816935ce1ed0207c'
$root = $PSScriptRoot
$runId = (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + '-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
$output = Join-Path $root "ccfa-workfiles\checks\agentos-acceptance\$runId"
New-Item -ItemType Directory -Path $output -Force | Out-Null

docker run --rm --network none --mount "type=bind,source=$root,target=/project,readonly" `
    --mount "type=bind,source=$output,target=/out" -w /project `
    -e PYTHONDONTWRITEBYTECODE=1 $image bash scripts/accept.sh
$dockerExitCode = $LASTEXITCODE
Write-Host "Evidence: $output"
exit $dockerExitCode
