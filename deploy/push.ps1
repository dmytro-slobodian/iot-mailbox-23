# Запускати з Windows: .\deploy\push.ps1 -Server azureuser@<dns-ім'я> -KeyFile <ключ.pem>
# Пакує server/ і deploy/, копіює на віртуальну машину разом із .env та виконує install.sh.
param(
    [Parameter(Mandatory)][string]$Server,
    [Parameter(Mandatory)][string]$KeyFile,
    [string]$EnvFile = ".env"
)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot)
if (-not (Test-Path $EnvFile)) { throw "Немає файлу $EnvFile" }
if (-not (Test-Path $KeyFile)) { throw "Немає ключа $KeyFile" }
$domain = $Server.Split("@")[-1]
$archive = Join-Path $env:TEMP "mailbox.tar.gz"

tar -czf $archive --exclude=__pycache__ server deploy requirements.txt
if ($LASTEXITCODE) { throw "tar не спрацював" }
scp -i $KeyFile $archive "${Server}:mailbox.tar.gz"
if ($LASTEXITCODE) { throw "Не вдалося скопіювати архів" }
scp -i $KeyFile $EnvFile "${Server}:mailbox.env"
if ($LASTEXITCODE) { throw "Не вдалося скопіювати .env" }
ssh -t -i $KeyFile $Server "rm -rf mailbox && mkdir mailbox && tar -xzf mailbox.tar.gz -C mailbox && sudo bash mailbox/deploy/install.sh '$domain' `$HOME/mailbox.env"
if ($LASTEXITCODE) { throw "install.sh завершився з помилкою" }
Remove-Item $archive
