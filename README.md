# SolyNet

Terminal coding assistant and TUI (solynet) for Linux / Pop!_OS.

## Prerequisites
- Pop!_OS / Linux with git, python3 (3.12+), and gh
- Bubblewrap sandbox: sudo apt update && sudo apt install -y bubblewrap

## How to Install on a Fresh Machine

1. Clone this private repo:
   gh repo clone ymir643/solynet-coding ~/solynet && cd ~/solynet

2. Create the virtual environment and install packages:
   python3 -m venv .venv && .venv/bin/pip install --upgrade pip && .venv/bin/pip install -r requirements.txt

3. Make solynet executable and launch it:
   chmod +x solynet.py && .venv/bin/python3 solynet.py
