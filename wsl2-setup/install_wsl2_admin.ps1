#Requires -RunAsAdministrator
# WSL2 + Ubuntu installer for Windows 11 Pro (build 22631).
# This machine's online catalog names the distro "Ubuntu" (not Ubuntu-24.04).
# Run this file from an elevated PowerShell ("Run as administrator").
# A reboot is required after wsl --install.

$ErrorActionPreference = 'Stop'

Write-Host "=== WSL2 installer (admin) ==="
$build = [System.Environment]::OSVersion.Version.Build
Write-Host "Windows build: $build"
if ($build -lt 19041) {
    throw "This Windows build does not support WSL2. Stop and ask Jack."
}

Write-Host ""
Write-Host "Available distributions:"
wsl --list --online

Write-Host ""
Write-Host "Installing WSL2 with Ubuntu ..."
wsl --install -d Ubuntu

Write-Host ""
Write-Host "=== Installation requested ==="
Write-Host "1. Reboot Windows now."
Write-Host "2. After reboot, Ubuntu will finish setup. Create a UNIX username and password."
Write-Host "3. In Ubuntu, run: wsl --list --verbose  (VERSION must be 2)"
Write-Host "4. Then run setup_ubuntu.sh inside Ubuntu."
