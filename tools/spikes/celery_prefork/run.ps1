# Only this invocation owns the container and its random broker credential.
$ErrorActionPreference = 'Stop'
$container = 'apiwatch-spike-' + [guid]::NewGuid().ToString('N')
$image = 'redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe'
$prior = $env:WSLENV
$env:APIWATCH_SPIKE_PASSWORD = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
try {
    $id = docker run --rm -d --name $container --tmpfs /data --user redis -p 127.0.0.1::6379 -e APIWATCH_SPIKE_PASSWORD $image sh -ec 'echo requirepass $APIWATCH_SPIKE_PASSWORD | redis-server -'
    if ($LASTEXITCODE -or $id -notmatch '^[a-f0-9]{64}$') { throw 'Broker startup failed' }
    $env:APIWATCH_SPIKE_PORT = (docker port $id 6379/tcp).Split(':')[-1]
    $env:WSLENV = "APIWATCH_SPIKE_PASSWORD:APIWATCH_SPIKE_PORT:$prior"
    wsl.exe -d Ubuntu -- bash -lc 'cd /mnt/c/Users/minha/Projects/APIWatch/tools/spikes && source ~/.venvs/apiwatch-spike-30/bin/activate && python -u celery_prefork/run_spike.py 2>&1'
    if ($LASTEXITCODE) {throw 'Prefork verification failed'}
} finally {
    if ($id -match '^[a-f0-9]{64}$') {docker stop -t 5 $id | Out-Null}
    $env:WSLENV = $prior
    Remove-Item Env:APIWATCH_SPIKE_PASSWORD,Env:APIWATCH_SPIKE_PORT -ErrorAction SilentlyContinue
}
