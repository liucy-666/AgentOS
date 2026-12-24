$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$runId = [Guid]::NewGuid().ToString('N')
$output = Join-Path $root "ccfa-workfiles\checks\agentos-c\$runId"
New-Item -ItemType Directory -Path $output | Out-Null
$image = 'agentos-c-accept:local'
docker build --file (Join-Path $root 'scripts\Dockerfile') --tag $image $root
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
docker run --rm --network none --mount "type=bind,source=$output,target=/out" $image
$code = $LASTEXITCODE
Write-Host "Evidence: $output"
exit $code
