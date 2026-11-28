# SolyNet

A terminal AI coding assistant and TUI for Linux / Pop!_OS.

## 1. What You Need First
Make sure you have Python 3.12+, Git, GitHub CLI (`gh`), and Bubblewrap (`bwrap`) installed:

    sudo apt update && sudo apt install -y git python3 python3-venv gh bubblewrap

Log in to GitHub CLI once so you can clone this private repository:

    gh auth login

## 2. Download & Install SolyNet

1. Clone this private repository into your home folder:

       gh repo clone ymir643/solynet-coding ~/solynet && cd ~/solynet

2. Create an isolated Python virtual environment and install all required packages:

       python3 -m venv .venv && .venv/bin/pip install --upgrade pip && .venv/bin/pip install -r requirements.txt

3. Create a global `solynet` launcher command so you can run it from any project folder:

       mkdir -p ~/.local/bin && printf '#!/usr/bin/env bash\nexec "$HOME/solynet/.venv/bin/python3" "$HOME/solynet/solynet.py" "$@"\n' > ~/.local/bin/solynet && chmod +x ~/.local/bin/solynet ~/solynet/solynet.py

## 3. How to Run SolyNet

1. Open or create a project folder and start `solynet`:

       mkdir -p ~/projects/my-app && cd ~/projects/my-app && solynet

2. Inside the `solynet` prompt, type `/keys` and press Enter to add your provider API keys (Groq, Gemini, NVIDIA, Cohere, or Cloudflare).
