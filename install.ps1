# Install or update BrainSwat on Windows, in PowerShell:
#
#   irm https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.ps1 | iex
#
# This is the whole program: the server with Studio, and the Worker that joins this machine to a server elsewhere.
# To run the server inside WSL instead, use install.sh there.
#
# It installs uv if you do not have it, downloads the BrainSwat package, checks its SHA-256 and installs it into its
# own environment with its own Python 3.12 under C:\bswat. It needs no administrator rights. Run the same command again to update;
# a server that 'bswat service install' keeps running is stopped for the update and started again.
#
# $env:BSWAT_VERSION = '<version>'   install that release
# $env:BSWAT_WHEEL = '<file.whl>'    install a package you already have (nothing is downloaded from GitHub)

function Install-BrainSwat {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'   # Windows PowerShell downloads many times slower with the progress bar
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $repo = 'BrainSwat/brainswat-beta'
    $version = if ($env:BSWAT_VERSION) { $env:BSWAT_VERSION } else { '0.6.0b2' }

    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        throw 'git was not found. Install it first: winget install Git.Git, then open a new PowerShell window.'
    }

    function Find-Uv {
        $command = Get-Command uv -ErrorAction SilentlyContinue
        if ($command) { return $command.Source }
        $candidate = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
        if (Test-Path $candidate) { return $candidate }
        return $null
    }

    $uv = Find-Uv
    if (-not $uv) {
        Write-Host 'Installing uv (https://docs.astral.sh/uv/), which brings its own Python...'
        powershell -NoProfile -ExecutionPolicy Bypass -Command 'irm https://astral.sh/uv/install.ps1 | iex'
        $uv = Find-Uv
        if (-not $uv) { throw 'uv was installed but not found. Open a new PowerShell window and run this again.' }
    }

    # Codex runs commands on Windows as a separate sandbox account that cannot read your user folder, so Python and
    # BrainSwat go where every user can read them. This applies to this installation only, not to your other uv tools.
    $saved = @{}
    $settings = @{
        UV_PYTHON_INSTALL_DIR = "$env:SystemDrive\bswat\python"
        UV_TOOL_DIR           = "$env:SystemDrive\bswat\tools"
        UV_PYTHON_PREFERENCE  = 'only-managed'
        # uv's default, a hard link to its cache, keeps the cache's permissions: your user folder's.
        UV_LINK_MODE          = 'copy'
    }
    foreach ($key in $settings.Keys) {
        $saved[$key] = [Environment]::GetEnvironmentVariable($key)
        [Environment]::SetEnvironmentVariable($key, $settings[$key])
    }

    $bin = (& $uv tool dir --bin).Trim()
    $bswat = Join-Path $bin 'bswat.exe'

    # Windows cannot replace a running program, so the background server pauses for the update.
    $paused = @()
    if (Test-Path $bswat) {
        foreach ($file in Get-ChildItem "$env:LOCALAPPDATA\BrainSwat\services\*.json" -ErrorAction SilentlyContinue) {
            & $bswat service status --name $file.BaseName | Out-Null
            if ($LASTEXITCODE -ne 0) { continue }
            Write-Host "Stopping the background server '$($file.BaseName)' for the update..."
            & $bswat service stop --name $file.BaseName
            if ($LASTEXITCODE -eq 0) { $paused += $file.BaseName }
        }
    }
    $mine = "$env:SystemDrive\bswat\"  # the commands start a Python in here, which can outlive them
    $running = Get-Process | Where-Object {
        $_.Path -and ($_.Path.StartsWith($mine, [StringComparison]::OrdinalIgnoreCase) -or
            ($_.Name -in 'bswat', 'bswat-worker' -and $_.Path.StartsWith($bin, [StringComparison]::OrdinalIgnoreCase)))
    }

    $temp = Join-Path ([IO.Path]::GetTempPath()) ('bswat-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $temp | Out-Null
    try {
        if ($running) {
            $list = ($running | ForEach-Object { "$($_.Name) ($($_.Id))" }) -join ', '
            throw "BrainSwat is running on this machine, and Windows cannot replace a running program. Press Ctrl+C in its window and run this again. Still running: $list"
        }
        if ($env:BSWAT_WHEEL) {
            $wheel = (Resolve-Path $env:BSWAT_WHEEL).Path
        } else {
            $name = "brainswat-$version-py3-none-any.whl"
            $base = "https://github.com/$repo/releases/download/v$version"
            $wheel = Join-Path $temp $name
            $sums = Join-Path $temp 'SHA256SUMS'
            Write-Host "Downloading BrainSwat $version..."
            Invoke-WebRequest -UseBasicParsing "$base/$name" -OutFile $wheel
            Invoke-WebRequest -UseBasicParsing "$base/SHA256SUMS" -OutFile $sums
            $expected = Get-Content $sums | ForEach-Object { ,($_ -split '\s+\*?', 2) } |
                Where-Object { $_[1] -eq $name } | ForEach-Object { $_[0] }
            if (-not $expected) { throw "the checksum file does not list $name" }
            if ((Get-FileHash $wheel -Algorithm SHA256).Hash -ne $expected) {
                throw 'the checksum does not match; nothing was installed.'
            }
        }

        Write-Host 'Installing...'
        # pytest (dev) runs the example project's checks; pip lets Studio update this machine's Worker later.
        & $uv tool install --quiet --force --python 3.12 --with pip "$wheel[dev]"
        if ($LASTEXITCODE -ne 0) {
            throw "uv could not install the package (exit code $LASTEXITCODE). If it says a file or folder is in use, close the windows that are open in $($mine)tools and run this again."
        }
    } finally {
        Remove-Item -Recurse -Force $temp -ErrorAction SilentlyContinue
        foreach ($key in $saved.Keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key]) }
        foreach ($name in $paused) {  # also after a failed update: the old version may still be there
            if (Test-Path $bswat) { & $bswat service start --name $name }
        }
    }

    Write-Host ''
    Write-Host "Installed: $(& $bswat --version)"
    if (-not (Get-Command bswat-worker -ErrorAction SilentlyContinue)) {
        Write-Host "This window does not find bswat yet. Run '$uv tool update-shell' and open a new PowerShell window."
    }
    if (-not $paused) {
        Write-Host ''
        Write-Host 'Try it, free and without signing in:  bswat demo'
        Write-Host 'Run the server on this machine:       bswat service install'
        Write-Host 'Join this machine to another server:  in its Studio choose "Connect a machine" and run the command it shows here'
    }
}

Install-BrainSwat
